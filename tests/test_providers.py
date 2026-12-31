"""What happens when speech recognition or the language model misbehaves."""

import asyncio

import pytest

from src.config import config
from src.cooldowns import Cooldowns
from src.llm import groq_client
from src.voice.transcriber import Transcriber, TranscriptionUnavailable, is_noise


class HttpError(Exception):
    def __init__(self, status_code, headers=None):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.headers = headers or {}


def segment(no_speech=0.01, confidence=-0.2, repetition=1.2):
    return [{"no_speech_prob": no_speech, "avg_logprob": confidence, "compression_ratio": repetition}]


@pytest.mark.parametrize("text, segments, expected", [
    ("How do I reset my router?", segment(), False),
    ("Thank you.", segment(), False),                       # clearly said
    ("Thank you.", segment(no_speech=0.4), True),           # hallucinated from a cough
    ("Reset the router", segment(0.9, -1.2), True),
    ("I I I I I I I I", segment(repetition=5), True),
    ("...", [], True),
    ("Router, Wi-Fi, SSID, VLAN, DHCP", segment(), True),   # reciting its own prompt
    ("DHCP", segment(), False),
])
def test_noise_is_told_apart_from_speech(text, segments, expected):
    assert is_noise(text, segments) is expected


def test_only_failures_that_repeat_rest_a_provider():
    rests = Cooldowns()
    rests.note_failure("slow", TimeoutError())
    rests.note_failure("down", HttpError(500))
    rests.note_failure("limited", HttpError(429, {"retry-after": "30"}))
    rests.note_failure("no-credit", HttpError(401))
    assert rests.resting() == ["limited", "no-credit"]
    assert rests.usable(["limited", "slow", "down"]) == ["slow", "down"]


def test_everything_resting_still_gets_tried():
    rests = Cooldowns()
    rests.note_failure("a", HttpError(429))
    assert rests.usable(["a"]) == ["a"]


def test_a_provider_comes_back_after_its_rest():
    rests = Cooldowns()
    rests.note_failure("a", HttpError(429, {"retry-after": "0"}))
    assert not rests.is_resting("a")


def test_speech_recognition_falls_back_and_remembers():
    calls = []

    async def refuses(pcm):
        calls.append("first")
        raise HttpError(429)

    async def works(pcm):
        calls.append("second")
        return "hello"

    transcriber = Transcriber({"first": refuses, "second": works}, Cooldowns())
    assert asyncio.run(transcriber.transcribe(b"")).text == "hello"
    assert asyncio.run(transcriber.transcribe(b"")).engine == "second"
    assert calls == ["first", "second", "second"]


def test_speech_recognition_reports_when_nothing_works():
    async def broken(pcm):
        raise HttpError(500)

    with pytest.raises(TranscriptionUnavailable):
        asyncio.run(Transcriber({"only": broken}, Cooldowns()).transcribe(b""))


@pytest.fixture
def models(monkeypatch):
    """Scripted models: each is a list of things to say, or exceptions to raise"""
    scripts = {}

    class Model:
        def __init__(self, name):
            self.name = name

        async def astream(self, messages):
            for item in scripts[self.name]:
                if isinstance(item, Exception):
                    raise item
                yield item

    monkeypatch.setattr(config.groq, "model", "main")
    monkeypatch.setattr(config.groq, "fallback_models", ["spare"])
    monkeypatch.setattr(groq_client, "cooldowns", Cooldowns())
    monkeypatch.setattr(groq_client, "get_llm", lambda *a, model, **k: Model(model))
    return scripts


async def _collect():
    return "".join([t async for t in groq_client.stream_completion([{"role": "user", "content": "hi"}])])


@pytest.mark.parametrize("main", [[HttpError(429)], [HttpError(500)], [""]])
def test_another_model_answers_when_the_first_cannot(models, main):
    models.update(main=main, spare=["all", " good"])
    assert asyncio.run(_collect()) == "all good"


def test_a_reply_that_breaks_off_is_not_restarted_by_another_model(models):
    models.update(main=["half a", HttpError(500)], spare=["something else"])
    with pytest.raises(HttpError):
        asyncio.run(_collect())
