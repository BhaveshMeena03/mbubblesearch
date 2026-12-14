"""A subject talked about since is in the answer, and "most recent" is not.

"nvidia closed 128. what did ansem say about NVIDIA on the show?" was
answered on 14 December 2026 with "On the most recent one (Oct 28, 2026)...
they haven't topped yet". He had said on 5 November that it was negative on
the year, and named it again on 10 December. The search returned what was
nearest in meaning, and the model took the newest of that for the newest
there is.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import podcast, recency  # noqa: E402
from app.config import Settings  # noqa: E402
from app.podcast import PodcastIndex, _dates_note  # noqa: E402
from app.terms import TermIndex  # noqa: E402
from app.x_bot import reply_style  # noqa: E402
from tests.test_recency import holds  # noqa: E402

QUESTION = "what did ansem say about NVIDIA on the show?"
PEOPLE = ("Jerome Powell", "Jamie Dimon")


# --- which questions a newer recording could change -------------------------

@pytest.mark.parametrize("question", [
    QUESTION,
    "what does ansem think about hyperliquid",
    "what did threadguy say about palantir",
    "what did they say about robinhood",
    "ansem on near",
    "what did jamie dimon say about bitcoin",
    "what did powell say about inflation",
])
def test_a_question_about_a_subject_is_asked_of_newer_recordings(question):
    assert recency.wants_newer(question, PEOPLE)


@pytest.mark.parametrize("question", [
    "when did ansem first mention hyperliquid",      # asks for the first
    "what did ansem say about zcash in july",        # names its month
    "what did ansem say about zcash in May",
    "what did banks say on episode 4",
    "what did they say about tesla in market bubble #4",
    "what did ansem say about solana last cycle",
    "what did ansem say about eth in 2024",
    "what is ansem bullish on right now",            # searched there already
    "what did tjr say about attention",              # only his own show has it
    "what did ansem say",                            # about nothing
    "",
])
def test_a_question_with_its_own_time_or_a_guest_is_left_alone(question):
    assert not recency.wants_newer(question, PEOPLE)


def test_what_a_question_is_about():
    assert recency.subject_of(QUESTION) == ["nvidia"]
    assert recency.subject_of("what did jamie dimon say about bitcoin", PEOPLE) == ["bitcoin"]
    assert recency.subject_of("what did threadguy say about the anthropic s-1") == ["anthropic", "s1"]
    assert recency.subject_of("what did ansem say on the show") == []


def test_a_passage_says_it_only_when_it_says_all_of_it():
    assert recency.says("Nvidia's down again", ["nvidia"])
    assert recency.says("they like perps on robinhood", ["perp", "robinhood"])
    assert not recency.says("they like perps", ["perp", "robinhood"])
    assert not recency.says("anything", [])


def test_the_lines_around_the_word_are_read_on_their_own():
    text = "\n".join(["one", "two", "three", "Nvidia is negative", "five", "six", "seven"])
    assert recency.around(text, ["nvidia"], 1) == "three\nNvidia is negative\nfive"
    assert recency.around(text, ["zcash"]) == ""


# --- which of them are added ------------------------------------------------

def test_the_newest_recordings_come_first_one_passage_from_each():
    found = [("dec", "2026-12-10", True, 0.73), ("dec", "2026-12-10", True, 0.81),
             ("nov", "2026-11-05", True, 0.88), ("oct", "2026-10-30", True, 0.95)]
    assert recency.newer_word(found) == [1, 2]


def test_one_that_only_has_the_word_in_it_is_not_added():
    """Banks's newer passages with Solana in them, none of them about it."""
    assert recency.newer_word([("a", "2026-10-22", True, 0.61),
                               ("b", "2026-09-10", True, 0.57)]) == []


def test_one_that_never_says_it_has_to_be_as_near_as_the_best():
    """He said "Pump", and the question was about pump.fun."""
    assert recency.newer_word([("a", "2026-12-03", False, 0.89)]) == [0]
    assert recency.newer_word([("a", "2026-12-03", False, 0.84)]) == []


# --- the search itself --------------------------------------------------------

NOV = "\n".join(["They've broken down from their trends, too.",
                 "Nvidia is actually negative on the year now, which is pretty crazy.",
                 "There's just a lot of profit taking."])
DAYS = {"may": "2026-05-22", "oct": "2026-10-28", "nov": "2026-11-05", "dec": "2026-12-10"}
SAID = {
    "may": "Nvidia's at all-time highs",
    "oct": "NVIDIA is up 500% from its high in 2021. They haven't topped yet.",
    "nov": NOV,
    "dec": "that NVIDIA thing, Jensen getting added back",
}
SHELF = [{"episode_id": k, "published_at": v, "title": f"show {k}"} for k, v in DAYS.items()]


