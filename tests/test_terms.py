"""The exact-token index, and the promise that it can only add.

Semantic search is weak on rare tokens: a name or a number is one word in
four hundred and barely moves an embedding, so the passage that literally
contains it can rank below passages merely about the same subject. Three
misses in one day came from that.

The rule this file exists to hold is that the fix is strictly additive. It
contributes candidates to the pool the reranker already scores. It must
never reorder, never drop, and never be able to turn a working answer into
a worse one — retrieval quality is the product.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.terms import TermIndex  # noqa: E402

INDEX = ROOT / "data" / "term_index.json"


def test_the_shipped_index_covers_the_queries_that_failed():
    """Each of these missed in production, and each is in the archive."""
    terms = TermIndex()
    assert len(terms) > 1000, "the index looks empty"

    for query in ("what did andre say",
                  "what did mayne n ansem talk about",
                  "who made 54 million on the drop",
                  # Guests on their third title, lost to a two-title limit
                  # until 22 Oct 2026.
                  "what did mizkif say",
                  "what did rasmr say about hype"):
        assert terms.lookup(query), query


def test_a_word_in_three_titles_is_not_a_name_because_of_it():
    """"sec" reached the name tier with the third title; it is "one sec"."""
    assert not TermIndex().lookup("hold on one sec")


def test_it_stays_out_of_the_way_of_questions_that_work():
    """A query with no rare token contributes nothing, so those searches
    are byte-for-byte what they were before this existed."""
    terms = TermIndex()
    for query in ("what did they say about pump fun fees",
                  "what did ansem say about solana"):
        assert terms.lookup(query) == [], query


def test_a_missing_index_is_not_an_error(tmp_path):
    """Absent or unreadable degrades to the old behaviour, silently and
    on purpose: search must not fail because an optimisation is missing."""
    assert TermIndex(tmp_path / "nope.json").lookup("what did andre say") == []

    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert TermIndex(broken).lookup("what did andre say") == []


def test_a_bare_number_is_not_indexed_but_a_phrase_is():
    """"54" is in dozens of windows and says nothing; "54 million" is in
    a handful and is the whole question.

    The count is a band rather than an exact number. This asserted
    exactly one window and went red the day four more broadcasts were
    indexed and another episode happened to say "54 million" -- a true
    fact about a growing archive failing a test about the indexer. What
    the indexer promises is that a bare number is dropped and a phrase
    is kept and stays selective; how many windows say a given phrase is
    the corpus's business, not this file's.
    """
    raw = json.loads(INDEX.read_text())
    assert "54" not in raw["terms"], "a bare number carries no question"
    assert "54 million" in raw["terms"], "the phrase is the whole question"
    windows = raw["terms"]["54 million"]
    assert 1 <= len(windows) <= 20, (
        f"{len(windows)} windows: selective enough to be worth a lookup, "
        "and if this ever grows past the cap the phrase has stopped "
        "identifying a moment")


def test_lookups_are_capped():
    """This only needs to put a few candidates in front of the reranker.
    Flooding the pool would let a keyword match crowd out the embedding's
    own choices, which is the one thing it must not do."""
    terms = TermIndex()
    assert len(terms.lookup("kimchi", limit=3)) <= 3
    assert len(terms.lookup("kimchi")) <= 8


def test_rarest_terms_come_first():
    """A token in two windows says far more about what was meant than one
    in fifty, and only the first few survive the cap."""
    terms = TermIndex()
    raw = json.loads(INDEX.read_text())
    # "andre" is rare, "trading" is not; the rare one must lead.
    picked = terms.lookup("what did andre say about trading", limit=3)
    andre_ids = {raw["ids"][i] for i in raw["terms"]["andre"]}
    assert picked and picked[0] in andre_ids


# ---- every archive, ranked lookups -------------------------------------
# Every archive used to load Market Bubble's index, so ThreadGuy, MCG,
# Elon and The Record had no exact matching at all. Two questions missed
# on ThreadGuy because of it: "what did blurr say about bucket shops" and
# "what did threadguy say about the anthropic s-1".

import gzip  # noqa: E402

from app.podcast import PodcastIndex  # noqa: E402
from app.schemas import PodcastHit  # noqa: E402
from app.terms import path_for, words, worth_indexing  # noqa: E402


def test_hyphens_are_optional_so_s1_and_s_1_are_one_word():
    """The title said "S-1", the transcript "S1", the question "S-1"."""
    assert words("the Anthropic S-1 leaked") == ["the", "anthropic", "s1", "leaked"]
    assert words("Anthropic S1") == ["anthropic", "s1"]


def test_two_characters_count_when_they_mix_letters_and_digits():
    assert worth_indexing("s1") and worth_indexing("q3")
    assert not worth_indexing("is") and not worth_indexing("ok")
    assert not worth_indexing("10")


def test_each_archive_reads_its_own_index():
    assert path_for("podcast") == INDEX
    assert path_for("threadguy").name == "terms_threadguy.json.gz"
    for name in ("threadguy", "mcg", "elon", "tradfi"):
        assert len(TermIndex(path_for(name))) > 1000, name


def test_the_threadguy_index_holds_the_words_that_missed():
    """Short words of letters and digits ("s1", "q3") were dropped before
    the tokenizer learned to keep them, and searches for them missed.

    It used to check "s1" itself, said in the S-1 stream. By 1 Nov 2026
    three of his titles named the S-1 and it was in more than 60 windows:
    a topic, not a rare word, so the df cap rightly drops it and search
    finds it by meaning. What has to hold is the class reaching the
    built index, not one member of it.

    "bucket" went the same way on 15 Nov (67 windows by 1 Nov). For
    "what did blurr say about bucket shops" the exact part is the guest,
    and a guest's name is kept from the titles however often it is said.
    """
    raw = json.loads(gzip.decompress(path_for("threadguy").read_bytes()))
    mixed = [t for t in raw["terms"] if re.fullmatch(r"(?=.*\d)(?=.*[a-z])[a-z0-9]{2}", t)]
    assert len(mixed) >= 5, mixed
    assert raw["title_terms"].get("blurr"), "Blurr's stream, for 'bucket shop'"


def _index(tmp_path, terms, title_terms=None, n=10, gz=True):
    body = {"ids": [f"id{i}" for i in range(n)], "terms": terms}
    if title_terms is not None:
        body["title_terms"] = title_terms
    path = tmp_path / ("t.json.gz" if gz else "t.json")
    data = json.dumps(body).encode()
    path.write_bytes(gzip.compress(data) if gz else data)
    return TermIndex(path)


def test_a_window_with_two_of_the_words_beats_one_with_either(tmp_path):
    terms = _index(tmp_path, {"blurr": [1, 2, 3], "bucket": [3, 7]})
    assert terms.lookup("blurr bucket", limit=1) == ["id3"]


def test_saying_the_word_beats_only_having_it_in_the_title(tmp_path):
    terms = _index(tmp_path, {"s1": [6]}, {"s1": [1, 2, 3, 6]})
    picked = terms.lookup("anthropic s1", limit=2)
    assert picked[0] == "id6", "said AND under the title comes first"
    assert picked[1] == "id1", "title-only windows follow, in storage order"


def test_saying_it_more_often_ranks_higher(tmp_path):
    terms = _index(tmp_path, {"s1": [2, 5, 5, 5, 8]})
    assert terms.lookup("s1", limit=1) == ["id5"]


def test_an_index_from_before_title_terms_still_works(tmp_path):
    terms = _index(tmp_path, {"andre": [4]}, gz=False)
    assert terms.lookup("what did andre say") == ["id4"]


def _hit(start, text, episode="e"):
    return PodcastHit(episode_id=episode, title="Anthropic S-1 is UHHH",
                      start_seconds=start, timestamp="0:00", deep_link="x",
                      text=text, score=0.0)


def test_passages_that_say_the_word_are_added_never_swapped_in(tmp_path):
    """The reranker scored 'Malcolm, you think I wasn't going to notice?'
    above the minute reading the leaked S-1 out, because both sit under
    the title 'Anthropic S-1 is UHHH'. The minute that says it is kept;
    nothing the reranker chose is removed or reordered."""
    index = PodcastIndex.__new__(PodcastIndex)
    index._terms = _index(tmp_path, {"s1": [0, 1, 2]})
    chosen = [_hit(10, "Malcolm, you think I wasn't going to notice?")]
    exact = [_hit(20, "S1 once"), _hit(30, "the S1 leaked, the S1 numbers, S1"),
             _hit(40, "nothing about it"), _hit(10, "already chosen S1")]
    added = index._said_it("what did he say about the anthropic s-1", exact, chosen)
    assert [h.start_seconds for h in added] == [30, 20], \
        "most mentions first, only ones that say it, never a repeat"
    assert len(added) <= PodcastIndex._SAID_IT_SLOTS


def test_nothing_is_added_when_the_question_has_no_rare_word(tmp_path):
    index = PodcastIndex.__new__(PodcastIndex)
    index._terms = _index(tmp_path, {"s1": [0]})
    assert index._said_it("what did he say", [_hit(20, "S1")], []) == []


# --- a name the captions broke in two ---------------------------------------
#
# Bunny said the AnsemHack judges would take longer, on MCG's 6 October
# stream, and the transcript has "Anthem Hack". The alias was added and the
# question still answered from August: "anthem" alone is in 65 windows, and
# the lookup took the first eight.

from app.terms import said_phrases  # noqa: E402


def broken_name_index(tmp_path) -> TermIndex:
    """Twelve windows say "anthem"; the last of them says "anthem hack"."""
    path = tmp_path / "terms.json"
    path.write_text(json.dumps({
        "ids": [f"w{n}" for n in range(12)],
        "terms": {"anthem": list(range(12)), "anthem hack": [11]},
        "title_terms": {},
    }))
    return TermIndex(path)


def test_the_window_that_says_the_whole_name_comes_first(tmp_path):
    terms = broken_name_index(tmp_path)
    found = terms.lookup("when will the anthem hack winner be announced")
    assert found[0] == "w11"
    assert len(found) == 8


def test_half_the_name_is_still_only_half(tmp_path):
    """Without the phrase the order is storage order, as it always was."""
    terms = broken_name_index(tmp_path)
    assert terms.lookup("the national anthem") == [f"w{n}" for n in range(8)]


def test_an_index_built_before_this_behaves_as_it_did(tmp_path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps({"ids": [f"w{n}" for n in range(12)],
                                "terms": {"anthem": list(range(12))}}))
    found = TermIndex(path).lookup("when will the anthem hack winner be announced")
    assert found == [f"w{n}" for n in range(8)]


def test_the_builder_and_the_query_read_a_broken_name_the_same_way():
    heard = words("Just keep posted to hear the results of Anthem Hack. I think")
    assert said_phrases(heard) == ["anthem hack"]
    assert said_phrases(words("you know, answer hack is over")) == ["answer hack"]
    # The words apart, or as part of something longer, are not the name.
    assert said_phrases(words("the national anthem, and then a hack")) == []
    assert said_phrases(words("the ansem hackathon is open")) == ["ansem hackathon"]


def test_a_mangling_whose_first_half_is_one_letter_is_not_a_phrase():
    """words() drops the lone "z" of "Z cash", so there is no phrase to
    write and none to look for; the two sides must agree on that."""
    assert said_phrases(words("he was buying z cash all week")) == []


# --- a rebuild survives one dropped read ------------------------------------

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from scripts import build_term_index  # noqa: E402


class DropsOnce:
    """An index whose first answer is cut off mid-body, as Pinecone's was."""

    def __init__(self, failures: int = 1) -> None:
        self.failures, self.calls = failures, 0

    def fetch(self, ids, namespace):
        self.calls += 1
        if self.calls <= self.failures:
            raise ConnectionError("peer closed connection without sending "
                                  "complete message body")
        return SimpleNamespace(vectors={i: "record" for i in ids})


