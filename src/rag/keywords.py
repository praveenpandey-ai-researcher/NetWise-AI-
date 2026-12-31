"""
Voice AI Assistant - Keyword Normalisation

Questions arrive as speech ("how do i reset my net gear router") and the manuals
are written for print ("Reset the NETGEAR router."). Both sides go through
`tokenize` so that they meet in the middle.

LangChain's BM25 default is a bare `text.split()`, under which "dhcp?" matches
neither "DHCP" nor "dhcp", and a spoken question barely matches anything.
"""

import re

# One spelling for things that are written, or misheard, in several ways.
_SPELLINGS = [
    (re.compile(r"\bwi[\s-]?fi\b|\bwireless\b"), "wifi"),
    (re.compile(r"\bv[\s-]?lans?\b|\bvirtual lans?\b"), "vlan"),
    (re.compile(r"\bnet[\s-]?gear\b"), "netgear"),
    (re.compile(r"\bt\.?\s?p\.?[\s-]?link\b"), "tplink"),
    (re.compile(r"\br[\s-]?7000\b"), "r7000"),
    (re.compile(r"\brax[\s-]?10\b"), "rax10"),
    (re.compile(r"\b(?:archer\s)?c[\s-]?1200\b"), "c1200"),
    (re.compile(r"\bpass\s?(?:word|phrase|code)s?\b"), "password"),
    (re.compile(r"\brunning[\s-]config(?:uration)?\b"), "running-config"),
    (re.compile(r"\bstart\s?-?up[\s-]config(?:uration)?\b"), "startup-config"),
]

_STOPWORDS = frozenset("""
a about also am an and any are as at be been but by can could did do does for from get go going
good had has have he hello her hey hi him his how i if in into is it its just know let like me my
need no not now of off ok okay on one or our out please really should show so some something than
that the their them then there these they thing things this those to too uh um up us use using
want was way we well were what when where which while who why will with would you your
""".split())

_WORD = re.compile(r"[a-z0-9]+(?:[.\-/][a-z0-9]+)*")
_SUFFIXES = ("ations", "ation", "ings", "ing", "ies", "ied", "es", "ed", "s")


def _stem(word: str) -> str:
    """Crude on purpose: it only has to treat both sides the same way"""
    if len(word) < 5 or not word.isalpha():
        return word
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[:-len(suffix)] + ("y" if suffix in ("ies", "ied") else "")
            break
    return word[:-1] if len(word) > 4 and word.endswith("e") else word


def normalise(text: str) -> str:
    """Lower-case, with product and protocol names spelled one way"""
    text = text.lower().replace("’", "'")
    for pattern, spelling in _SPELLINGS:
        text = pattern.sub(spelling, text)
    return re.sub(r"'\w+", "", text)  # what's -> what


def tokenize(text: str) -> list[str]:
    """Searchable tokens, in order, repeats included"""
    return [_stem(w) for w in _WORD.findall(normalise(text)) if w not in _STOPWORDS]