class Database:
    """The whole archive finds May and October; the newer shows are only
    found when they are asked."""

    def __init__(self, broken=False):
        self.filters = []
        self.broken = broken

    def query(self, **kwargs):
        flt = kwargs.get("filter")
        self.filters.append(flt)
        narrowed = "episode_id" in str(flt)
        if narrowed and self.broken:
            raise TimeoutError("hung")
        found = []
        for at, (ident, text) in enumerate(SAID.items()):
            if not narrowed and ident in ("nov", "dec"):
                continue
            md = {"episode_id": ident, "title": f"show {ident}", "text": text,
                  "text_ts": "\n".join(f"[{at + 1}:0{n}] Ansem: {line}"
                                       for n, line in enumerate(text.split("\n"))),
                  "start_seconds": 60.0, "url": f"https://youtu.be/{ident}",
                  "platform": "youtube", "speakers": ["Ansem"],
                  "published_at": DAYS[ident]}
            if holds(flt, md):
                found.append(SimpleNamespace(score=0.5, metadata=md))
        return SimpleNamespace(matches=found)


def index_over(monkeypatch, *, scores=None, broken=False, shelf=SHELF):
    index = PodcastIndex.__new__(PodcastIndex)
    index._settings = Settings(anthropic_api_key="k", voyage_api_key="k",
                               pinecone_api_key="k", rerank_model="reads")
    index._namespace = "podcast"
    index._voyage = None
    index._index = Database(broken)
    index._terms = TermIndex(Path("/nonexistent/terms.json"))
    index._shelf = None

    async def rows():
        return shelf
    index.follow(rows)

    async def embedded(*args, **kwargs):
        return [0.0]

    async def order(*args, **kwargs):
        return None

    async def read(client, query, documents, *, model):
        if scores is None:
            return [0.46 if "profit taking" in d and d.startswith("show") else 0.75
                    for d in documents]
        return [scores] * len(documents)
    monkeypatch.setattr(podcast, "embed_query", embedded)
    monkeypatch.setattr(podcast, "rerank_order", order)
    monkeypatch.setattr(podcast, "rerank_scores", read)
    return index


@pytest.mark.anyio
async def test_the_reply_of_14_december(monkeypatch):
    """Both later shows are in front of the model, and it is told which
    line of each says it."""
    index = index_over(monkeypatch)
    hits = await index.retrieve(QUESTION, 6)
    assert {h.episode_id for h in hits} == {"may", "oct", "nov", "dec"}
    note = _dates_note(hits)
    assert "at 3:01 in the excerpt aired 2026-11-05" in note
    assert "at 4:00 in the excerpt aired 2026-12-10" in note
    assert "most recent" in note                       # told not to write it


@pytest.mark.anyio
async def test_the_newer_shows_are_asked_in_his_voice(monkeypatch):
    index = index_over(monkeypatch)
    await index.retrieve(QUESTION, 6)
    asked = index._index.filters[-1]
    assert "Ansem" in str(asked) and "nov" in str(asked) and "oct" not in str(asked)


@pytest.mark.anyio
async def test_what_was_said_never_gets_into_the_instruction(monkeypatch):
    """The note is read as an instruction. A transcript is not one."""
    index = index_over(monkeypatch)
    hits = await index.retrieve(QUESTION, 6)
    assert "negative on the year" not in _dates_note(hits)


@pytest.mark.anyio
async def test_a_subject_nobody_covered_gains_nothing(monkeypatch):
    """Asked about olive oil, the best passage is not about olive oil. A
    newer one just as far off would only tempt an answer out of it."""
    index = index_over(monkeypatch, scores=0.43)
    hits = await index.retrieve(QUESTION, 6)
    assert {h.episode_id for h in hits} == {"may", "oct"}
    assert _dates_note(hits) == recency.NOT_BY_DATE


@pytest.mark.anyio
async def test_a_search_that_hangs_costs_the_newer_word_and_not_the_answer(monkeypatch):
    index = index_over(monkeypatch, broken=True)
    hits = await index.retrieve(QUESTION, 6)
    assert {h.episode_id for h in hits} == {"may", "oct"}


@pytest.mark.anyio
async def test_one_episode_is_not_told_about_others(monkeypatch):
    index = index_over(monkeypatch)
    hits = await index.retrieve(QUESTION, 6, episode_id="oct")
    assert {h.episode_id for h in hits} == {"oct"}
    assert _dates_note(hits) is None


@pytest.mark.anyio
async def test_the_front_door_asks_only_the_archive_that_won(monkeypatch):
    """It searches six archives to find one. The second look is for that
    one, and it is the step that reads the most."""
    index = index_over(monkeypatch)
    hits = await index.retrieve(QUESTION, 6, newer=False)
    assert {h.episode_id for h in hits} == {"may", "oct"}
    assert not any("episode_id" in str(f) for f in index._index.filters)
    hits = await index.with_newer(QUESTION, hits)
    assert {h.episode_id for h in hits} == {"may", "oct", "nov", "dec"}
    assert "2026-11-05" in _dates_note(hits)