def test_a_dropped_read_is_asked_for_again(monkeypatch):
    monkeypatch.setattr(build_term_index.time, "sleep", lambda s: None)
    index = DropsOnce()
    assert build_term_index._fetch(index, ["a", "b"], "mcg") == {"a": "record",
                                                                 "b": "record"}
    assert index.calls == 2


def test_an_index_that_never_answers_still_fails_loudly(monkeypatch):
    """Giving up has to stop the build: an index written from the batches
    that did arrive would be missing passages and look complete."""
    monkeypatch.setattr(build_term_index.time, "sleep", lambda s: None)
    with pytest.raises(ConnectionError):
        build_term_index._fetch(DropsOnce(failures=99), ["a"], "mcg")


# --- the loop variable that ate the function --------------------------------
#
# bec118d (19 Oct 2026) made vector_id a module function so the local cache
# and the index name a passage the same way, and used it in
# _add_exact_matches, whose two loops already had a variable of that name.
# Python made the name local to the whole method, so every question with a
# rare word, on every archive, was a 500 for forty minutes: 'str' object is
# not callable. The tests above passed empty hits, and the comprehension
# that calls it never ran.

class _Record:
    def __init__(self, md):
        self.metadata = md


class _Fetched:
    def __init__(self, vectors):
        self.vectors = vectors


