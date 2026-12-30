"""A post longer than 280 characters is read to the end.

30 December 2026. The dev announced the posts search in a 413 character
post and, 325 characters in, asked this account to show it: "@mbubbleSearch
what did ansem tweet about eth in december 2026?". X cuts `text` short at
280 and keeps the whole post in `note_tweet`, which the mentions read never
asked for. The bot saw a post tagging Ansem that asked nothing, and stayed
quiet. Anybody's question past the cut was lost the same way.
"""

from __future__ import annotations

import asyncio
import json
import logging
import types
from dataclasses import replace

import httpx
import pytest

from app import x_api
from app.x_api import XClient, XCredentials, full_text, only_carried
from app.x_bot import MentionBot, question_from

US = "2091231768200499200"
DEV = "1070767274808696832"
ANSEM = "973261472"
# As it was posted.
POST = (
    "@blknoiz06 calls himself \"the loudest eth hater on this app\". two weeks "
    "ago he started coming around.\n\n"
    "i found that by searching his tweets, which anyone can do now. 9,674 posts "
    "and replies, may 2025 to this week, in his own words with the date.\n\n"
    "search on the site, or tag the bot under any post. let's see it do one "
    "live:\n\n"
    "@mbubbleSearch what did ansem tweet about eth in december 2026?\n\n"
    "https://t.co/Nn606R1oEd")
CUT = POST[:273] + "… https://t.co/abcdefghij"


def tag(name: str, ident: str, text: str) -> dict:
    at = text.index("@" + name)
    return {"username": name, "id": ident, "start": at, "end": at + len(name) + 1}


LONG = {
    "id": "2138237159094284370", "conversation_id": "2138237159094284370",
    "author_id": DEV, "created_at": "2026-12-30T11:33:59.000Z",
    "in_reply_to_user_id": ANSEM, "text": CUT, "display_text_range": [0, 276],
    "entities": {"mentions": [tag("blknoiz06", ANSEM, CUT)]},
    "note_tweet": {"text": POST, "entities": {"mentions": [
        tag("blknoiz06", ANSEM, POST), tag("mbubbleSearch", US, POST)]}},
}


@pytest.fixture
def x(monkeypatch) -> XClient:
    """X, as it answers: the whole of a long post only when asked for."""
    def answer(request: httpx.Request) -> httpx.Response:
        asked = request.url.params.get("tweet.fields", "").split(",")
        post = {k: v for k, v in LONG.items()
                if k in asked or k in ("id", "text")}
        users = [{"id": DEV, "username": "Lexx_eth", "verified": True,
                  "verified_type": "blue"}]
        return httpx.Response(200, text=json.dumps(
            {"data": [post], "includes": {"users": users}}))

    real = httpx.AsyncClient
    monkeypatch.setattr(x_api.httpx, "AsyncClient", lambda **kw: real(
        **kw, transport=httpx.MockTransport(answer)))
    return XClient(XCredentials("k", "s", "t", "ts"), bot_user_id=US, dry_run=True)


def quiet_about(mention, caplog) -> bool:
    bot = MentionBot.__new__(MentionBot)
    bot._cited_episode, bot._speaker_ids, bot._dev = None, {}, DEV
    bot._client = types.SimpleNamespace(own_threads=set(), bot_user_id=US)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="app.x_bot"):
        try:
            return asyncio.run(bot.compose(mention)) is None
        except AttributeError:
            return False    # past the guards, into retrieval these stubs lack


def test_a_question_past_the_cut_is_heard(x, caplog):
    [mention] = asyncio.run(x.mentions())
    assert mention.text == POST
    assert "what did ansem tweet about eth in december 2026?" in question_from(mention.text)
    assert not mention.carried
    assert not quiet_about(mention, caplog)


def test_the_cut_version_is_what_went_unanswered(x, caplog):
    """So the test above fails if the whole post stops being read."""
    [mention] = asyncio.run(x.mentions())
    assert quiet_about(replace(mention, text=CUT), caplog)
    assert "dev tagging other accounts" in caplog.text


def test_a_long_post_asked_about_is_read_to_the_end_too(x):
    """Asked "what is this about" under a long post, the end of it counts."""
    found = asyncio.run(x.post_by_id(LONG["id"]))
    assert found["text"] == POST


def test_a_short_post_is_what_it_was():
    assert full_text({"text": "gm"}) == "gm"
    assert full_text({"text": "gm", "note_tweet": None}) == "gm"
    assert full_text({"text": "gm", "note_tweet": {}}) == "gm"
    assert full_text({}) == ""


@pytest.mark.parametrize("repeats_the_handles", [True, False])
def test_a_long_reply_is_carried_only_when_nobody_typed_us(repeats_the_handles):
    """X puts our handle in front of a long reply as well. The full version
    may or may not have those handles in it, so both are held."""
    front = "@blknoiz06 @mbubbleSearch "
    said = "happy birthday brother " * 20

    def reply(typed: str) -> dict:
        whole = (front if repeats_the_handles else "") + typed
        at = [i for i in range(len(whole)) if whole.startswith("@mbubbleSearch", i)]
        short = (front + typed)[:273] + "…"
        return {"text": short, "display_text_range": [len(front), len(short)],
                "entities": {"mentions": [tag("mbubbleSearch", US, short)]},
                "note_tweet": {"text": whole, "entities": {"mentions": [
                    {"id": US, "start": i, "end": i + 14} for i in at]}}}

    assert only_carried(reply(said), US)
    assert not only_carried(reply(said + "@mbubbleSearch when did he turn 30?"), US)
