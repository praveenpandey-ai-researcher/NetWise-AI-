"""
Voice AI Assistant - Speech Recognition for the web app

Turns the microphone audio a browser streams to us into text.

The web app used to rely on the browser's own SpeechRecognition API. Brave blocks
it, Firefox never shipped it, and where it does exist it cannot listen while the
assistant is talking. Recognising speech here works in every browser and uses the
Groq key the app already needs.
"""

import io
import logging
import re
import time
import wave
from dataclasses import dataclass
from typing import Awaitable, Callable

from src.config import config
from src.cooldowns import Cooldowns, cooldowns

logger = logging.getLogger("netwise.stt")

# What the browser sends: 16-bit little-endian mono PCM.
SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE * 2

# Shown to Whisper as preceding text, so it spells the domain's vocabulary properly
# ("VLAN" rather than "V land").
_VOCABULARY = (
    "NetWise, a networking assistant. Router, Wi-Fi, SSID, VLAN, DHCP, DNS, NAT, OSPF, BGP, "
    "subnet, firmware, NETGEAR Nighthawk, TP-Link Archer, Cisco IOS, ASUS, Juniper, Aruba."
)

# Whisper was trained on subtitles. Given a cough or a door slam it tends to
# produce the most common ones instead of nothing.
_STOCK_PHRASES = {
    "you", "thank you", "thank you very much", "thank you so much", "thanks",
    "thanks for watching", "thank you for watching", "please subscribe",
    "bye", "bye bye", "so", "the", "oh", "hmm", "mm", "um", "uh",
}


class TranscriptionUnavailable(Exception):
    """No speech recognition provider could be reached"""


@dataclass(frozen=True)
class Transcription:
    """What was said. `text` is empty if it was only noise."""
    text: str
    engine: str
    latency_ms: float


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+(?:['’][^\W_]+)*", text.lower())


def is_noise(text: str, segments: list[dict]) -> bool:
    """
    Decide whether a Whisper result is a hallucination rather than speech.

    Getting this wrong is very noticeable: every false positive is an answer to a
    question nobody asked.
    """
    words = _words(text)
    if not words:
        return True

    # Handed near-silence, Whisper sometimes recites its own prompt.
    if len(words) >= 4 and " ".join(words) in " ".join(_words(_VOCABULARY)):
        return True

    if not segments:
        return False

    no_speech = min(s.get("no_speech_prob", 0.0) for s in segments)
    confidence = max(s.get("avg_logprob", 0.0) for s in segments)
    repetition = max(s.get("compression_ratio", 0.0) for s in segments)

    if no_speech > 0.6 and confidence < -0.7:
        return True
    if repetition > 2.8:
        return True  # "I I I I I I ..." and friends
    return " ".join(words) in _STOCK_PHRASES and (no_speech > 0.15 or confidence < -0.8)


def pcm_to_wav(pcm: bytes) -> bytes:
    """Wrap raw samples in a WAV header, which is all Whisper needs"""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


_groq_client = None


def get_groq_client():
    """
    One client for the life of the process: a new one per call would pay for a fresh
    TLS handshake on every sentence.
    """
    global _groq_client
    if _groq_client is None:
        from groq import AsyncGroq
        # No built-in retries: moving on to the next engine is quicker than waiting.
        _groq_client = AsyncGroq(api_key=config.groq.api_key, max_retries=0, timeout=15)
    return _groq_client


def _groq_engine(model: str) -> Callable[[bytes], Awaitable[str]]:
    async def recognise(pcm: bytes) -> str:
        options = {} if config.voice.language == "auto" else {"language": config.voice.language}
        result = await get_groq_client().audio.transcriptions.create(
            file=("speech.wav", pcm_to_wav(pcm), "audio/wav"),
            model=model,
            prompt=_VOCABULARY,
            response_format="verbose_json",
            temperature=0,
            **options,
        )
        segments = [
            s if isinstance(s, dict) else s.model_dump()
            for s in (getattr(result, "segments", None) or [])
        ]
        text = (result.text or "").strip()
        if is_noise(text, segments):
            logger.info("Ignored as noise: %r", text)
            return ""
        return text

    return recognise


def _elevenlabs_engine(model: str) -> Callable[[bytes], Awaitable[str]]:
    async def recognise(pcm: bytes) -> str:
        from src.voice.tts_integration import get_async_client

        options = {} if config.voice.language == "auto" else {"language_code": config.voice.language}
        result = await get_async_client().speech_to_text.convert(
            model_id=model,
            file=("speech.pcm", pcm, "application/octet-stream"),
            file_format="pcm_s16le_16",
            tag_audio_events=False,
            **options,
        )
        text = (getattr(result, "text", "") or "").strip()
        return "" if is_noise(text, []) else text

    return recognise


def default_engines() -> dict[str, Callable[[bytes], Awaitable[str]]]:
    """Every engine we hold a key for, best first"""
    engines = {}
    if config.groq.api_key:
        for model in config.groq.stt_models:
            engines[f"groq/{model}"] = _groq_engine(model)
    if config.elevenlabs.api_key and config.elevenlabs.stt_model:
        engines[f"elevenlabs/{config.elevenlabs.stt_model}"] = _elevenlabs_engine(config.elevenlabs.stt_model)
    return engines


class Transcriber:
    """Runs speech through the first recognition engine that will take it"""

    def __init__(self, engines: dict[str, Callable[[bytes], Awaitable[str]]] = None, rests: Cooldowns = None):
        self._engines = default_engines() if engines is None else engines
        self._rests = rests or cooldowns

    @property
    def available(self) -> bool:
        return bool(self._engines)

    async def transcribe(self, pcm: bytes) -> Transcription:
        """
        Args:
            pcm: 16 kHz, 16-bit, mono samples

        Raises:
            TranscriptionUnavailable: every engine failed
        """
        started = time.perf_counter()
        for name in self._rests.usable(list(self._engines)):
            try:
                text = await self._engines[name](pcm)
            except Exception as e:
                logger.warning("Speech recognition with %s failed: %s", name, e)
                self._rests.note_failure(name, e)
                continue

            latency_ms = (time.perf_counter() - started) * 1000
            logger.info("%.1fs of speech -> %d chars via %s in %.0fms",
                        len(pcm) / BYTES_PER_SECOND, len(text), name, latency_ms)
            return Transcription(text, name, latency_ms)

        raise TranscriptionUnavailable("No speech recognition engine is available")