class _FakeIndex:
    def __init__(self, records):
        self.records = records
        self.asked = []

    def fetch(self, ids, namespace):
        self.asked.append(list(ids))
        return _Fetched({i: self.records[i] for i in ids if i in self.records})


def test_a_rare_word_is_merged_when_there_are_already_hits(tmp_path):
    import asyncio

    index = PodcastIndex.__new__(PodcastIndex)
    index._terms = _index(tmp_path, {"s1": [0, 1]})
    index._namespace = "podcast"

    class S:
        pinecone_read_timeout_seconds = 5
    index._settings = S()
    index._index = _FakeIndex({
        "id0": _Record({"episode_id": "e", "title": "Anthropic S-1 is UHHH",
                        "start_seconds": 20.0, "platform": "youtube",
                        "url": "https://www.youtube.com/watch?v=e",
                        "text": "the S1 leaked"}),
        "id1": _Record({"episode_id": "e", "title": "Anthropic S-1 is UHHH",
                        "start_seconds": 30.0, "platform": "youtube",
                        "url": "https://www.youtube.com/watch?v=e",
                        "text": "S1 again"}),
    })
    chosen = [_hit(10, "Malcolm, you think I wasn't going to notice?")]
    merged = asyncio.run(index._add_exact_matches(
        "what did he say about the anthropic s-1", chosen))
    assert merged[0] is chosen[0], "the reranker's pick keeps the front"
    assert [h.start_seconds for h in merged[1:]] == [20.0, 30.0]
    assert index._index.asked == [["id0", "id1"]]


