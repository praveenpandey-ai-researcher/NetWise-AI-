"""
Voice AI Assistant - Live Voice Connection

One browser tab's conversation, from WebSocket accept to close.

The connection is full duplex. It keeps listening while a reply is being generated
and played, so the user can talk over the assistant the way they would talk over a
person. A reply is only abandoned once we know real words were said: a cough or a
slammed door is reported back as `no_speech`, and the browser carries on playing.

The message format is documented in the README under "WebSocket protocol".
"""

import asyncio
import base64
import json
import logging
import re
import struct
import uuid
from contextlib import aclosing
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Awaitable, Callable

from fastapi import WebSocket, WebSocketDisconnect

from src.config import config
from src.cooldowns import status_code
from src.pipeline.conversation_state import (
    add_assistant_turn, add_user_turn, get_conversation_manager, get_history,
)
from src.pipeline.reply_stream import AudioChunk, SentenceStart, TextDelta, TextDone, stream_reply
from src.voice.transcriber import BYTES_PER_SECOND, Transcriber, TranscriptionUnavailable
from src.voice.tts_integration import MP3_FORMAT, PCM_FORMAT, PCM_SAMPLE_RATE

logger = logging.getLogger("netwise.connection")

PROTOCOL_VERSION = 2

# Audio frames sent to the browser start with the turn and sentence they belong to.
AUDIO_HEADER = struct.Struct("<II")

_MAX_UTTERANCE_BYTES = 60 * BYTES_PER_SECOND
_MIN_UTTERANCE_BYTES = BYTES_PER_SECOND // 5
_MAX_QUESTION_CHARS = 2000
_MAX_RESTORED_CHARS = 4000

# Said over the assistant, these are never its own echo, however short.
_INTERRUPTIONS = {"stop", "wait", "no", "yes", "okay", "ok", "hold", "hey", "pause", "quiet", "enough"}


def _count(value) -> int | None:
    """A turn number or sentence count from the client, or None if it isn't one"""
    return value if type(value) is int and 0 <= value < 2**32 else None


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.lower())


def is_echo(heard: str, spoken: list[str]) -> bool:
    """
    Did the microphone just pick up the assistant's own voice?

    Browsers cancel echo well, but not perfectly on loud or external speakers. Left
    unchecked the assistant interrupts itself and then answers its own sentence.

    Args:
        heard: the transcript of the possible interruption
        spoken: the sentences being played around that moment
    """
    words, script = _words(heard), _words(" ".join(spoken))
    if not words or not script:
        return False
    if len(words) < 3:
        return _INTERRUPTIONS.isdisjoint(words) and f" {' '.join(words)} " in f" {' '.join(script)} "

    matcher = SequenceMatcher(None, words, script, autojunk=False)
    # Runs of two or more words. Single matches are mostly "the" and "to".
    matched = sum(block.size for block in matcher.get_matching_blocks() if block.size > 1)
    return matched / len(words) >= 0.7


def describe_failure(error: BaseException) -> str:
    """Something fit to show the user. The details go to the log."""
    if not config.groq.api_key:
        return "The assistant isn't set up yet: the server has no GROQ_API_KEY."
    status = status_code(error)
    if status == 429:
        return "I'm getting more questions than I can handle right now. Give me a minute, then ask again."
    if status in (401, 403):
        return "The language service refused the server's API key, so I can't answer right now."
    return "Something went wrong while I was answering. Please try that again."


@dataclass
class Utterance:
    """Speech arriving from the microphone"""
    turn: int
    speak: bool = True
    interrupts: int | None = None  # the reply that was pending or playing when it began
    heard: int = 0                 # how many of that reply's sentences had been heard
    audio: bytearray = field(default_factory=bytearray)


@dataclass
class Reply:
    """The assistant's latest answer, finished or not"""
    turn: int | None
    question: str
    text: str = ""
    is_recorded: bool = False
    sentences: list[str] = field(default_factory=list)
    task: asyncio.Task | None = None


