"""
Voice AI Assistant - Speakable Text

Rewrites text the way a person would read it aloud. The reply on screen keeps
"192.168.1.1" and "5 GHz"; the voice gets "192 dot 168 dot 1 dot 1" and
"5 gigahertz". The fast ElevenLabs models do not do this for us, and a networking
assistant says such things in most of its answers.
"""

import re

_UNITS = {
    "ghz": "gigahertz", "mhz": "megahertz", "khz": "kilohertz",
    "gbps": "gigabits per second", "mbps": "megabits per second", "kbps": "kilobits per second",
    "tb": "terabytes", "gb": "gigabytes", "mb": "megabytes", "kb": "kilobytes",
    "ms": "milliseconds", "dbm": "decibel-milliwatts", "db": "decibels", "ft": "feet",
}

_REWRITES = [
    # Markdown the model was told not to write, but sometimes does.
    (re.compile(r"\[([^\]]+)\]\([^)]*\)"), r"\1"),
    (re.compile(r"^\s{0,3}(?:#{1,6}|>)\s+", re.M), ""),
    (re.compile(r"^\s*[-*•]\s+", re.M), ""),
    (re.compile(r"\*\*|__|`+|(?<!\w)\*(?=\S)|(?<=\S)\*(?!\w)"), ""),

    (re.compile(r"\be\.g\.,?", re.I), "for example,"),
    (re.compile(r"\bi\.e\.,?", re.I), "that is,"),

    # Menu paths: "Advanced > Wireless"
    (re.compile(r"\s*(?:->|→|»|\s>\s)\s*"), ", then "),
    (re.compile(r"\s+&\s+"), " and "),
]

_URL = re.compile(r"\b(?:https?://)?(?:www\.)?((?:[a-z0-9-]+\.)+(?:com|net|org|io|dev|app|local|co|gov|edu))\b(/(?:[^\s,;:!?]*[^\s,;:!?.])?)?", re.I)
_IPV4 = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})(?:/(\d{1,2}))?\b")
_RANGE = re.compile(r"(?<![\w.-])(\d+(?:\.\d+)?)\s?[-–—]\s?(\d+(?:\.\d+)?)(?![\w.]*-)(?!\.\d)")
_QUANTITY = re.compile(r"(\d)\s?(" + "|".join(sorted(_UNITS, key=len, reverse=True)) + r")\b", re.I)
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+")


def _say_url(match: re.Match) -> str:
    path = "".join(f" slash {part}" for part in (match.group(2) or "").split("/") if part)
    return (match.group(1) + path).replace(".", " dot ")


def _say_ip(match: re.Match) -> str:
    spoken = match.group(1).replace(".", " dot ")
    return f"{spoken} slash {match.group(2)}" if match.group(2) else spoken


def to_speakable(text: str) -> str:
    """Rewrite one sentence of a reply for text-to-speech"""
    for pattern, replacement in _REWRITES:
        text = pattern.sub(replacement, text)

    text = _URL.sub(_say_url, text)
    text = _IPV4.sub(_say_ip, text)
    text = _RANGE.sub(r"\1 to \2", text)
    text = _QUANTITY.sub(lambda m: f"{m.group(1)} {_UNITS[m.group(2).lower()]}", text)
    text = _EMOJI.sub("", text)
    return re.sub(r"\s+", " ", text).strip()