def test_only_market_bubble_gets_the_higher_title_limit():
    """Three titles is rare in 53 and common in 636: measured on 22 Oct
    2026, ThreadGuy at three would have named "acquisition" and "5x".
    Four since 5 Dec 2026, Mayne's fourth title; four added "mayne" and
    nothing else to Market Bubble's index."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_term_index as b
    assert b.NAME_TITLES == {"podcast": 4}
    assert "sec" in b.NOT_NAMES


# --- one recording cannot take every slot for a level ------------------------

def _level_index(tmp_path, episodes):
    """Ten windows. 0-4 are one stream that says "48k" over and over (twice
    in 0-2), 5 is another stream that says it once."""
    body = {"ids": [f"id{i}" for i in range(10)],
            "terms": {"48k": [0, 0, 1, 1, 2, 2, 3, 4, 5],
                      "blurr": [0, 0, 1, 1, 2, 2, 5]}}
    if episodes is not None:
        body["episodes"] = episodes
    path = tmp_path / "levels.json"
    path.write_text(json.dumps(body))
    return TermIndex(path)


def test_a_stream_that_says_the_level_six_times_leaves_room_for_the_others(tmp_path):
    """Zach's 3 Dec 2026 stream said 48k in six windows and took the
    slots ahead of 17 Nov, where he made the call."""
    terms = _level_index(tmp_path, ["a"] * 5 + ["b"] * 5)
    assert terms.lookup("what did i say about 48k", limit=3) == ["id0", "id1", "id5"]
    # The rest still come, after.
    assert terms.lookup("what did i say about 48k") == [f"id{i}" for i in (0, 1, 5, 2, 3, 4)]


def test_an_index_without_recordings_ranks_a_level_as_before(tmp_path):
    for episodes in (None, ["a", "b"]):    # absent, or not one per window
        terms = _level_index(tmp_path, episodes)
        assert terms.lookup("what did i say about 48k", limit=3) == ["id0", "id1", "id2"]


def test_a_question_with_no_level_is_not_spread(tmp_path):
    terms = _level_index(tmp_path, ["a"] * 5 + ["b"] * 5)
    assert terms.lookup("what did blurr say", limit=3) == ["id0", "id1", "id2"]
