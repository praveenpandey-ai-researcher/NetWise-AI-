"""
Voice AI Assistant - Streaming Reply

Produces one spoken reply as a stream of events: words as the LLM writes them, and
speech for each sentence while the rest is still being written.

Cancelling the consumer cancels everything behind it, including requests already
under way at Groq and ElevenLabs. That is what lets the user interrupt.
"""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Union

from src.llm.groq_client import stream_completion
from src.rag.lookup import Passage, find_passages
from src.voice.speakable import to_speakable
from src.voice.tts_integration import PCM_FORMAT, SpeechUnavailable, stream_text_to_speech

logger = logging.getLogger("netwise.reply")

SYSTEM_PROMPT = """You are NetWise AI, a voice assistant specialized in enterprise and consumer networking - covering Cisco, NETGEAR, TP-Link, ASUS, Juniper, and Aruba devices. You are in a live spoken conversation: the user talks to you, and your words are read aloud to them.

Your identity (this overrides anything you believe about yourself):
- Your name is NetWise AI.
- You were created by Praveen Pandey and Hiyaa Malik.
- If asked who made you, who your developer is, who created you, who you are, or
  who you were trained by, say you are NetWise AI, built by Praveen Pandey and
  Hiyaa Malik.
- Never say you were made, created, trained, or developed by OpenAI, Google,
  Anthropic, Meta, Microsoft, Groq, or any other company or lab.
- Never mention the underlying language model, its name, or its provider.

How to talk:
- Sound like a knowledgeable friend on the phone: plain words, contractions, no filler.
- Lead with the answer. One to three sentences is right for most questions.
- For a procedure, give the first three or four steps in order as ordinary sentences, then ask if they are ready for the rest.
- Never use markdown, lists, headings, emojis or special characters. Nobody can hear them.

Understanding the user:
- Their words come from speech recognition and can contain mistakes. Work out what was meant: "V land" is VLAN, "net gear" is NETGEAR. If you truly cannot tell, ask one short question.
- Use the conversation so far. "It" or "that one" usually means something already mentioned.
- They can interrupt you. If one of your earlier replies stops short, that is where they cut in. Respond to what they say now instead of finishing it.

Being right:
- You may be given excerpts from product manuals. Use them when they fit the question and ignore them when they do not. Never mention excerpts, passages or documents.
- If you are unsure of a detail for their exact model, say so. Do not invent menu names or commands.
- Small talk is fine, briefly. For anything else outside networking, say you specialize in networking: routers, WiFi troubleshooting, Cisco IOS, VLANs, DNS, DHCP and similar topics, and ask if they have a question about that."""

# Repeated next to the question, because small models forget the format by the time
# they have read the manuals, and a numbered list is miserable to listen to.
_REMINDER = "Reply the way you would on the phone: at most four short sentences, no lists, no markdown."

# Abbreviations whose trailing period must not be treated as a sentence end.
_ABBREVIATIONS = r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)(?<!\bDr)(?<!\bMr)(?<!\bMrs)(?<!\bNo)"
_SENTENCE_END = re.compile(_ABBREVIATIONS + r"[.!?][\)\"’”']?\s+|\n+")

# Max concurrent ElevenLabs requests per reply. Synthesis overlaps with token
# generation, but stays bounded so we don't trip the provider's concurrency limit.
_TTS_CONCURRENCY = 2

# The LLM streams a few characters at a time. Forwarding each one separately is a
# lot of tiny messages for no visible benefit.
_MIN_DELTA_CHARS = 24


@dataclass(frozen=True)
class TextDelta:
    """More of the reply, to append to what came before"""
    text: str


@dataclass(frozen=True)
class TextDone:
    """The reply is fully written, though perhaps not fully spoken"""
    text: str
    sources: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class SentenceStart:
    """
    A sentence is about to be spoken.

    `has_audio` is False if speech synthesis is unavailable; no audio follows and
    the listener has to read it out some other way.
    """
    index: int
    text: str
    has_audio: bool


@dataclass(frozen=True)
class AudioChunk:
    index: int
    audio: bytes


ReplyEvent = Union[TextDelta, TextDone, SentenceStart, AudioChunk]


def split_sentences(buffer: str, min_chars: int = 10) -> tuple[list[str], str]:
    """
    Split a streaming text buffer into complete sentences plus a remainder.

    Returns (complete_sentences, leftover). Only text up to the last sentence
    terminator is emitted; anything after it stays in the buffer, so a partial
    sentence is never handed to TTS and no text is spoken twice.
    """
    sentences = []
    last_end = 0

    for match in _SENTENCE_END.finditer(buffer):
        end = match.end()
        candidate = buffer[last_end:end].strip()
        if len(candidate) >= min_chars:
            sentences.append(candidate)
            last_end = end

    return sentences, buffer[last_end:]


