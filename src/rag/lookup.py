"""
Voice AI Assistant - Manual Lookup

Decides whether a question needs the manuals at all, and turns the best matching
chunks into passages worth showing to the LLM.
"""

import asyncio
from dataclasses import dataclass

from src.config import config
from src.rag.hybrid_retriever import HybridRetriever, get_retriever
from src.rag.keywords import tokenize
from src.rag.manuals import describe
from src.rag.query_rewriter import has_anaphoric_references

# Any of these makes a question worth looking up. Matched as whole normalised words:
# the substring test this replaces sent "that was a great trip" to the manuals,
# because "trip" contains "ip".
_TOPICS = frozenset(tokenize("""
    router switch modem gateway wifi network internet ethernet cable lan wan vlan subnet ip ipv4 ipv6 address
    dns dhcp nat ospf bgp eigrp rip stp vpn ssid password login admin firmware upgrade update reboot restart reset
    port forwarding firewall acl interface ping traceroute telnet ssh console cli ios config configure
    configuration command banner qos bandwidth latency speed slow signal band channel guest parental block
    website usb printer led light button backup restore packet drops connect connection disconnected offline
    mesh extender bridge trunk mac mtu pppoe upnp dmz wpa wpa2 wpa3 security encryption running-config
    startup-config netgear nighthawk r7000 rax10 cisco catalyst 8000v tplink archer c1200 juniper junos aruba asus
"""))

# Replies that only make sense as a continuation of what was just being discussed.
_CONTINUATIONS = frozenset(tokenize("yes yeah yep sure continue next more again repeat ahead else then steps"))
_SMALL_TALK = frozenset(tokenize("thanks thank great cool nice perfect awesome bye goodbye morning evening"))


@dataclass(frozen=True)
class Passage:
    text: str
    manual: str
    page: int | None


def _on_topic(tokens: list[str]) -> bool:
    return not _TOPICS.isdisjoint(tokens)


def plan_search(question: str, history: list[dict]) -> tuple[str, str] | None:
    """
    Work out what to search for.

    Returns:
        (question, earlier question it builds on), or None if the manuals cannot help
    """
    tokens = tokenize(question)
    is_follow_up = has_anaphoric_references(question) or not _CONTINUATIONS.isdisjoint(tokens)
    is_small_talk = bool(tokens) and _SMALL_TALK.issuperset(tokens)

    if is_small_talk or not (is_follow_up or _on_topic(tokens)):
        return None

    earlier = ""
    if is_follow_up:
        # "And how long do I hold it for?" says nothing by itself. Search with the
        # last question that did.
        earlier = next(
            (turn["content"] for turn in reversed(history)
             if turn["role"] == "user" and _on_topic(tokenize(turn["content"]))),
            "",
        )
        if not earlier and not _on_topic(tokens):
            return None

    return question, earlier


def _search(retriever: HybridRetriever, question: str, earlier: str) -> list[Passage]:
    documents, _ = retriever.search(question, top_k=config.rag.rerank_top_k, context=earlier)

    passages, used = [], set()
    for document in documents:
        if id(document) in used:
            continue
        used.add(id(document))
        text = document.page_content

        # Chunks are short, and instructions tend to run on into the next one.
        following = retriever.following(document)
        if following is not None and id(following) not in used:
            used.add(id(following))
            text = f"{text} {following.page_content}"

        meta = document.metadata
        passages.append(Passage(
            text=text.strip(" ."),
            manual=describe(meta.get("source", ""), meta.get("vendor")).title,
            page=meta.get("page"),
        ))
    return passages


async def find_passages(question: str, history: list[dict]) -> list[Passage]:
    """Passages from the manuals that bear on a question. Empty for small talk."""
    retriever = get_retriever()
    plan = plan_search(question, history)
    if plan is None or not retriever.is_ready:
        return []
    # CPU-bound, and the free Render instance has a tenth of a core.
    return await asyncio.to_thread(_search, retriever, *plan)
