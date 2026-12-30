"""The bot answers "what did ansem tweet" from his own posts (app/posts.py).

30 Dec 2026: Lex asked for it. Until then the bot never read them, because
an answer about the show that came from a post is a different claim. That
is still the rule for a question about what he SAID, so most of this file
is the questions that must not move.
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import posts, x_bot  # noqa: E402
from app.podcast import PodcastHit  # noqa: E402
from app.schemas import PodcastSearchResponse  # noqa: E402
from app.x_api import Mention  # noqa: E402
from app.x_bot import (  # noqa: E402
    MentionBot,
    as_speaker,
    asks_for_his_posts,
    one_cashtag,
    posts_style,
    question_from,
    reply_style,
    weighted_length,
)
from tests.test_bot_rasmr import Client, Recorder  # noqa: E402

LEX = "1990000000000000000"


def wants(text, speaker=None):
    return asks_for_his_posts(as_speaker(question_from(text), speaker), text)


# --- which questions go to his posts -----------------------------------------

@pytest.mark.parametrize("question", [
    "what did ansem tweet about zcash",
    "did ansem ever post about hyperliquid?",
    "when did ansem first tweet about zec",
    "what has ansem posted about anthropic",
    "has ansem ever posted about venice",
    "what did @blknoiz06 tweet about fartcoin",
    "what was ansem's last tweet",
    "what is ansem's most recent post about?",
    "show me ansem's tweets about pump",
    "ansem tweets about venice",
    "tweets from ansem about bitcoin",
    "what did ansem say on twitter about eth",
    "what did ansem say about zcash on x",
    "what did ansem say in his tweets about wif",
    "what's on ansem's timeline about robotics",
    "has ansem ever tweeted about elon?",          # he is the one asked about
    "did ansem post about the last episode",       # he wrote it, whatever about
    "how many times did ansem tweet about fartcoin",
    "find the tweet where ansem says memecoins arent scams",   # went to the shows, 30 Dec 2026
    "what was ansem posting about in june 2025?",               # and so did this
    "when did ansem start tweeting about anthropic",
    "which tweet did ansem call the bottom in, the tweet ansem deleted?",
])
def test_what_he_posted_is_asked_of_his_posts(question):
    assert wants("@mbubbleSearch " + question)


@pytest.mark.parametrize("question", [
    "what did ansem say about zcash",
    "what did ansem say about zcash on the last episode",
    "why does ansem think eth is done",
    "what did ansem say on the show about his tweet",
    "what did ansem say on x spaces about sol",
    "what did ansem say about elon's tweet",
    "what did ansem say about twitter",
    "what did ansem think about the x algorithm",
    "what did ansem say about posting every day",
    "did ansem say he would post the chart",
    "who posted the chart ansem was talking about",
    "what did banks say about ansem's tweet",      # Banks is speaking
    "what did elon say about ansem on x",
    "what did threadguy say about ansem's posts",
    "what did banks tweet about hype",             # not somebody whose posts we have
    "what did elon tweet about doge",
    "what does ansem think of post-quantum bitcoin",
    "summarize the latest episode",
    "ansem posted about this yesterday lol",       # nobody asked anything
    "this ansem post is wild",
])
def test_everything_else_stays_where_it_was(question):
    assert not wants("@mbubbleSearch " + question)


@pytest.mark.parametrize("text, speaker, his", [
    ("@blknoiz06 @mbubbleSearch did he tweet about this before?", None, True),
    ("@blknoiz06 @mbubbleSearch what did he say about zec", None, False),
    ("@blknoiz06 @mbubbleSearch what did he say on the show about his tweet", None, False),
    ("@blknoiz06 @notthreadguy @mbubbleSearch what did he post", None, False),
    ("@Banks @mbubbleSearch what did he post about zec", None, False),
    ("@mbubbleSearch what did he post about zec", None, False),
    ("@mbubbleSearch what did i tweet about zcash", "Ansem", True),
    ("@mbubbleSearch have i ever posted about venice", "Ansem", True),
    ("@mbubbleSearch show me my tweets about sol", "Ansem", True),
    ("@mbubbleSearch what did i say about zcash", "Ansem", False),
    ("@mbubbleSearch what did i tweet about zcash", "Banks", False),
    ("@mbubbleSearch what did i tweet about zcash", None, False),
])
def test_he_and_i(text, speaker, his):
    assert wants(text, speaker) is his


# --- an answer is checked against the posts it was given ----------------------

def hit(number, day, text, kind="post"):
    return PodcastHit(episode_id=str(number), title=posts.KINDS[kind], start_seconds=0.0,
                      timestamp="", deep_link=posts.address(number), text=text,
                      speakers=["Ansem"], published_at=day, score=0.6)


HITS = [
    hit(1973084557789307203, "2025-09-30", "theyre pumping Zcash l m a o https://t.co/abc"),
    hit(2053151909087674561, "2026-05-09",
        "$VVV up 700% on the year and 2x since beginning of May\n\nprivacy > everything"),
    hit(2100000000000000001, "2026-11-12", "what the fuck is going on with $ZEC today", "reply"),
]


@pytest.mark.parametrize("answer, number", [
    ('On 30 September 2025 he posted "theyre pumping Zcash l m a o".', 1973084557789307203),
    ('On 30 September 2025 he posted “theyre pumping Zcash l m a o.”', 1973084557789307203),
    ('On May 9, 2026 he wrote "$VVV up 700% on the year ... since beginning of May".',
     2053151909087674561),
    ('On 9 May 2026: "2x since beginning of May privacy > everything"', 2053151909087674561),
    ('In a reply on 12 November 2026 he asked "what the f*** is going on with $ZEC today".',
     2100000000000000001),
    ("On 2026-05-09 he said Venice had gone up seven times that year.", 2053151909087674561),
    # The one he is quoted from, not the first date in the sentence.
    ('He laughed at it on 30 September 2025. By 12 November 2026 it was '
     '"going on with $ZEC today".', 2100000000000000001),
])
def test_an_answer_that_holds_up_names_its_post(answer, number):
    from app.x_bot import soften
    assert posts.cited_post(answer, HITS, masked=soften).episode_id == str(number)


@pytest.mark.parametrize("answer", [
    'On 30 September 2025 he posted "zcash is going to 1000".',         # never wrote it
    'On 30 September 2025 he posted "theyre pumping Zcash" and "sell it all".',
    'On 1 October 2025 he posted "theyre pumping Zcash l m a o".',      # not that day
    'He posted "theyre pumping Zcash l m a o".',                        # no date
    "He is bullish on Zcash.",
    'On 30 September 2025 he posted "theyre pumping Zcash l m a o.',    # half a quotation
    "",
])
def test_an_answer_that_does_not_hold_up_names_nothing(answer):
    assert posts.cited_post(answer, HITS) is None


def test_words_from_the_question_may_be_quoted_back():
    answer = 'He first posted about "privacy coins" on 30 September 2025: "theyre pumping Zcash l m a o".'
    assert posts.cited_post(answer, HITS, "when did ansem tweet about privacy coins")
    assert posts.cited_post(answer, HITS, "when did ansem tweet about zcash") is None


def test_dates_are_read_however_they_are_written():
    assert posts.dates_in("On 5 June 2026, Jun 6 2026, the 7th of June 2026, June 8th, 2026 "
                          "and 2026-06-09.") == [f"2026-06-0{n}" for n in range(5, 10)]
    assert posts.dates_in("in June 2026, on 31 February 2026, may 2026") == []


# --- the reply ----------------------------------------------------------------

class Posts:
    """The posts index, answering from a script."""

    def __init__(self, *answers, hits=HITS):
        self.answers, self.hits, self.asked = list(answers), hits, []

    async def search(self, query, top_k=None, instruction=None, model=None):
        self.asked.append((query, instruction, model))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return PodcastSearchResponse(answer=answer, hits=self.hits, model="m")


GOOD = 'On 30 September 2025 he posted "theyre pumping Zcash l m a o".'
ASK = "@mbubbleSearch what did ansem tweet about zcash?"


def mention(text=ASK, author=LEX, n="1", thread=None):
    return Mention(id=n, text=text, author_id=author, conversation_id=thread or n,
                   author_verified=True, author_verified_type="blue")


def build(tmp_path, his, show=None, **kw):
    return MentionBot(Client(), show or Recorder("show"), posts_index=his, post_limit=1500,
                      include_links="always", site="search.lexthedev.com",
                      state_path=tmp_path / "state.json", **kw)


def test_the_reply_quotes_him_dates_it_and_links_our_page_for_the_post(tmp_path):
    show, his = Recorder("show"), Posts(GOOD)
    bot = build(tmp_path, his, show, search_model="deepseek-v4-1-flash")
    reply = asyncio.run(bot.compose(mention()))
    assert reply == GOOD + ("\n\nHis post:\nhttps://search.lexthedev.com/posts/"
                            "1973084557789307203")
    assert weighted_length(reply) <= 1500
    # Never a link to the post itself: X shows one as a quote of it.
    assert "/status/" not in reply and "x.com/" not in reply
    (query, instruction, model), = his.asked
    assert query == "what did ansem tweet about zcash?" and model == "deepseek-v4-1-flash"
    assert instruction == posts_style(1500)
    assert not show.asked


def test_a_link_under_the_question_is_not_searched_for(tmp_path):
    his = Posts(GOOD)
    asyncio.run(build(tmp_path, his).compose(mention(ASK + "\n\nhttps://t.co/HyFfK9o3BW")))
    assert his.asked and "http" not in str(his.asked)


def test_a_question_about_the_show_never_reaches_his_posts(tmp_path):
    show, his = Recorder("show"), Posts(GOOD)
    asyncio.run(build(tmp_path, his, show).compose(
        mention("@mbubbleSearch what did ansem say about zcash?")))
    assert show.asked and not his.asked


def test_with_no_posts_wired_the_show_answers_as_before(tmp_path):
    show = Recorder("show")
    asyncio.run(build(tmp_path, None, show).compose(mention()))
    assert show.asked


@pytest.mark.parametrize("text", [
    "@mbubbleSearch what was ansem's latest tweet about the latest episode?",
    "@mbubbleSearch what are the topics ansem tweets about?",
    "@mbubbleSearch what did ansem tweet about, recap episode 14",
    "@mbubbleSearch what's a funny ansem tweet, tell me a joke",
])
def test_the_lookups_for_an_episode_stand_aside(tmp_path, text):
    his = Posts(GOOD)
    assert "/posts/" in asyncio.run(build(tmp_path, his).compose(mention(text)))
    assert his.asked


def test_an_answer_that_cannot_be_checked_is_asked_for_again(tmp_path):
    his = Posts('On 30 September 2025 he posted "zcash to 1000".', GOOD)
    assert "/posts/1973084557789307203" in asyncio.run(build(tmp_path, his).compose(mention()))
    assert len(his.asked) == 2


@pytest.mark.parametrize("answer", [
    posts.NOT_FOUND, "", 'On 30 September 2025 he posted "zcash to 1000".'])
def test_with_nothing_to_stand_on_it_says_what_it_looked_in(tmp_path, monkeypatch, answer):
    monkeypatch.setattr(posts, "coverage", lambda who=None: {
        "count": 9361, "first": "2025-05-01", "last": "2026-12-29"})
    reply = asyncio.run(build(tmp_path, Posts(answer)).compose(mention()))
    assert reply == ("I couldn't find that in his posts. The ones I can search run from "
                     "1 May 2025 to 29 December 2026.")


def test_the_second_try_is_told_what_was_wrong_with_the_first(tmp_path):
    # 4 October written as the 5th, on 30 December 2026, and again on the retry.
    his = Posts('On 1 October 2025 he posted "theyre pumping Zcash l m a o".', GOOD)
    asyncio.run(build(tmp_path, his).compose(mention()))
    assert "thrown away" not in his.asked[0][1]
    assert "none of the posts is from 1 October 2025" in his.asked[1][1]


def test_the_right_post_with_the_wrong_date_three_times_is_quoted_without_the_model(tmp_path):
    his = Posts('On 1 October 2025 he posted "theyre pumping Zcash l m a o".')
    reply = asyncio.run(build(tmp_path, his).compose(mention()))
    assert len(his.asked) == 3
    assert reply == ('30 September 2025: "theyre pumping Zcash l m a o"\n\nHis post:\n'
                     "https://search.lexthedev.com/posts/1973084557789307203")


def test_posts_nobody_quoted_are_never_offered_as_the_answer(tmp_path):
    reply = asyncio.run(build(tmp_path, Posts("He has not posted about dentists.")).compose(mention()))
    assert reply.startswith("I couldn't find that in his posts.")


def test_a_miss_in_a_thread_already_answered_is_silence(tmp_path):
    bot = build(tmp_path, Posts(posts.NOT_FOUND))
    bot.state.conversation_replies["77"] = 1
    assert asyncio.run(bot.compose(mention(n="78", thread="77"))) is None


def test_try_again_asks_his_posts_again(tmp_path):
    his = Posts(GOOD)
    bot = build(tmp_path, his)
    asyncio.run(bot.compose(mention()))
    assert "/posts/" in asyncio.run(bot.compose(mention("@mbubbleSearch try again", n="2")))
    assert [q for q, *_ in his.asked] == ["what did ansem tweet about zcash?"] * 2


def test_his_swearing_is_starred_and_a_link_the_model_wrote_is_gone(tmp_path):
    his = Posts('On 12 November 2026 he wrote "what the fuck is going on with $ZEC today" '
                "https://evil.example/drain")
    reply = asyncio.run(build(tmp_path, his).compose(mention()))
    assert "f***" in reply and "fuck" not in reply and "evil" not in reply


def test_each_post_gets_a_paragraph_however_the_model_laid_it_out(tmp_path):
    # Both shapes came out of the bot as one block on 30 December 2026.
    one = 'On 30 September 2025 he wrote "theyre pumping Zcash l m a o"'
    for between in ("\n", " "):
        said = between.join([one] * 5)
        reply = asyncio.run(build(tmp_path, Posts(said)).compose(mention()))
        assert reply.split("\n\nHis post:")[0] == "\n\n".join([one] * 5)


def test_a_line_break_inside_his_words_does_not_end_the_paragraph():
    from app.x_bot import _a_post_a_paragraph
    assert _a_post_a_paragraph('On 5 May 2026: "$150: end of quarter\n$600: end of cycle"\nLater.'
                               ) == 'On 5 May 2026: "$150: end of quarter $600: end of cycle"\n\nLater.'


def test_a_very_long_answer_still_carries_its_link(tmp_path):
    his = Posts(GOOD + " " + "He kept posting about it. " * 90)
    reply = asyncio.run(build(tmp_path, his).compose(mention()))
    assert weighted_length(reply) <= 1500
    assert reply.endswith("/posts/1973084557789307203")


def test_the_log_counts_a_miss_in_his_posts_as_a_miss():
    bot = (ROOT / "app" / "x_bot.py").read_text()
    assert "answered=not (is_a_miss(text) or posts.found_nothing(text))" in bot


def test_the_server_and_the_dry_run_both_hand_the_bot_his_posts():
    assert 'posts_index=getattr(app.state, "posts", None)' in (ROOT / "app" / "main.py").read_text()
    assert "posts_index=his_posts" in (ROOT / "scripts" / "ask_bot.py").read_text()


def test_the_style_asks_for_dates_where_the_show_asks_for_a_timestamp():
    ours = posts_style(1500)
    assert "timestamp" not in ours and "full date" in ours and posts.NOT_FOUND in ours
    assert "Give the timestamp" in reply_style(1500)
    # Both are told the same length, in the same words.
    assert ours.splitlines()[2] == reply_style(1500).splitlines()[2]


# --- one cashtag ---------------------------------------------------------------

@pytest.mark.parametrize("text, out", [
    ("$ZEC and $HYPE and $SOL", "$ZEC and HYPE and SOL"),
    ("$HYPE at $60, then $HYPE at $72.50", "$HYPE at $60, then HYPE at $72.50"),
    ("from $60 to $600", "from $60 to $600"),
    ("up $5M on $PUMP, $5M more on $FARTCOIN.", "up $5M on $PUMP, $5M more on FARTCOIN."),
    ("no tickers", "no tickers"),
    ("", ""),
])
def test_x_takes_one_cashtag_a_post(text, out):
    assert one_cashtag(text) == out


def test_every_reply_goes_out_with_one_cashtag(tmp_path):
    """Whatever wrote it: the check sits where every reply passes."""
    class Sends(Client):
        sent: list = []

        async def replied_to(self, limit=5):
            return set()

        async def reply(self, text, to, allow_link=False):
            self.sent.append(text)
            return "9"

    client = Sends()
    his = Posts('On 9 May 2026 he wrote "$VVV up 700% on the year", and on 12 November 2026 '
                '"going on with $ZEC today".')
    bot = MentionBot(client, Recorder("show"), posts_index=his, post_limit=1500,
                     include_links="always", site="search.lexthedev.com",
                     state_path=tmp_path / "state.json")
    assert asyncio.run(bot._answer(mention()))
    assert len(re.findall(r"\$[A-Z]", client.sent[-1])) == 1
    assert "https://search.lexthedev.com/posts/2053151909087674561" in client.sent[-1]


@pytest.mark.parametrize("wrote, sent", [
    ('He wrote "zero crypto, apart from .25 BTC that a friend sent me".',) * 2,
    ('On 4 June 2010 he wrote "pretending to be me :)  This is actually me."',
     'On 4 June 2010 he wrote "pretending to be me :)  This is actually me."'),
    ('He wrote "My hope is *all* current investors remain".',) * 2,
    ('He wrote "Excited to announce the launch of x.com!" that day.',
     'He wrote "Excited to announce the launch of x .com!" that day.'),
    ('He wrote "Gamestonk!! https://t.co/RZtkDzAewJ" once.', 'He wrote "Gamestonk!!" once.'),
    ("**He wrote** \"yes\" , see https://evil.example/drain", "He wrote \"yes\", see"),
    ('- He wrote “no” .', 'He wrote “no”.'),
])
def test_the_clean_up_keeps_off_his_words(wrote, sent):
    """The bot's second answer about Elon Musk's bitcoin read "apart
    from.25 BTC" (30 December 2026)."""
    assert x_bot._around_his_words(wrote) == sent


def test_taking_a_tag_out_of_a_reply_leaves_his_punctuation_alone():
    said = 'he wrote "I let @jack know :) I own .25 BTC" , once'
    assert x_bot.disarm(said) == 'he wrote "I let jack know :) I own .25 BTC", once'