class VoiceConnection:
    """Speaks the WebSocket protocol for a single client"""

    def __init__(
        self,
        websocket: WebSocket,
        transcriber: Transcriber,
        wait_for_index: Callable[[float], Awaitable[bool]],
    ):
        """
        Args:
            wait_for_index: waits up to that many seconds for the manuals to load, and
                says whether there is nothing left to wait for
        """
        self._websocket = websocket
        self._transcriber = transcriber
        self._wait_for_index = wait_for_index

        # One conversation per connection, so nobody sees another user's history.
        self.session_id = str(uuid.uuid4())
        self._reply: Reply | None = None
        self._utterance: Utterance | None = None
        self._utterances: asyncio.Queue[Utterance] = asyncio.Queue()

        # A client that says hello gets speech as a raw stream it can start playing
        # immediately. One that just sends {"query": ...} gets an MP3 per sentence.
        self._streams_audio = False

        # Sends come from several tasks; interleaving them would corrupt the frames.
        self._send_lock = asyncio.Lock()
        # Stops a typed question and a spoken one from starting replies at once.
        self._turn_lock = asyncio.Lock()

        self._handlers = {
            "hello": self._on_hello,
            "query": self._on_query,
            "audio_start": self._on_audio_start,
            "audio_end": self._on_audio_end,
            "audio_abort": self._on_audio_abort,
            "cancel": self._on_cancel,
            "reset": self._on_reset,
            "ping": self._on_ping,
        }

    async def run(self) -> None:
        """Serve the connection until the client leaves"""
        logger.info("Client connected (session=%s)", self.session_id)
        recogniser = asyncio.create_task(self._recognise_utterances())
        try:
            await self._send(
                "ready",
                protocol=PROTOCOL_VERSION,
                stt=self._transcriber.available,
                tts=bool(config.elevenlabs.api_key),
                sample_rate=PCM_SAMPLE_RATE,
            )
            while True:
                message = await self._websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                if message.get("bytes") is not None:
                    self._on_audio(message["bytes"])
                elif message.get("text") is not None:
                    await self._on_text(message["text"])
        except WebSocketDisconnect:
            pass
        finally:
            recogniser.cancel()
            await asyncio.gather(recogniser, return_exceptions=True)
            await self._stop_reply()
            # Otherwise a long-lived process keeps every visitor's history forever.
            get_conversation_manager().delete_conversation(self.session_id)
            logger.info("Client disconnected (session=%s)", self.session_id)

    # --- Sending ---

    async def _send(self, kind: str, **fields) -> None:
        message = {"type": kind, **{k: v for k, v in fields.items() if v is not None}}
        async with self._send_lock:
            await self._websocket.send_text(json.dumps(message))

    async def _send_audio(self, turn: int, sentence: int, audio: bytes) -> None:
        async with self._send_lock:
            await self._websocket.send_bytes(AUDIO_HEADER.pack(turn, sentence) + audio)

    # --- Receiving ---

    async def _on_text(self, raw: str) -> None:
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            message = None
        if not isinstance(message, dict):
            await self._send("error", message="Invalid JSON")
            return

        kind = message.get("type") or ("query" if "query" in message else None)
        handler = self._handlers.get(kind)
        if handler:
            await handler(message)

    async def _on_hello(self, message: dict) -> None:
        """
        A web client introducing itself, possibly mid-conversation.

        It brings the conversation with it, because this server may have been asleep
        or redeployed since the last message.
        """
        self._streams_audio = True
        history = message.get("history")
        if get_history(self.session_id) or not isinstance(history, list):
            return
        for turn in history:
            if not isinstance(turn, dict):
                continue
            role, content = turn.get("role"), str(turn.get("content") or "").strip()[:_MAX_RESTORED_CHARS]
            if content and role == "user":
                add_user_turn(self.session_id, content)
            elif content and role == "assistant":
                add_assistant_turn(self.session_id, content)

    async def _on_query(self, message: dict) -> None:
        question = str(message.get("query") or "").strip()[:_MAX_QUESTION_CHARS]
        if question:
            await self._answer(
                question, _count(message.get("turn")), message.get("tts") is not False, _count(message.get("heard")))

    async def _on_audio_start(self, message: dict) -> None:
        self._utterance = Utterance(
            turn=_count(message.get("turn")) or 0,
            speak=message.get("tts") is not False,
            interrupts=_count(message.get("interrupts")),
            heard=_count(message.get("heard")) or 0,
        )

    def _on_audio(self, samples: bytes) -> None:
        if self._utterance and len(self._utterance.audio) < _MAX_UTTERANCE_BYTES:
            self._utterance.audio.extend(samples)

    async def _on_audio_end(self, message: dict) -> None:
        if self._utterance:
            self._utterances.put_nowait(self._utterance)
            self._utterance = None

    async def _on_audio_abort(self, message: dict) -> None:
        self._utterance = None

    async def _on_cancel(self, message: dict) -> None:
        async with self._turn_lock:
            await self._stop_reply(_count(message.get("heard")))

    async def _on_reset(self, message: dict) -> None:
        async with self._turn_lock:
            await self._stop_reply()
            get_conversation_manager().clear_history(self.session_id)

    async def _on_ping(self, message: dict) -> None:
        await self._send("pong")

    # --- Speech recognition ---

    async def _recognise_utterances(self) -> None:
        """Turns finished utterances into questions, one at a time and in order"""
        while True:
            utterance = await self._utterances.get()
            try:
                await self._recognise(utterance)
            except WebSocketDisconnect:
                return
            except Exception:
                logger.exception("Could not handle speech (session=%s)", self.session_id)
                await self._send("no_speech", turn=utterance.turn)

    async def _recognise(self, utterance: Utterance) -> None:
        text = ""
        if len(utterance.audio) >= _MIN_UTTERANCE_BYTES:
            try:
                text = (await self._transcriber.transcribe(bytes(utterance.audio))).text
            except TranscriptionUnavailable:
                await self._send("stt_unavailable", turn=utterance.turn)
                return

        async with self._turn_lock:
            reply = self._reply
            interrupted = reply if reply and reply.turn == utterance.interrupts else None

            if text and interrupted and utterance.heard:
                # The last sentence heard, and the one before it: an echo can trail
                # behind, and transcription blurs where one ends.
                nearby = interrupted.sentences[max(0, utterance.heard - 2):utterance.heard + 1]
                if is_echo(text, nearby):
                    logger.info("Ignored our own echo: %r", text)
                    text = ""

            if not text:
                await self._send("no_speech", turn=utterance.turn)
                return

            continues = None
            if interrupted and not utterance.heard:
                # They paused, we took it for the end, and they carried on before
                # hearing a word back. That is one question, not two.
                continues = interrupted.turn
                text = f"{interrupted.question} {text}"

            await self._stop_reply(utterance.heard if interrupted else None)
            if continues is not None:
                get_conversation_manager().drop_last(self.session_id, "user")

            await self._send("transcript", turn=utterance.turn, text=text, continues=continues)
            self._start_reply(text, utterance.turn, utterance.speak)

    # --- Replying ---

    async def _answer(self, question: str, turn: int | None, speak: bool, heard: int | None) -> None:
        async with self._turn_lock:
            await self._stop_reply(heard)
            self._start_reply(question, turn, speak)

    def _start_reply(self, question: str, turn: int | None, speak: bool) -> None:
        add_user_turn(self.session_id, question)
        self._reply = Reply(turn, question)
        self._reply.task = asyncio.create_task(self._run_reply(self._reply, speak))

    async def _stop_reply(self, heard: int | None = None) -> None:
        """
        Abandon the current reply, if there is one.

        Args:
            heard: how many of its sentences the user heard. The rest is dropped from
                the conversation too, or the assistant would later refer to things it
                never got to say. None keeps everything written so far.
        """
        reply, self._reply = self._reply, None
        if reply is None:
            return

        if reply.task and not reply.task.done():
            reply.task.cancel()
            await asyncio.gather(reply.task, return_exceptions=True)
        elif heard is None:
            return  # It had already finished, and is remembered in full.

        remembered = reply.text if heard is None else " ".join(reply.sentences[:heard])
        if reply.is_recorded:
            get_conversation_manager().drop_last(self.session_id, "assistant")
        if remembered.strip():
            add_assistant_turn(self.session_id, remembered.strip())

    async def _run_reply(self, reply: Reply, speak: bool) -> None:
        turn = reply.turn
        logger.info("Question (session=%s): %s", self.session_id, reply.question)
        try:
            await self._send("query_received", turn=turn, query=reply.question)
            if not await self._wait_for_index(0.3):
                await self._send("loading_manuals", turn=turn)
                await self._wait_for_index(45)

            await self._send("generating_response", turn=turn)
            history = get_history(self.session_id)[:-1]
            audio_format = PCM_FORMAT if self._streams_audio else MP3_FORMAT
            async with aclosing(stream_reply(reply.question, history, speak, audio_format)) as events:
                if self._streams_audio:
                    await self._forward_stream(reply, events)
                else:
                    await self._forward_simply(reply, events)
        except WebSocketDisconnect:
            pass
        except Exception as e:
            logger.exception("Reply failed (session=%s)", self.session_id)
            await self._send("error", turn=turn, message=describe_failure(e))

    def _record(self, reply: Reply, text: str) -> None:
        reply.text = text
        if text:
            add_assistant_turn(self.session_id, text)
            reply.is_recorded = True

    async def _forward_stream(self, reply: Reply, events) -> None:
        """For the web app: everything as soon as it exists"""
        turn = reply.turn or 0
        async for event in events:
            if isinstance(event, TextDelta):
                reply.text += event.text
                await self._send("response_delta", turn=turn, text=event.text)
            elif isinstance(event, TextDone):
                self._record(reply, event.text)
                await self._send("response_generated", turn=turn, response=event.text, sources=event.sources)
            elif isinstance(event, SentenceStart):
                reply.sentences.append(event.text)
                await self._send(
                    "sentence", turn=turn, index=event.index, text=event.text, has_audio=event.has_audio)
            elif isinstance(event, AudioChunk):
                await self._send_audio(turn, event.index, event.audio)
        await self._send("reply_done", turn=turn)

    async def _forward_simply(self, reply: Reply, events) -> None:
        """For scripts: one MP3 per sentence, then the whole text"""
        audio, finished = bytearray(), None

        async def flush() -> None:
            if audio:
                await self._send(
                    "audio", turn=reply.turn, data=base64.b64encode(audio).decode("ascii"), is_filler=False)
                audio.clear()

        async for event in events:
            if isinstance(event, TextDelta):
                reply.text += event.text
            elif isinstance(event, TextDone):
                self._record(reply, event.text)
                finished = event
            elif isinstance(event, SentenceStart):
                await flush()
                reply.sentences.append(event.text)
            elif isinstance(event, AudioChunk):
                audio.extend(event.audio)
        await flush()
        await self._send(
            "response_generated", turn=reply.turn, response=finished.text, sources=finished.sources)
