"""
Voice AI Assistant - Manual Catalogue

What each source document is called, and which words in a question point to it.
"My R7000 is slow" should search the R7000 manual, not every page in the library
that happens to contain "slow".
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from src.rag.keywords import tokenize


@dataclass(frozen=True)
class Manual:
    title: str
    names: frozenset[str]  # tokens that mean this product


def _manual(title: str, names: str) -> Manual:
    return Manual(title, frozenset(tokenize(names)))


_KNOWN = {
    "R7000_UM.pdf": _manual("NETGEAR Nighthawk R7000 manual", "netgear nighthawk r7000"),
    "RAX10_UM_EN.pdf": _manual("NETGEAR RAX10 manual", "netgear nighthawk rax10"),
    "Archer_C1200(US)_V1_UG.pdf": _manual("TP-Link Archer C1200 guide", "tplink archer c1200"),
    "routconf.pdf": _manual("Cisco 850/870 router configuration guide", "cisco ios 850 870"),
    "cf-15-1s-book.pdf": _manual("Cisco IOS configuration fundamentals", "cisco ios"),
    "troubleshooting-guide-for-cisco-catalyst-8000v-edge-software.pdf":
        _manual("Cisco Catalyst 8000V troubleshooting guide", "cisco catalyst 8000v"),
    "Multi-Vendor Enterprise Networking Guide":
        _manual("Multi-vendor networking guide", "cisco ios juniper junos aruba asus"),
}


def describe(source: str, vendor: str = None) -> Manual:
    """Look up a source document. PDFs added later are described by their file name."""
    if source in _KNOWN:
        return _KNOWN[source]

    words = re.sub(r"[_()\-\s]+", " ", Path(source).stem).strip()
    models = [w for w in words.split() if re.search(r"\d", w) and re.search(r"[a-z]", w, re.I) and len(w) > 2]
    return _manual(words or "Manual", " ".join([vendor or "", *models]))


def named_in(tokens: Iterable[str], manuals: dict[str, Manual]) -> set[str]:
    """
    The sources a question names, most specific match only.

    "netgear" picks both NETGEAR manuals; "netgear r7000" picks just the one.
    Empty when no product is mentioned.
    """
    asked = set(tokens)
    matches = {source: len(manual.names & asked) for source, manual in manuals.items()}
    best = max(matches.values(), default=0)
    return {source for source, count in matches.items() if count == best} if best else set()
