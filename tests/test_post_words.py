"""First, last, how many, and when: read off the list, never off ten matches.

Every question here was asked of the bot on 30 December 2026, the day his
posts went from one month to twenty, and most of them were answered wrong
before the list existed.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import post_words, posts  # noqa: E402
from app.config import Settings  # noqa: E402
from app.post_words import PostWords  # noqa: E402
from app.posts import PostsIndex  # noqa: E402
from app.schemas import PodcastHit, PodcastSearchResponse  # noqa: E402
from app.terms import TermIndex  # noqa: E402

SUBJECTS = json.loads((ROOT / "data" / "first_subjects.json").read_text())
FIRST, LAST = "2025-05-01", "2026-12-29"


def number(day: str, n: int = 0) -> str:
    """A post number that X would have given out at noon that day."""
    at = datetime.fromisoformat(f"{day}T12:00:00").replace(tzinfo=UTC)
    return str(((int(at.timestamp() * 1000) - post_words._EPOCH) << 22) + n)


WRITTEN = [
    ("2025-05-01", "saying housecoin is like fartcoin is like saying fanduel's revenue is sephora's"),
    ("2025-05-07", "trump tariffs were applied apr 2, shock of how high they were impacted markets"),
    ("2025-05-24", "@_tm3k zcash season"),
    ("2025-06-05", "@elonmusk @realDonaldTrump tesla shareholders watching elon tweet today"),
    ("2025-09-30", "theyre pumping Zcash l m a o https://t.co/TQZzPuooue"),
    ("2025-10-08", "buying zcash at $140 is like buying bitcoin at $140"),
    ("2025-10-10", "thats probably largest notional liquidation ever? more than may 2021?"),
    ("2026-05-05", "dude has been nonstop shilling zcash for a decade now"),
    ("2026-07-16", "$ANSEM holders roll call"),
    ("2026-08-10", "trump did 80b and tweeted twice, we're going to be the most viral community"),
    ("2026-12-14", "damn they are killing zcash"),
    ("2026-12-28", "@insomniacxbt why lighter more than hype?"),
    ("2026-12-29", "its pretty sick what they did there"),
]
POSTS = [{"id": number(day), "created_at": f"{day}T12:00:00.000Z", "text": text}
         for day, text in WRITTEN]
IDS = {day: f"ansem-{number(day)}" for day, _ in WRITTEN}


@pytest.fixture
def listed(tmp_path):
    path = tmp_path / "terms.json.gz"
    path.write_bytes(gzip.compress(json.dumps(
        post_words.build(POSTS, SUBJECTS, max_df=3)).encode()))
    return path


# --- which posts name what ----------------------------------------------------

def test_a_posts_number_is_the_day_it_was_written():
    assert post_words.day_of("1973084557789307203") == "2025-09-30"
    assert post_words.day_of("ansem-2138010334602362903") == "2026-12-29"


@pytest.mark.parametrize("slug,text,named", [
    ("zcash", "check zec/btc ath haha", True),
    ("zcash", "$ZEC has been a major outperformer", True),
    ("hyperliquid", "btc & hype outperforming everything", True),
    ("trump-coin", "trump folds fed cuts", False),             # the man
    ("trump-coin", "stuff like $TRUMP & other moves by the admin", True),
    ("pump-fun", "they pump it and then they dump it", False),  # the verb
    ("pump-fun", "$PUMP $4B mcap", True),
    ("ansem-coin", "who is Ansem on crypto twitter", False),
    ("ansem-coin", "$ANSEM holders roll call", True),
    ("chainlink", "give me the link", False),
    ("bullpen", "jewish ppl got smoked by white ppl", False),   # an empty pattern matched all
    ("spx6900", "spx broke down today", False),                 # the index
])
def test_a_post_names_a_subject_the_way_he_types_it(slug, text, named):
    subject = next(s for s in SUBJECTS if s["slug"] == slug)
    assert bool(post_words.in_a_post(subject).search(text)) is named


@pytest.mark.parametrize("text,little", [
    ("good morning bulls $ANSEM 🐂 https://t.co/anrsYDimqd", True),
    ("@phantom $ANSEM https://t.co/UeAhdmMIm6", True),
    ("hyperliquid https://t.co/HyFfK9o3BW", True),
    ("theyre pumping Zcash l m a o https://t.co/TQZzPuooue", False),
    ("zcash +45% daily wow", False),
    ("just add $ANSEM as like 2% of your portfolio", False),
])
def test_a_post_that_only_waves_at_a_coin_is_told_from_one_about_it(text, little):
    from scripts.index_posts import says_little
    assert says_little({"text": text}) is little


def test_no_subject_matches_a_post_about_nothing():
    for subject in SUBJECTS:
        assert not post_words.in_a_post(subject).search("good morning everybody"), subject["slug"]


def test_the_file_holds_numbers_and_words_and_no_post(listed):
    raw = json.loads(gzip.decompress(listed.read_bytes()))
    assert set(raw) == {"ids", "terms", "ends", "subjects"}
    assert all(re.fullmatch(r"ansem-\d+", i) for i in raw["ids"])
    assert all(" " not in word for word in [*raw["terms"], *raw["ends"]])


def test_the_shipped_file_is_the_index_the_page_describes():
    raw = json.loads(gzip.decompress(posts.WORDS.read_bytes()))
    covers = posts.coverage()
    assert len(raw["ids"]) == covers["count"]
    assert post_words.day_of(raw["ids"][0]) == covers["first"]
    assert post_words.day_of(raw["ids"][-1]) == covers["last"]
    assert raw["ids"] == sorted(raw["ids"], key=lambda i: int(i.split("-")[1]))
    assert "COPY data/terms_ansem_posts.json.gz" in (ROOT / "Dockerfile").read_text()


# --- which end of them a question wants -----------------------------------------

@pytest.mark.parametrize("question,wants,oldest,total", [
    ("what did ansem first tweet about zcash?", "first", "2025-05-24", 5),
    ("when did ansem start tweeting about zcash", "first", "2025-05-24", 5),
    ("did ansem tweet about zcash before it pumped?", "first", "2025-05-24", 5),
    ("how many times has ansem tweeted about zcash?", "count", "2025-05-24", 5),
    ("ansem's latest tweet about zcash", "last", "2025-05-24", 5),
    ("last time ansem tweeted about $HYPE", "last", "2026-12-28", 1),
    ("what did ansem tweet about trump first?", "first", "2025-05-07", 2),
    ("first tweet about housecoin", "first", "2025-05-01", 1),
    ("what was ansem's last tweet?", "last", "2025-05-01", 13),
])
def test_an_end_of_the_timeline_is_read_off_the_list(listed, question, wants, oldest, total):
    asked = PostWords(listed).asked(question)
    assert (asked.wants, asked.first, asked.total) == (wants, oldest, total)


@pytest.mark.parametrize("question", [
    "what did ansem tweet about zcash?",
    "what did ansem tweet last week about zcash",               # a window, not the last one
    "when did ansem first tweet that zcash would hit 1000",     # not his first on zcash
    "what does ansem think of the first solana etf",
    "how many times has ansem tweeted",
    "zcash or bitcoin, which did ansem tweet about first",
])
def test_anything_narrower_is_searched_like_any_question(listed, question):
    assert PostWords(listed).asked(question) is None


def test_without_the_file_nothing_is_claimed():
    assert PostWords(Path("/nonexistent/terms.json.gz")).asked("ansem's first tweet on zcash") is None


# --- days ---------------------------------------------------------------------------

@pytest.mark.parametrize("question,days", [
    ("what did ansem post on 10 october 2025?", ("2025-10-10", "2025-10-10")),
    ("what did ansem tweet on october 10", ("2026-10-10", "2026-10-10")),
    ("what did ansem tweet on 10/10", ("2025-10-10", "2025-10-10")),
    ("ansem tweets in may 2025", ("2025-05-01", "2025-05-31")),
    ("what did he tweet about hype since march", ("2026-03-01", LAST)),
    ("what did he tweet before october 2025", (FIRST, "2025-09-30")),
    ("what did ansem tweet from may 2025 to july 2025", ("2025-05-01", "2025-07-31")),
    ("what did ansem tweet about eth last year", (FIRST, "2025-12-31")),
    ("ansem tweets in 2021", ("2021-01-01", "2021-12-31")),
    ("what does ansem say about the october 10 crash", None),   # a subject
    ("will zcash hit 1000 in 2026 according to ansem's tweets", None),
    ("what did ansem may have tweeted", None),
    ("what did ansem tweet about zcash", None),
])
def test_the_days_a_question_asks_about(question, days):
    assert post_words.span(question, FIRST, LAST) == days


def test_yesterday_is_a_day_like_any_other():
    # "His posts do not cover yesterday", on the day after the newest one.
    asked = "what did ansem tweet about hype yesterday?"
    assert post_words.span(asked, FIRST, "2026-12-29", date(2026, 12, 30)) == (
        "2026-12-29", "2026-12-29")
    assert post_words.topic(asked, ("2026-12-29", "2026-12-29")) == "hype"


def test_a_link_is_not_what_was_asked():
    asked = "what did ansem tweet about eth? https://t.co/HyFfK9o3BW"
    assert post_words.topic(asked) == "eth?"


@pytest.mark.parametrize("question,about", [
    ("what did ansem write about elon on his timeline?", "elon"),
    ("what does ansem think about $ansem", "$ansem"),
    ("is ansem bullish on SOL?", "bullish SOL?"),
    ("what did he write about ansem coin", "$ANSEM"),
    ("what has ansem posted about his own token", "$ANSEM"),
    ("what did ansem post", "what did ansem post"),
])
def test_a_question_is_searched_by_what_it_is_about(question, about):
    assert post_words.topic(question) == about


# --- the search ---------------------------------------------------------------------

class Index:
    def __init__(self, broken=False):
        self.broken, self.filters, self.searched = broken, [], []
        self.rows = {f"ansem-{p['id']}": SimpleNamespace(score=0.6, metadata={
            "post_id": p["id"], "text": p["text"], "kind": "post",
            "created_at": p["created_at"], "day": posts.day_number(p["created_at"])}) for p in POSTS}

    def query(self, **kwargs):
        self.filters.append(kwargs["filter"])
        day = kwargs["filter"].get("day", {})
        # The best matches, and "zcash season" is never one of them.
        return SimpleNamespace(matches=[
            r for r in self.rows.values()
            if day.get("$gte", 0) <= r.metadata["day"] <= day.get("$lte", 99999999)
            and "season" not in r.metadata["text"]][:6])

    def fetch(self, ids, namespace):
        if self.broken:
            raise ConnectionError("peer closed")
        return SimpleNamespace(vectors={i: self.rows[i] for i in ids if i in self.rows})


@pytest.fixture
def index(listed, monkeypatch):
    made = PostsIndex.__new__(PostsIndex)
    made._settings = Settings(anthropic_api_key="k", voyage_api_key="k",
                              pinecone_api_key="k", rerank_model=None)
    made._namespace, made._voyage, made._shelf = posts.NAMESPACE, None, None
    made._system_prompt, made._index = posts.POSTS_SYSTEM_PROMPT, Index()
    made._terms, made._words = TermIndex(listed), PostWords(listed)

    async def embedded(_client, text, **_kw):
        made._index.searched.append(text)
        return [0.0]
    monkeypatch.setattr(posts, "embed_query", embedded)
    monkeypatch.setattr(posts, "coverage", lambda who=None: {"count": 13, "first": FIRST, "last": LAST})
    return made


def told(index, question):
    """(the posts, what the model was told beside them, the check's memory)"""
    async def run():
        hits = await index.retrieve(question)
        request = index._build_request(question, hits)
        note = request["messages"][0]["content"][-1]["text"]
        return hits, note, posts.cited_post
    return asyncio.run(run())


def checked(index, question, answer):
    async def run():
        return posts.cited_post(answer, await index.retrieve(question), question)
    return asyncio.run(run())


def test_the_first_is_the_first_and_the_model_is_told_which(index):
    hits, note, _ = told(index, "what did ansem first tweet about zcash?")
    assert hits[0].text == "@_tm3k zcash season" and hits[0].published_at == "2025-05-24"
    assert "from 24 May 2025" in note and "not the first he ever wrote" in note
    assert index._index.searched == []          # nothing to embed, nothing to rank


def test_an_answer_that_misses_the_first_is_not_posted(index):
    question = "what did ansem first tweet about zcash?"
    assert not checked(index, question,
                       'His earliest is from 30 September 2025: "theyre pumping Zcash l m a o".')
    assert checked(index, question, 'The earliest I can search is 24 May 2025: "zcash season".'
                   ).published_at == "2025-05-24"


def test_the_link_goes_to_the_one_asked_for_however_short_it_is(index):
    # "hyperliquid", one word, was his first, and the link went to the next.
    answer = ('The earliest I can search is 24 May 2025, "zcash season". On 30 September 2025 '
              'he wrote "theyre pumping Zcash l m a o".')
    assert checked(index, "what did ansem first tweet about zcash?", answer).published_at == "2025-05-24"


def test_the_latest_comes_newest_first(index):
    hits, note, _ = told(index, "ansem's latest tweet about zcash")
    assert hits[0].published_at == "2026-12-14" and "from 14 December 2026" in note
    assert not checked(index, "ansem's latest tweet about zcash",
                       'On 5 May 2026 he wrote "nonstop shilling zcash for a decade now".')


def test_how_many_has_to_be_the_number(index):
    question = "how many times has ansem tweeted about zcash?"
    hits, note, _ = told(index, question)
    assert "5 posts of his in this index mention Zcash" in note
    assert checked(index, question, '5 of them, from 24 May 2025: "zcash season".')
    assert not checked(index, question, 'Dozens, from 24 May 2025: "zcash season".')
    assert not checked(index, question, '15 of them, from 24 May 2025: "zcash season".')


def test_days_are_looked_in_and_said(index):
    hits, note, _ = told(index, "what did ansem post on 10 october 2025?")
    assert [h.published_at for h in hits] == ["2025-10-10"]
    assert index._index.filters == [{"bare": {"$ne": True},
                                     "day": {"$gte": 20251010, "$lte": 20251010}}]
    assert "every one of them on 10 October 2025" in note
    assert told(index, "ansem tweets in 2021")[0] == []


def test_ten_matches_are_never_called_his_first(index):
    _, note, _ = told(index, "when did ansem first tweet that zcash would hit 1000")
    assert "none of them can be called his first" in note


def test_a_rare_word_brings_its_post_with_it(index):
    hits, *_ = told(index, "what did ansem tweet about a season for zcash")
    assert "@_tm3k zcash season" in [h.text for h in hits]


def test_a_failed_read_goes_on_without_it(index):
    index._index = Index(broken=True)
    hits, note, _ = told(index, "what did ansem first tweet about zcash?")
    assert hits and "none of them can be called his first" in note


def test_a_note_is_never_said_of_other_posts(index):
    async def run():
        await index.retrieve("what did ansem first tweet about zcash?")
        other = [posts.to_hit(index._index.rows[IDS["2026-08-10"]])]
        return index._build_request("q", other)["messages"][0]["content"]
    assert not any("asks for the first" in block["text"] for block in asyncio.run(run()))


def test_what_was_escaped_for_the_model_is_not_escaped_for_a_reader(index, monkeypatch):
    async def answered(self, *_a, **_kw):
        return PodcastSearchResponse(answer='He listed "$ANT &amp; $SPCX", under "&lt; 2.8x p/e".',
                                     hits=[], model="m")
    monkeypatch.setattr(posts.PodcastIndex, "search", answered)
    assert asyncio.run(index.search("q")).answer == 'He listed "$ANT & $SPCX", under "< 2.8x p/e".'


# --- the check, for the page and the bot alike ----------------------------------------

def shows(index, monkeypatch, *answers, question="when did he first post about zcash"):
    """What the page is given when the model writes each of `answers` in turn."""
    asked, left = [], list(answers)

    async def answered(self, query, top_k=None, instruction=None, model=None):
        asked.append(instruction)
        hits = await self.retrieve(query)
        return PodcastSearchResponse(answer=left.pop(0) if len(left) > 1 else left[0],
                                     hits=hits, model="m")
    monkeypatch.setattr(posts.PodcastIndex, "search", answered)
    return asyncio.run(posts.for_the_page(index, question, None)), asked


RIGHT = 'On 24 May 2025 he wrote "@_tm3k zcash season" in a reply.'


def test_the_page_never_shows_a_date_that_is_not_the_posts(index, monkeypatch):
    # The live page did, on 30 December 2026, right above the post itself.
    result, asked = shows(index, monkeypatch, RIGHT.replace("24 May", "25 May"), RIGHT)
    assert result.answer == RIGHT and len(asked) == 2
    assert asked[0] is None and "none of the posts is from 25 May 2025" in asked[1]


def test_the_page_quotes_the_post_itself_when_the_model_cannot(index, monkeypatch):
    result, _ = shows(index, monkeypatch, RIGHT.replace("24 May", "25 May"))
    assert result.answer == '24 May 2025: "zcash season"' and result.hits


def test_a_quotation_he_never_wrote_is_a_miss_on_the_page(index, monkeypatch):
    result, _ = shows(index, monkeypatch, 'On 24 May 2025 he wrote "sell all of your zcash now".')
    assert result.answer == posts.NOT_FOUND and result.hits == []


def test_the_page_still_gives_an_answer_that_only_leaves_the_dates_out(index, monkeypatch):
    result, _ = shows(index, monkeypatch, "He has been for it and against it.",
                      question="what does he think of zcash")
    assert result.answer == "He has been for it and against it." and result.hits


@pytest.mark.parametrize("claim", [
    "That was his only May 2025 post about zcash.", "It is the only time he mentioned it.",
    "He wrote nothing else about it.", "There is no other post on it.", "He never posted about it again."])
def test_a_post_is_never_called_his_only_one(index, monkeypatch, claim):
    # The bot did on 30 December 2026: "his only December 2026 post about
    # eth", with six more from that month.
    result, asked = shows(index, monkeypatch, f"{RIGHT} {claim}", RIGHT)
    assert result.answer == RIGHT and "his only one" in asked[1]


def test_posts_are_asked_for_again_when_the_first_read_fails(index, monkeypatch):
    # 30 December 2026: one timeout, and "his last tweet about solana" was
    # one from September.
    read, tries = index._fetch, []

    async def flaky(ids):
        tries.append(ids)
        if len(tries) == 1:
            raise TimeoutError
        return await read(ids)
    monkeypatch.setattr(index, "_fetch", flaky)
    result, _ = shows(index, monkeypatch, RIGHT)
    assert len(tries) == 2 and result.hits[0].published_at == "2025-05-24"


def test_a_post_is_not_called_his_newest_when_nobody_asked_for_it():
    # "The newest is from 29 August 2026", with one from 3 September left out.
    hit = PodcastHit(episode_id="1926361508474220888", title="post", start_seconds=0.0,
                     timestamp="", deep_link="", published_at="2025-05-24", score=1.0,
                     text="@_tm3k zcash season")
    posts._TOLD.set(None)
    asked = "what did he write about zcash"
    said = '{} is from 24 May 2025: "zcash season".'
    assert "his newest or his oldest" in posts.check(said.format("The newest"), [hit], asked)[1]
    assert "his newest or his oldest" in posts.check(said.format("His earliest"), [hit], asked)[1]
    assert posts.check(said.format("The latest one I found"), [hit], asked)[1] == ""


def test_the_order_the_search_worked_out_may_be_given(index, monkeypatch):
    said = 'The earliest is from 24 May 2025, "@_tm3k zcash season".'
    result, asked = shows(index, monkeypatch, said)
    assert result.answer == said and len(asked) == 1


def test_his_own_only_in_a_quotation_is_left_alone():
    hit = PodcastHit(episode_id="1926361508474220888", title="post", start_seconds=0.0,
                     timestamp="", deep_link="", published_at="2025-05-24", score=1.0,
                     text="the only post that matters is zcash season")
    said = 'On 24 May 2025 he wrote "the only post that matters is zcash season".'
    assert posts.check(said, [hit], "what did he write about zcash")[1] == ""


def test_the_model_is_told_the_count_is_right():
    assert "never answer with a count of the posts you were shown" in posts.POSTS_SYSTEM_PROMPT
