"""
Voice AI Assistant - ElevenLabs TTS Integration
Provides text-to-speech conversion with streaming support
"""

import asyncio
import logging
import tempfile
import time
import os
import subprocess
from pathlib import Path
from typing import AsyncGenerator, Tuple

from elevenlabs import ElevenLabs
from elevenlabs.client import AsyncElevenLabs

from src.config import config
from src.cooldowns import cooldowns

logger = logging.getLogger("netwise.tts")

# Raw samples, so the browser can start playing the first 100 ms while the rest of
# the sentence is still being synthesised. An MP3 has to arrive whole first.
PCM_SAMPLE_RATE = 24_000
PCM_FORMAT = f"pcm_{PCM_SAMPLE_RATE}"
_PCM_CHUNK_BYTES = PCM_SAMPLE_RATE * 2 // 10  # 100 ms

MP3_FORMAT = "mp3_44100_64"
_MP3_CHUNK_BYTES = 16_384

_PROVIDER = "elevenlabs/tts"


class SpeechUnavailable(Exception):
    """ElevenLabs cannot speak right now (out of credit, rate limited, no key)"""


_async_client: AsyncElevenLabs | None = None


def get_async_client() -> AsyncElevenLabs:
    """The shared client. Reusing it keeps the connection open between sentences."""
    global _async_client
    if _async_client is None:
        _async_client = AsyncElevenLabs(api_key=config.elevenlabs.api_key, timeout=30)
    return _async_client


def get_elevenlabs_client() -> ElevenLabs:
    """Get a configured ElevenLabs client"""
    return ElevenLabs(api_key=config.elevenlabs.api_key)


async def stream_text_to_speech(
    text: str,
    voice_id: str = None,
    model_id: str = None,
    output_format: str = PCM_FORMAT,
) -> AsyncGenerator[bytes, None]:
    """
    Stream text to speech for lower latency

    Yields:
        Audio chunks as they become available

    Raises:
        SpeechUnavailable: nothing can be spoken; callers should fall back
    """
    if not config.elevenlabs.api_key:
        raise SpeechUnavailable("ELEVENLABS_API_KEY is not set")
    if cooldowns.is_resting(_PROVIDER):
        # Fail at once rather than after another doomed round trip, so the browser's
        # own voice can take over without an awkward pause before every sentence.
        raise SpeechUnavailable("ElevenLabs refused a recent request")

    chunk_size = _PCM_CHUNK_BYTES if output_format.startswith("pcm") else _MP3_CHUNK_BYTES
    try:
        async for chunk in get_async_client().text_to_speech.stream(
            voice_id=voice_id or config.elevenlabs.voice_id,
            text=text,
            model_id=model_id or config.elevenlabs.model,
            output_format=output_format,
            request_options={"chunk_size": chunk_size},
        ):
            yield chunk
    except Exception as e:
        cooldowns.note_failure(_PROVIDER, e)
        raise SpeechUnavailable(str(e)) from e


async def text_to_speech(
    text: str,
    voice_id: str = None,
    model_id: str = None
) -> Tuple[bytes, float]:
    """
    Convert text to speech and return a complete MP3

    Returns:
        Tuple of (audio_bytes, latency_ms)
    """
    start_time = time.time()
    chunks = [c async for c in stream_text_to_speech(text, voice_id, model_id, MP3_FORMAT)]
    return b"".join(chunks), (time.time() - start_time) * 1000


async def save_audio_to_file(audio_bytes: bytes, filepath: str | Path) -> None:
    """Save audio bytes to a file"""
    filepath = Path(filepath)
    
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(
        None,
        lambda: filepath.write_bytes(audio_bytes)
    )


async def play_audio(audio_bytes: bytes) -> None:
    """Play audio bytes (saves to temp file and plays with system player)"""
    # Save to temp file
    with tempfile.NamedTemporaryFile(suffix='.mp3', delete=False) as f:
        f.write(audio_bytes)
        temp_path = f.name
    
    print(f"🔊 Audio saved to: {temp_path}")
    
    # Try to play using system command
    try:
        if os.name == 'nt':  # Windows
            subprocess.run(['start', '', temp_path], shell=True, check=False)
        elif os.uname().sysname == 'Darwin':  # macOS
            subprocess.run(['afplay', temp_path], check=False)
        else:  # Linux
            subprocess.run(['aplay', temp_path], check=False)
    except Exception as e:
        print(f"Could not auto-play audio: {e}")
        print(f"Audio file saved at: {temp_path}")


async def get_voices() -> list[dict]:
    """Get available voices from ElevenLabs"""
    client = get_elevenlabs_client()
    
    loop = asyncio.get_event_loop()
    response = await loop.run_in_executor(
        None,
        lambda: client.voices.get_all()
    )
    
    return [
        {
            'voice_id': v.voice_id,
            'name': v.name or 'Unknown',
        }
        for v in response.voices
    ]
