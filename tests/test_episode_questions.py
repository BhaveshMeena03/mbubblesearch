"""The three questions on each episode's page (scripts/episode_questions.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import episode_questions as eq

ROOT = Path(__file__).resolve().parent.parent
SAID = """title: best trades of 2026
show: threadguy

threadguy grades his trades. silver ran from 55 to 100.
- justin drake's bunker mode comment, btc down 41%"""


def test_a_reply_is_read_whatever_is_around_it():
    raw = ('Here you go:\n["How far did silver run?", "Why did Justin Drake move Bitcoin?", '
           '"What did ThreadGuy grade?"]\nHope that helps')
    assert eq.read(raw, SAID + " bitcoin") == [
        "How far did silver run?", "Why did Justin Drake move Bitcoin?", "What did ThreadGuy grade?"]


@pytest.mark.parametrize("raw", ["", "no list here", "[not json", "{}", "[1, null, {}]", None])
def test_a_reply_that_is_not_a_list_of_questions_is_none(raw):
    assert eq.read(raw, SAID) == []


@pytest.mark.parametrize("question", [
    "What did Vitalik Buterin say?",                # nobody said his name
    "Why did silver run to 250?",                   # nor that number
    "What happens in this episode with silver?",
    "Why does the host like silver so much?",
    "Silver ran a long way.",
    "Why?",
    "Why did silver run? And what then?",
    "What about <b>silver</b> this year?",
    "How " + "very " * 20 + "far did silver run?",
])
def test_a_question_the_summary_does_not_answer_or_that_needs_the_page_is_dropped(question):
    assert eq.read(json.dumps([question]), SAID) == []


def test_dashes_and_repeats_are_tidied_away():
    raw = json.dumps(["Why did silver run \u2014 and stop?", "why did silver run, and stop?"])
    assert eq.read(raw, SAID) == ["Why did silver run, and stop?"]


def test_what_ships_is_for_pages_that_exist_and_passes_its_own_rules():
    from app import main

    pages = {e["id"]: e for e in main._episode_catalog()}
    store = json.loads(eq.OUT.read_text())
    assert len(store) >= 0.95 * len(pages)
    assert sum(len(q) == 3 for q in store.values()) >= 0.85 * len(store)
    for ident, questions in store.items():
        assert len(questions) <= 3
        said = eq.source(pages[ident]).lower() if ident in pages else None
        for question in questions:
            assert "\u2014" not in question and question.endswith("?")
            assert said is None or eq.fits(question, said), (ident, question)