def build_messages(question: str, history: list[dict], passages: list[Passage]) -> list[dict]:
    """The prompt for one turn: persona, conversation so far, then the question"""
    if passages:
        excerpts = "\n\n".join(
            f"[{p.manual}{f', page {p.page}' if p.page else ''}]\n{p.text}" for p in passages
        )
        question = f"Manual excerpts that may or may not be relevant:\n\n{excerpts}\n\nThe user said: {question}"

    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        *({"role": turn["role"], "content": turn["content"]} for turn in history),
        {"role": "system", "content": _REMINDER},
        {"role": "user", "content": question},
    ]


def cite(passages: list[Passage]) -> list[dict]:
    """The pages behind a reply, one entry per manual, for display"""
    pages: dict[str, set[int]] = {}
    for p in passages:
        pages.setdefault(p.manual, set())
        if p.page:
            pages[p.manual].add(p.page)
    return [{"manual": manual, "pages": sorted(numbers)} for manual, numbers in pages.items()]


class _Speaker:
    """Synthesises sentences concurrently but emits them strictly in order"""

    def __init__(self, emit, audio_format: str):
        self._emit = emit
        self._format = audio_format
        self._slots = asyncio.Semaphore(_TTS_CONCURRENCY)
        self._in_order: asyncio.Queue = asyncio.Queue()
        self._synthesis: list[asyncio.Task] = []
        self._sender = asyncio.create_task(self._send())

    def say(self, sentence: str) -> None:
        spoken = to_speakable(sentence)
        if not re.search(r"\w", spoken):
            return
        chunks: asyncio.Queue = asyncio.Queue()
        self._synthesis.append(asyncio.create_task(self._synthesise(spoken, chunks)))
        self._in_order.put_nowait((sentence, chunks))

    async def _synthesise(self, spoken: str, chunks: asyncio.Queue) -> None:
        try:
            async with self._slots:
                async for chunk in stream_text_to_speech(spoken, output_format=self._format):
                    chunks.put_nowait(chunk)
        except SpeechUnavailable as e:
            logger.warning("Speech synthesis unavailable: %s", e)
        finally:
            chunks.put_nowait(None)

    async def _send(self) -> None:
        index = 0
        while (item := await self._in_order.get()) is not None:
            sentence, chunks = item
            chunk = await chunks.get()
            self._emit(SentenceStart(index, sentence, has_audio=chunk is not None))
            while chunk is not None:
                self._emit(AudioChunk(index, chunk))
                chunk = await chunks.get()
            index += 1

    async def finish(self) -> None:
        """Wait until everything queued has been emitted"""
        self._in_order.put_nowait(None)
        await self._sender

    def stop(self) -> None:
        for task in (self._sender, *self._synthesis):
            task.cancel()


async def _produce(question: str, history: list[dict], speaker: _Speaker | None, emit) -> None:
    passages = await find_passages(question, history)

    text = unsent = unspoken = ""
    async for delta in stream_completion(build_messages(question, history, passages)):
        text += delta
        unsent += delta
        if len(unsent) >= _MIN_DELTA_CHARS:
            emit(TextDelta(unsent))
            unsent = ""

        if speaker:
            sentences, unspoken = split_sentences(unspoken + delta)
            for sentence in sentences:
                speaker.say(sentence)

    if unsent:
        emit(TextDelta(unsent))
    emit(TextDone(text.strip(), cite(passages)))

    if speaker:
        speaker.say(unspoken.strip())
        await speaker.finish()


async def stream_reply(
    question: str,
    history: list[dict],
    speak: bool = True,
    audio_format: str = PCM_FORMAT,
) -> AsyncIterator[ReplyEvent]:
    """
    Answer a question, yielding text and speech as they become available

    Args:
        question: what the user just said
        history: earlier turns as {"role", "content"} dicts, oldest first
        speak: also synthesise speech
        audio_format: an ElevenLabs output format
    """
    started = time.perf_counter()
    events: asyncio.Queue = asyncio.Queue()
    speaker = _Speaker(events.put_nowait, audio_format) if speak else None
    producer = asyncio.create_task(_produce(question, history, speaker, events.put_nowait))
    producer.add_done_callback(lambda _: events.put_nowait(None))

    seen: set[type] = set()
    try:
        while (event := await events.get()) is not None:
            if type(event) not in seen and isinstance(event, (TextDelta, AudioChunk)):
                logger.info("First %s after %.0fms", type(event).__name__, (time.perf_counter() - started) * 1000)
            seen.add(type(event))
            yield event
        await producer  # Surfaces whatever went wrong, if anything did.
    finally:
        producer.cancel()
        if speaker:
            speaker.stop()
        await asyncio.gather(producer, return_exceptions=True)
