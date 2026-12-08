"""The bot answers a streamer from his own archive (STREAMERS in app/main.py).

9 Dec 2026: Lex told CryptoZachLA in Discord to tag the account and ask
"what did i say about bitcoin 48k level?". Before this the question went to
Market Bubble, where "i" is nobody and 48k is Ansem's. Tested on which
index the bot actually searches, the way rasmr's routing is.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import main as live  # noqa: E402
from app.mcg_on_x import on_x  # noqa: E402
from app.terms import TermIndex, level_forms, path_for  # noqa: E402
from app.x_api import Mention  # noqa: E402
from app.x_bot import MentionBot, streamer_for  # noqa: E402
from tests.test_bot_rasmr import MISS, Client, Recorder  # noqa: E402

ZACH = live.STREAMERS["zach"]
ZACH_ID = ZACH["x_id"]
LEX = "1990000000000000000"


def mention(text, author=LEX, n="1"):
    return Mention(id=n, text=text, author_id=author, conversation_id=n,
                   author_verified=True, author_verified_type="blue")


def build(tmp_path, show, zach, **kw):
    streamers = {"zach": {**ZACH, "index": zach}}
    return MentionBot(Client(), show, streamers=streamers, post_limit=1500,
                      state_path=tmp_path / "state.json", **kw)


def route(text, author=LEX):
    return streamer_for(text, text, author, {"zach": ZACH})


# --- which archive -----------------------------------------------------------

@pytest.mark.parametrize("text", [
    "@mbubbleSearch what did i say about bitcoin 48k level?",
    "what did i say about ansem",                  # about himself, whatever it names
    "when did i call the golden pocket",
    "what was my call on solana",
    "@mbubbleSearch when was bitcoin at 48k on stream",   # he asks, names nothing else
])
def test_he_asks_and_his_archive_answers(text):
    assert route(text, ZACH_ID) == ("zach", True)


@pytest.mark.parametrize("text", [
    "what did zach say about 48k",
    "what did @CryptoZachLA say about the golden pocket",
    "what did cryptozachla say about hype",
    "what did crypto zach say about solana",
    "what did zach say about ansem",               # named first, he is asked
])
def test_naming_him_first_is_his_archive(text):
    assert route(text) == ("zach", True)


@pytest.mark.parametrize("text, author", [
    ("what did i say about bitcoin 48k", LEX),      # somebody else's "i"
    ("what did ansem say about zach", LEX),         # Ansem named first
    ("what did ansem say about solana", ZACH_ID),   # he asks about another show
    ("what did zachxbt say about the hack", LEX),   # not him
    ("what did threadguy say about hype", LEX),
])
def test_everything_else_is_not_his(text, author):
    assert route(text, author)[0] is None


def test_his_thread_suggests_but_does_not_choose():
    lead = "@CryptoZachLA @mbubbleSearch what did he say about hype"
    assert streamer_for(" what did he say about hype", lead, LEX, {"zach": ZACH}) == ("zach", False)
    # Typed mid-sentence it is not a thread hint: it names him, which chooses.
    mid = "@mbubbleSearch is @CryptoZachLA right about this"
    assert streamer_for(mid, mid, LEX, {"zach": ZACH}) == ("zach", True)
    other = "@mbubbleSearch @blknoiz06 what about zcash"
    assert streamer_for(" what about zcash", other, LEX, {"zach": ZACH}) == (None, False)


@pytest.mark.anyio
async def test_his_own_question_reaches_his_archive(tmp_path):
    show, zach = Recorder(), Recorder()
    await build(tmp_path, show, zach).compose(mention(
        "@mbubbleSearch what did i say about bitcoin 48k level?", ZACH_ID))
    assert zach.asked and not show.asked
    # His "i" is left alone: the prompt answers him as "you".
    assert "i say" in zach.asked[0]


@pytest.mark.anyio
async def test_the_same_question_from_anyone_else_stays_on_the_show(tmp_path):
    show, zach = Recorder(), Recorder()
    await build(tmp_path, show, zach).compose(mention(
        "@mbubbleSearch what did i say about bitcoin 48k level?"))
    assert show.asked and not zach.asked


@pytest.mark.anyio
async def test_a_miss_on_his_own_question_is_not_answered_from_the_show(tmp_path):
    """Ansem's 48k is not his. Nothing found is the honest reply."""
    show, zach = Recorder(), Recorder(MISS)
    await build(tmp_path, show, zach).compose(mention(
        "@mbubbleSearch what did i say about bitcoin 48k level?", ZACH_ID))
    assert zach.asked and not show.asked


@pytest.mark.anyio
async def test_a_miss_elsewhere_is_never_answered_from_his_streams(tmp_path):
    show = Recorder(MISS)
    zach = Recorder()
    await build(tmp_path, show, zach).compose(mention(
        "@mbubbleSearch what was said about the fed"))
    assert show.asked and not zach.asked


@pytest.mark.anyio
async def test_a_deploy_without_his_archive_answers_as_before(tmp_path):
    show = Recorder()
    bot = MentionBot(Client(), show, streamers={"zach": {**ZACH, "index": None}},
                     post_limit=1500, state_path=tmp_path / "state.json")
    await bot.compose(mention("@mbubbleSearch what did zach say about 48k"))
    assert show.asked


def test_he_is_never_met_with_silence(tmp_path):
    bot = build(tmp_path, Recorder(), Recorder())
    assert ZACH_ID in bot._priority


def test_the_running_bot_is_handed_the_streamers():
    main = (ROOT / "app" / "main.py").read_text()
    wiring = main.split("bot = MentionBot(")[1].split("\n    )")[0]
    assert "streamers={who: {**STREAMERS[who], \"index\": index}" in wiring
    assert 'getattr(app.state, "streamers", {})' in wiring


def test_his_id_is_his_and_not_a_handle():
    assert ZACH_ID == "1531327171" and ZACH["x_handle"] == "CryptoZachLA"


# --- the link and the level ------------------------------------------------------

def test_his_moment_links_his_x_replay_at_the_second():
    assert (on_x("https://www.youtube.com/watch?v=6rJ0Bb0kAAs&t=2402s")
            == "https://x.com/i/broadcasts/2KoeLlZOaQrNYe?t=2401")
    # From before he streamed on X: YouTube, still at the second.
    yt = "https://www.youtube.com/watch?v=p35cuMncFA4&t=2861s"
    assert on_x(yt) == yt


@pytest.mark.parametrize("asked, forms", [
    ("what did i say about bitcoin 48k level?", ["48k", "48 thousand", "48 000"]),
    ("$63.7K", ["63.7k", "63.7 thousand", "63 700"]),
    ("1.5m", ["1.5m", "1.5 million"]),
    ("the 48 day moving average", []),
    ("", []),
])
def test_a_level_is_looked_up_every_way_it_is_written(asked, forms):
    assert level_forms(asked) == forms


def test_his_48k_question_finds_the_line_that_said_48000():
    """17 Nov 2026, 40:02: "down to like 52,000, 48,000". The transcript
    never says "48k" there, and the passage was 14th behind windows that
    said "level" a few times."""
    ids = TermIndex(path_for("zach")).lookup("what did i say about bitcoin 48k level?")
    assert "70a14f16e22be114287e29cf5a668295" in ids[:6]
