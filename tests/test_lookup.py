"""Finding the right manual pages, against the real manuals."""

import json

import pytest

from src.config import config
from src.pipeline.reply_stream import build_messages, cite, split_sentences
from src.rag import document_loader
from src.rag.document_loader import load_chunk_cache
from src.rag.hybrid_retriever import HybridRetriever
from src.rag.lookup import Passage, _search, plan_search

HISTORY = [
    {"role": "user", "content": "How do I reset my NETGEAR R7000?"},
    {"role": "assistant", "content": "Hold the reset button."},
]


@pytest.fixture(scope="module")
def retriever():
    retriever = HybridRetriever(load_chunk_cache())
    retriever.initialize()
    return retriever


@pytest.mark.parametrize("question", [
    "hello", "thanks", "great, thank you", "what's the weather like", "that was a great trip",
])
def test_small_talk_skips_the_manuals(question):
    assert plan_search(question, HISTORY[:0]) is None


def test_a_full_question_stands_alone():
    assert plan_search("What is DHCP?", HISTORY) == ("What is DHCP?", "")


def test_a_follow_up_brings_the_question_it_builds_on():
    assert plan_search("And how long do I hold it for?", HISTORY) == (
        "And how long do I hold it for?", HISTORY[0]["content"])


@pytest.mark.parametrize("question, manual", [
    ("How do I factory reset my NETGEAR R7000?", "R7000"),
    ("How do I set up parental controls on a TP-Link Archer C1200?", "Archer"),
])
def test_naming_a_product_finds_its_own_manual(retriever, question, manual):
    passages = _search(retriever, question, "")
    assert passages and all(manual in p.manual for p in passages)


def test_the_committed_chunks_match_the_manuals():
    # If this fails, a file in data/ changed: run `python -m scripts.build_index`.
    assert load_chunk_cache()


def test_stale_chunks_are_rebuilt(tmp_path, monkeypatch):
    path = tmp_path / "chunks.json"
    path.write_text(json.dumps({
        "chunk_size": config.rag.chunk_size, "chunk_overlap": config.rag.chunk_overlap,
        "sources": {"old.pdf": 1}, "chunks": [{"page_content": "old"}],
    }), encoding="utf-8")
    assert load_chunk_cache(path) == []
    monkeypatch.setattr(document_loader, "_source_sizes", lambda: {"old.pdf": 1})
    assert len(load_chunk_cache(path)) == 1


def test_sentences_are_split_without_losing_text():
    done, rest = split_sentences("Unplug the router. Wait ten seconds! Then plug")
    assert (done, rest) == (["Unplug the router.", "Wait ten seconds!"], "Then plug")


def test_addresses_and_abbreviations_do_not_end_a_sentence():
    text = "Open 192.168.1.1 in a browser, e.g. Chrome, and sign in"
    assert split_sentences(text) == ([], text)


def test_the_prompt_keeps_the_conversation_and_the_excerpts():
    messages = build_messages("How long?", HISTORY, [Passage("Seven seconds.", "R7000 manual", 9)])
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "system", "user"]
    assert "Seven seconds." in messages[-1]["content"] and "How long?" in messages[-1]["content"]


def test_sources_are_grouped_by_manual():
    passages = [Passage("", "A", 9), Passage("", "B", None), Passage("", "A", 2)]
    assert cite(passages) == [{"manual": "A", "pages": [2, 9]}, {"manual": "B", "pages": []}]