@pytest.mark.anyio
async def test_what_an_archives_own_task_found_reaches_the_answer(monkeypatch):
    """Each archive is searched in a task of its own, whose context goes
    with it. "What did he say on the latest episode" lost its note there."""
    index = index_over(monkeypatch)

    async def probe():
        hits = await index.retrieve("what did ansem say about nvidia on the latest episode",
                                    6, newer=False)
        return hits, podcast.when_found()
    podcast.recall(None)
    (hits, found), = await asyncio.gather(probe())
    assert {h.episode_id for h in hits} == {"dec"}
    assert podcast.when_found() is None
    podcast.recall(found)
    assert "only from the newest recordings" in _dates_note(hits)


@pytest.mark.anyio
async def test_the_next_question_does_not_inherit_the_newer_lines(monkeypatch):
    index = index_over(monkeypatch)
    await index.retrieve(QUESTION, 6)
    hits = await index.retrieve("what did ansem say about nvidia in may", 6)
    assert _dates_note(hits) == recency.NOT_BY_DATE


def test_a_date_does_not_stand_in_for_the_timestamp():
    """Told to write "on 5 Nov", it wrote that and left 3:08 out: eight of
    174 answers, against none of 130 before the note. The bot will not post
    an answer nobody can check, so each of those went out as a miss."""
    for note in (recency.NOT_BY_DATE, recency.since_note([("2026-11-05", "3:08")])):
        assert "never in place of it" in note
        assert "on 5 Nov, around 16:16" in note


# --- the finished answer ------------------------------------------------------

@pytest.mark.parametrize("wrote,reads", [
    # All of these were written by the model on 14 December 2026.
    ("On the most recent one (Oct 28, 2026), Ansem points to NVIDIA",
     "On Oct 28, 2026, Ansem points to NVIDIA"),
    ("On the most recent episode (Oct 28, 2026), Ansem called NVIDIA",
     "On the Oct 28, 2026 episode, Ansem called NVIDIA"),
    ("He said so in July.\n\nMost recently, on Dec 10 he said Q1 won't be great",
     "He said so in July.\n\nOn Dec 10 he said Q1 won't be great"),
    ("Most recently (Dec 10) Ansem said", "On Dec 10 Ansem said"),
    ("Ansem's most recent take (Dec 10): the Fed", "Ansem's Dec 10 take: the Fed"),
    ("In his most recent take (10 Dec 2026), Ansem blamed",
     "In his 10 Dec 2026 take, Ansem blamed"),
    ("His most recent word: on 29 Oct 2026 he said he's long",
     "On 29 Oct 2026 he said he's long"),
    ("His most recent mention, Dec 3: NEAR up 3%", "His Dec 3 mention: NEAR up 3%"),
    ("and most recently, on 5 Nov, he said", "and on 5 Nov, he said"),
])
def test_the_date_takes_the_place_of_most_recent(wrote, reads):
    fixed, changed = recency.plain_dates(wrote)
    assert fixed == reads
    assert len(changed) == 1


@pytest.mark.parametrize("answer", [
    "revenue had slowed in the most recent quarter",
    "He attributed the latest leg to the conflict (around 2:27)",
    "the newest phones, December was slow",
    "I couldn't find that in the archive.",
    "",
])
def test_what_they_were_talking_about_is_left_alone(answer):
    assert recency.plain_dates(answer) == (answer, [])


def answering(index, monkeypatch, text):
    async def create(**request):
        return SimpleNamespace(stop_reason="end_turn", model="m", usage=None,
                               content=[SimpleNamespace(type="text", text=text)])
    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    client.with_options = lambda **kwargs: client
    monkeypatch.setattr(index, "_llm", lambda: (client, "proxy", False), raising=False)
    monkeypatch.setattr(index, "_record", lambda *a: None, raising=False)
    index._system_prompt = "s"
    return index


@pytest.mark.anyio
async def test_a_finished_answer_does_not_claim_the_newest(monkeypatch):
    index = answering(index_over(monkeypatch), monkeypatch,
                      "On the most recent one (Oct 28, 2026), Ansem says 26:14")
    found = await index.search(QUESTION)
    assert found.answer.startswith("On Oct 28, 2026, Ansem")


@pytest.mark.anyio
async def test_an_answer_about_the_latest_show_may_say_so(monkeypatch):
    """There the search was run for it, and it is true."""
    said = "On the latest episode (Dec 10), around 4:00, Jensen"
    index = answering(index_over(monkeypatch), monkeypatch, said)
    found = await index.search("what did ansem say about nvidia on the latest episode")
    assert found.answer == said


def test_the_bot_does_not_sum_up_where_somebody_stands():
    """"The through-line: he stays bullish on crypto", under a video in
    which he said "currently I flip bearish"."""
    assert "No closing line that sums up" in reply_style(1500)
    assert "No closing line that sums up" in reply_style(280)
