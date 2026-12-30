"""Elon Musk's posts, beside Ansem's (app/posts.py): the same engine with
different words, and never one in the other's place.

30 Dec 2026: Lex asked for them, and for no mistakes, because the person
they are for can read every one and knows what he wrote. So what is held
here is mostly what must not cross: his posts and Ansem's, what he wrote
and what he said in an interview, and the two things he calls doge.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import post_words, posts
from app.podcast import PodcastHit, PodcastIndex, PodcastSearchResponse, asks_for_advice
from app.x_bot import as_speaker, asks_for_his_posts, question_from
from tests.test_bot_posts import ASK, GOOD, Posts, build, mention
from tests.test_bot_rasmr import Recorder

ROOT = Path(__file__).resolve().parent.parent
ELON = posts.ELON
SUBJECTS = json.loads((ROOT / "data" / "elon_subjects.json").read_text())


def whose(text, speaker=None):
    asked = as_speaker(question_from(text), speaker)
    return [who for who in ("ansem", "elon") if asks_for_his_posts(asked, text, who)]


# --- which questions go to them ------------------------------------------------

@pytest.mark.parametrize("question", [
    "what did elon tweet about doge",
    "what did elon musk post about mars?",
    "when did elon first tweet about bitcoin",
    "what did @elonmusk tweet about openai",
    "did musk ever post about ansem",
    "what was elon's first tweet",
    "how many times has elon musk tweeted about dogecoin",
    "show me elon's tweets about ai",
    "elon tweets about free speech",
    "tweets by elon musk about population",
    "what did elon say on twitter about the sec",
    "what did elon say on x about zuckerberg",
    "has elon ever tweeted about solana?",
    "what did elon post about buying twitter",
    "what was elons first tweet",                   # nobody types the apostrophe
    "elons tweets about mars",
])
def test_what_elon_posted_is_asked_of_his_posts(question):
    assert whose("@mbubbleSearch " + question) == ["elon"]


@pytest.mark.parametrize("question", [
    "what did elon say about doge",                  # the interviews
    "what did elon musk say about mars on rogan",
    "why does elon think ai is dangerous",
    "what did elon say on the podcast about his tweet",
    "what did elon say about twitter",
    "why did elon buy twitter",
    "what did elon say about ansem's tweet",
    "what did banks say about elon's tweet",         # Banks is speaking
    "what does threadguy think of elon's posts",
    "what did banks say about ansems tweet",
    "elon posted about this again lol",              # nobody asked anything
])
def test_what_elon_said_stays_with_the_interviews(question):
    assert whose("@mbubbleSearch " + question) == []


@pytest.mark.parametrize("question, who", [
    ("what did ansem tweet about elon", "ansem"),
    ("ansems tweets about zec", "ansem"),
    ("has ansem ever posted about elon musk", "ansem"),
    ("what did elon tweet about ansem", "elon"),
    ("ansem's posts about elon's rockets", "ansem"),
])
def test_the_one_who_wrote_it_is_the_one_asked(question, who):
    assert whose("@mbubbleSearch " + question) == [who]


@pytest.mark.parametrize("text, who", [
    ("@elonmusk @mbubbleSearch did he tweet about this before?", ["elon"]),
    ("@elonmusk @mbubbleSearch what did he say about mars", []),
    ("@blknoiz06 @mbubbleSearch did he tweet about this before?", ["ansem"]),
    ("@elonmusk @notthreadguy @mbubbleSearch what did he post", []),
])
def test_under_one_of_his_posts_he_is_him(text, who):
    assert whose(text) == who


# --- the reply -------------------------------------------------------------------

def stored(number, day, text, kind="post", to=None):
    return SimpleNamespace(score=0.6, metadata={
        "post_id": str(number), "created_at": f"{day}T00:00:00+00:00", "text": text,
        "day": int(day.replace("-", "")), "kind": kind, "is_reply": kind == "reply",
        "author": "Elon Musk", **({"to": to} if to else {})})


FIRST = stored(1113009339743100929, "2019-04-02", "Dogecoin might be my fav cryptocurrency. It’s pretty cool.")
REPLY = stored(1113010000000000000, "2019-04-02", "@someone Much wow", "reply", "someone")


class Elons(Posts):
    who = ELON


def test_the_bot_answers_from_elon_s_posts_and_links_elon_s(tmp_path):
    show, his = Recorder("show"), Posts(GOOD)
    theirs = Elons('On 2 April 2019 he posted "Dogecoin might be my fav cryptocurrency."',
                   hits=[posts.to_hit(FIRST, who=ELON)])
    bot = build(tmp_path, his, show, elon_posts_index=theirs)
    reply = asyncio.run(bot.compose(mention("@mbubbleSearch when did elon first tweet about doge?")))
    assert reply == ('On 2 April 2019 he posted "Dogecoin might be my fav cryptocurrency."\n\nHis post:\n'
                     "https://search.lexthedev.com/elon/posts/1113009339743100929")
    assert not his.asked and not show.asked
    # And Ansem's still come from Ansem's.
    assert "/posts/1973084557789307203" in asyncio.run(bot.compose(mention(ASK, n="2")))
    assert len(his.asked) == 1 and len(theirs.asked) == 1


def test_with_only_ansem_s_loaded_elon_is_not_answered_from_them(tmp_path):
    show, his = Recorder("show"), Posts(GOOD)
    asyncio.run(build(tmp_path, his, show).compose(mention("@mbubbleSearch what did elon tweet about doge?")))
    assert show.asked and not his.asked


def test_a_miss_names_the_days_of_the_right_person(tmp_path, monkeypatch):
    monkeypatch.setattr(posts, "coverage", lambda who=posts.ANSEM: {
        "count": 9, "first": "2010-06-04" if who is ELON else "2025-05-01", "last": "2025-04-13"})
    bot = build(tmp_path, Posts(GOOD), elon_posts_index=Elons(posts.NOT_FOUND, hits=[]))
    reply = asyncio.run(bot.compose(mention("@mbubbleSearch what did elon tweet about dentists?")))
    assert "4 June 2010 to 13 April 2025" in reply


def test_the_server_and_the_dry_run_both_hand_the_bot_elon_s():
    assert 'elon_posts_index=getattr(app.state, "elon_posts", None)' in (ROOT / "app" / "main.py").read_text()
    assert "elon_posts_index=elon_posts" in (ROOT / "scripts" / "ask_bot.py").read_text()


# --- what the model is told -----------------------------------------------------

def test_the_rules_name_the_right_person():
    for who, other in ((posts.ANSEM, "Elon Musk"), (ELON, "Ansem")):
        rules = posts.system_prompt(who)
        assert who.name in rules and other not in rules
    assert "Department of Government Efficiency" in posts.system_prompt(ELON)
    assert not {"—", "–"} & set(posts.system_prompt(ELON))


def test_a_post_carries_who_wrote_it_and_who_he_was_answering():
    first, reply = posts.to_hit(FIRST, who=ELON), posts.to_hit(REPLY, who=ELON)
    assert first.speakers == ["Elon Musk"] and first.title == "Elon Musk on X"
    assert first.deep_link == "https://x.com/elonmusk/status/1113009339743100929"
    assert reply.title == "Elon Musk on X, replying to @someone"
    assert posts.as_post(reply)["to"] == "someone" and "to" not in posts.as_post(first)
    laid_out = posts.PostsIndex._format([first, reply])
    assert "Elon Musk" in laid_out and "Ansem" not in laid_out


def test_a_handle_that_is_not_one_never_reaches_a_title():
    odd = posts.to_hit(stored(1113010000000000001, "2019-04-02", "wow", "reply", "<b>x</b>"), who=ELON)
    assert odd.title == "Elon Musk on X, replying to someone"


@pytest.mark.parametrize("text, his", [
    ("So true “@jlgolson: a packet goes to a bar and asks for beer.”", "So true"),
    ("Thanks Woz! \"@stevewoz: Here to pick up my new car! (at @TeslaMotors)\"", "Thanks Woz!"),
    ("Love EFF “@arstechnica: EFF inaugurates “Stupid Patent of the Month” http://t.co/3A by @joe”", "Love EFF"),
    ("One learns daily “@UberFacts: A “Buttload” is a measurement - Equal to 126 gallons.”", "One learns daily"),
    ("Says it all ... RT “@jonlovett: If Mayans were good at this, there'd be Mayans.”", "Says it all ..."),
    ("“@SpaceX: Soft water landing of the booster.”", ""),
    ("As @SpaceX said: “we will land it”", "As @SpaceX said: “we will land it”"),
    ("Great work by @NASA, “the best”", "Great work by @NASA, “the best”"),
    ("RT if you agree", "RT if you agree"),
])
def test_words_he_pasted_in_are_not_his(text, his):
    """Before X had a quote button. The model never sees them, and an
    answer that gives them as his does not pass."""
    assert posts.his_part(text).strip() == his
    row = posts.to_hit(stored(300000000000000000, "2013-01-26", text), who=ELON)
    if his != text:
        assert text.split(":", 1)[1][2:20] not in posts.PostsIndex._format([row])


def test_a_quotation_of_somebody_else_s_pasted_words_is_refused():
    row = posts.to_hit(stored(300000000000000000, "2013-01-26",
                              "So true “@jlgolson: a packet goes to a bar and asks for beer.”"), who=ELON)
    said = 'On 26 January 2013 he wrote "a packet goes to a bar and asks for beer".'
    assert posts.cited_post(said, [row]) is None
    assert posts.cited_post('On 26 January 2013 he wrote "So true" about a joke.', [row]) is row


def test_a_quotation_inside_a_quotation_is_still_his():
    """Asked about Venice, a right answer was thrown away twice: his post
    quotes a guest, and inside quotation marks those become single."""
    row = posts.to_hit(stored(300000000000000000, "2026-09-25",
                              'his play is venice: "from 15 million to about 90 million now... all paying"'),
                       who=ELON)
    said = "On 25 September 2026 he wrote \"his play is venice: 'from 15 million to about 90 million now'\"."
    assert posts.cited_post(said, [row]) is row
    assert posts.cited_post(said.replace("90", "95"), [row]) is None


@pytest.mark.parametrize("wrote, reads", [
    ('On 2 April 2019 he replied to a post saying "Dogecoin rulz".',
     'On 2 April 2019 he replied to a post, saying "Dogecoin rulz".'),
    ("he replied to someone's tweet by saying \"yes\"", "he replied to someone's tweet, saying \"yes\""),
    ('above a post he quoted saying "no"', 'above a post he quoted, he wrote "no"'),
    ('In reply to a user stating "x"', 'In reply to a user, saying "x"'),
    ('he replied to a post, saying "fine"', 'he replied to a post, saying "fine"'),
    ('On 2024-09-05 he wrote "2024-09-05 is the day"', 'On 5 September 2024 he wrote "2024-09-05 is the day"'),
    ("On 2024-13-45 nothing", "On 2024-13-45 nothing"),
    ("", ""),
])
def test_an_answer_never_hands_his_words_to_somebody_else(wrote, reads):
    """"He replied to a post saying X" says the other person wrote X."""
    assert posts.put_right(wrote) == reads


@pytest.mark.parametrize("question, advice", [
    ("what did he tweet about the moon", False),
    ("is spacex going to the moon", False),
    ("what did he say about buying twitter before he bought it", False),
    ("what did he say about selling his houses in california", False),
    ("is he short on time now", False),
    ("did he buy bitcoin in 2021", False),
    ("should i buy doge", True),
    ("should i still buy tesla", True),
    ("is doge a good buy", True),
    ("is tesla worth buying", True),
    ("will dogecoin go to the moon", True),
    ("what is his price target for tesla", True),
])
def test_only_a_request_for_advice_is_told_there_is_none(question, advice):
    """"What did elon say about going to the moon" opened with "I can't
    tell you what to buy or sell"."""
    assert asks_for_advice(question) is advice
    for namespace in ("elon", "elon_posts"):
        index = PodcastIndex.__new__(PodcastIndex)
        index._namespace = namespace
        assert index.wants_a_call(question) is advice


def test_the_shows_still_decline_the_way_they_did():
    index = PodcastIndex.__new__(PodcastIndex)
    assert index.wants_a_call("are they bullish on solana")
    assert index.wants_a_call("is it going to moon")


@pytest.mark.parametrize("worked_out", [True, False])
def test_a_post_the_search_worked_out_is_never_not_found(monkeypatch, worked_out):
    """"What was his first ever tweet" got the right post from the search
    and "I couldn't find that in his posts" from the model."""
    first = posts.to_hit(stored(15434727182, "2010-06-04",
                                "Please ignore prior tweets, as that was someone pretending to be me :)"),
                         who=ELON)

    async def engine(self, query, top_k=None, instruction=None, model=None):
        posts._TOLD.set(posts.Told("", frozenset({first.episode_id if worked_out else "1"}),
                                   must="2010-06-04"))
        return PodcastSearchResponse(answer=posts.NOT_FOUND, hits=[first], model="m")
    monkeypatch.setattr(PodcastIndex, "search", engine)
    index = posts.PostsIndex.__new__(posts.PostsIndex)
    index.who, index._namespace = ELON, "elon_posts"

    async def ask():
        found = await posts.for_the_page(index, "what was his first ever tweet", None)
        return found.answer, found.hits
    answer, hits = asyncio.run(ask())
    if worked_out:
        assert answer.startswith('4 June 2010: "Please ignore prior tweets') and hits == [first]
    else:
        assert (answer, hits) == (posts.NOT_FOUND, [])


@pytest.mark.parametrize("text, kind, kept, by_meaning", [
    ("the bird is freed", "post", True, True),
    ("Pronouns suck", "post", True, False),                 # two words, found by either
    ("Woke lies kill art", "quote", True, False),
    ("Yeah I like ICP", "reply", True, False),
    ("That is exactly his goal", "reply", True, False),     # whose goal?
    ("Haha true", "reply", False, False),
    ("Exactly", "post", False, False),
    ("@someone 🔥🔥🔥", "reply", False, False),
    ("https://t.co/abc", "post", False, False),
])
def test_his_short_posts_are_kept_and_kept_quiet(text, kind, kept, by_meaning):
    """"The bird is freed" is seventeen characters, and anything under
    twenty-five was thrown away."""
    from scripts import index_posts
    post = {"id": "1", "text": text, "is_reply": kind == "reply", "is_quote": kind == "quote"}
    assert (index_posts.worth_indexing(post) or index_posts.short_and_whole(post)) is kept
    if kept:
        assert index_posts.not_for_meaning(post) is not by_meaning
    assert index_posts.SHORT_ONES_COUNT == {"elon"}


@pytest.mark.parametrize("question, days", [
    ("what did elon tweet when he took over twitter", ("2022-10-27", "2022-10-28")),
    ("what did he tweet the day he bought twitter", ("2022-10-27", "2022-10-28")),
    ("what did he say about buying twitter before he bought it", ("2010-06-04", "2022-10-26")),
    ("what did he say about layoffs after elon musk acquired twitter", ("2022-10-28", "2025-04-13")),
    ("why did he buy twitter", None),
    ("what did he say before he bought it", None),            # bought what?
    ("what did he tweet about twitter", None),
])
def test_a_question_that_means_the_takeover_gets_its_days(question, days):
    """"What did he tweet the day he bought twitter" was a miss, with "the
    bird is freed" in the index."""
    assert posts.moment(question, ELON, "2010-06-04", "2025-04-13") == days
    assert posts.moment(question, posts.ANSEM, "2010-06-04", "2025-04-13") is None


def test_who_he_was_answering_is_not_what_he_wrote_about():
    """"Has he said anything about anthropic" quoted a reply from 2013 to
    @Anthropic, which was somebody else's account, about a test chamber."""
    to = posts.to_hit(stored(314179636445712384, "2013-03-20",
                             "@Anthropic Yeah, Plum Brook Space Power Facility @NASA", "reply", "Anthropic"),
                      who=ELON)
    read = posts.PostsIndex._format([to])
    assert "a post by @Anthropic" in read and "\nYeah, Plum Brook Space Power Facility @NASA\n" in read
    # Ansem's replies carry nobody's name beside them, so his keep theirs.
    his = posts.to_hit(stored(2000000000000000000, "2025-12-20", "@someone zec", "reply"))
    assert "\n@someone zec\n" in posts.PostsIndex._format([his])


@pytest.mark.parametrize("answer, nothing", [
    (posts.NOT_FOUND, True),
    ("On 20 March 2013 he replied to @Anthropic.\n\nI couldn't find that in his posts.", True),
    ("I couldn't find that in his posts from 2020.", True),
    ("On 4 June 2010 he wrote \"This is actually me\".", False),
    ("", False),
])
def test_an_answer_that_ends_in_a_miss_is_a_miss(answer, nothing):
    assert posts.found_nothing(answer) is nothing


@pytest.mark.parametrize("text, kind, gone", [
    ("6 hours works for me. Less than that and my brain is in pain", "reply", True),
    ("6 hours normally, but a lot less these days", "reply", True),
    ("@someone Yes, 3 to 6 months", "reply", True),
    ("About 3 weeks", "reply", True),
    ("10 to 14 days", "post", False),
    ("@someone 4 year cycle is dead", "reply", False),
    ("7 day suspension for doxxing. Some time away from Twitter is good for the soul", "reply", False),
    ("10 years ago, SpaceX server room was named Skynet as a joke.", "reply", False),
    ("Yeah, 60 Mins lied in a futile attempt to change the outcome of the election", "reply", False),
    ("Yeah I like ICP", "reply", False),
    ("One day Starship will land on the rusty sands of Mars", "reply", False),
    ("In recent years, hours were much higher.", "reply", False),
    ("80 hours a week is what it took to get Model 3 built at the Fremont factory, and I would not wish it on anyone",
     "reply", False),
])
def test_a_reply_that_only_says_how_long_is_no_evidence_of_what(text, kind, gone):
    """"6 hours works for me" was given as his working hours. He had been
    asked how much he sleeps, in a post that is not here."""
    hit = posts.to_hit(stored(1691410161565646849, "2023-08-15", text, kind), who=ELON)
    assert (hit is None) is gone


@pytest.mark.parametrize("wrote, left", [
    ('Elon Musk has discussed his working hours across several years:\n\nOn 5 August 2023 he wrote "I only left at 3am."',
     'On 5 August 2023 he wrote "I only left at 3am."'),
    ('On 22 February 2018 he wrote "apart from .25 BTC". He consistently reported holding it through subsequent years. '
     'On 14 March 2022 he wrote "I still own & won\'t sell my Bitcoin".',
     'On 22 February 2018 he wrote "apart from .25 BTC". On 14 March 2022 he wrote "I still own & won\'t sell my Bitcoin".'),
    ('He wrote "zero".\n\nHe maintained that he still held this 0.25 Bitcoin in later posts. On 14 March 2022 he wrote "won\'t sell".',
     'He wrote "zero".\n\nOn 14 March 2022 he wrote "won\'t sell".'),
    ('On 30 April 2024 he wrote "Not me." – indicating he does not plan to go. On 5 March 2024 he wrote "LFG!!!"\n\n'
     'His posts suggest he views it as unlikely.',
     'On 30 April 2024 he wrote "Not me.". On 5 March 2024 he wrote "LFG!!!"'),
    ('On 2 July 2024 he wrote "nobody is", suggesting 4 hours is too little.', 'On 2 July 2024 he wrote "nobody is".'),
    ('On 28 October 2022 he wrote "freed from jail", using "freed" of accounts.',) * 2,     # quotes, so it stays
    ('On 23 July 2023 he wrote "adieu to the birds", referring to the new name.', 'On 23 July 2023 he wrote "adieu to the birds".'),
    ('He wrote "he left, suggesting we go".',) * 2,
    ('Yes, repeatedly.\n\nOn 5 August 2023 he wrote "It changed. Over time. Repeatedly."',) * 2,
    ('83 posts of his mention Dogecoin across the years.',) * 2,
    (posts.NOT_FOUND,) * 2,
    ("He has discussed it repeatedly.",) * 2,           # never leaves nothing at all
])
def test_a_sentence_that_only_sums_him_up_is_dropped(wrote, left):
    assert posts.put_right(wrote) == left


@pytest.mark.parametrize("answer, wrong", [
    ('On 19 February 2021 he wrote "I have not sold any of my Bitcoin".', "it is from 26 April 2021"),
    ('On 26 April 2021 he wrote "I have not sold any of my Bitcoin".', ""),
    ('"I have not sold any of my Bitcoin", he wrote on 26 April 2021.', ""),
    ('On 19 February 2021 he wrote "I am an engineer, not an investor". He also wrote "I have not sold any of my Bitcoin".',
     "it is from 26 April 2021"),
    # No day is given for the second, so none is given wrongly.
    ('On 19 February 2021 he wrote "I am an engineer, not an investor". Later that year he wrote '
     '"I have not sold any of my Bitcoin".', ""),
    ('On 26 April 2021 he wrote "I have not sold any of my Bitcoin", and on 19 February 2021 '
     '"I am an engineer, not an investor".', ""),
])
def test_a_quotation_has_to_carry_the_date_of_its_own_post(answer, wrong):
    """Both dates were his and both quotations were his, and one had the
    other's date (30 December 2026)."""
    hits = [posts.to_hit(stored(1362790000000000000, "2021-02-19", "I am an engineer, not an investor"), who=ELON),
            posts.to_hit(stored(1386790000000000000, "2021-04-26", "I have not sold any of my Bitcoin", "reply"), who=ELON)]
    post, why = posts.check(answer, hits)
    assert (post is None) is bool(wrong) and wrong in why


def people_index(rows, about):
    """An index with these posts in it, the search by meaning bringing back
    `about` of them."""
    index = posts.PostsIndex.__new__(posts.PostsIndex)
    index.who, index._words = ELON, post_words.PostWords(Path("nowhere"), ELON.called)
    subjects = [{"slug": "sam-altman", "name": "Sam Altman", "said": r"\baltman\b", "exact": True,
                 "also": ["altman"], "kind": "person"},
                {"slug": "donald-trump", "name": "Donald Trump", "said": r"\btrump\b", "exact": True,
                 "also": ["trump"], "kind": "person"},
                {"slug": "grok", "name": "Grok", "said": r"\bgrok\b", "exact": True}]
    built = post_words.build([{"id": str(n), "text": t} for n, _, t in rows], subjects, slug="elon")
    index._words.ids, index._words._subjects = built["ids"], built["subjects"]
    hits = {f"elon-{n}": posts.to_hit(stored(n, day, t), who=ELON) for n, day, t in rows}

    async def these(ids):
        return [hits[i] for i in ids]
    index._these = these
    return index, [hits[f"elon-{n}"] for n in about]


@pytest.mark.parametrize("question, left", [
    ("what did he say about sam altman", {3, 4}),
    ("what does he think of altman", {3, 4}),
    ("did he call sam altman a liar about lying", {2, 3}),      # what else it asks about stays
    ("what did he say about trump", {5}),
    ("what did he say about lying", {1, 2}),
])
def test_a_question_about_a_person_is_answered_about_that_person(question, left):
    """"What did he say about Sam Altman" was answered with three posts
    about Sam Harris."""
    base = 1600000000000000000
    rows = [(base + 1, "2022-11-29", "Sam used to be so rational! Too much meditation"),
            (base + 2, "2022-11-30", "Lying is evil and always was"),
            (base + 3, "2024-09-26", "Sam Altman is Little Finger"),
            (base + 4, "2025-01-23", "Altman literally testified to Congress"),
            (base + 5, "2025-01-24", "Trump will win")]
    near = {"sam": (1, 2, 3), "altman": (1, 2), "trump": (2, 4), "lying": (1, 2)}
    index, hits = people_index(rows, [base + n for n in next(v for k, v in near.items() if k in question)])
    got = asyncio.run(index._naming_them(question, hits, None, 40))
    assert {int(h.episode_id) - base for h in got} == left


def test_the_shipped_people_are_marked_as_people():
    words = post_words.PostWords(ELON.words, ELON.called)
    if not words.ids:
        pytest.skip("the word file is written by scripts/index_posts.py")
    for name in ("trump", "sam altman", "sam harris", "bezos", "zuck"):
        ids, names, more = words.about_people(f"what did he say about {name}")
        assert ids and names and not more, name


@pytest.mark.parametrize("question, spread", [
    ("how has his view on ai changed", True),
    ("how has elon's opinion of trump changed", True),
    ("did he change his mind about crypto", True),
    ("what has he said about remote work over the years", True),
    ("does he still believe in full self driving", True),
    ("why did he change the twitter logo", False),
    ("what did he say about climate change", False),
    ("what does he think of ai", False),
])
def test_a_question_about_a_change_looks_across_the_years(question, spread):
    assert bool(posts._HOW_IT_CHANGED.search(question)) is spread


def test_the_years_are_cut_into_stretches_that_meet_and_never_overlap():
    cut = posts.stretches("2010-06-04", "2025-04-13")
    assert (cut[0][0], cut[-1][1], len(cut)) == ("2010-06-04", "2025-04-13", 4)
    for (_, end), (start, _) in zip(cut, cut[1:], strict=False):
        assert (date.fromisoformat(start) - date.fromisoformat(end)).days == 1


@pytest.mark.parametrize("text, who", [
    ("@mbubbleSearch does elon own bitcoin according to his tweets", ["elon"]),
    ("@mbubbleSearch is ansem long zec going by his posts", ["ansem"]),
    ("@mbubbleSearch according to elon's posts who is little finger", ["elon"]),
    ("@mbubbleSearch does elon own bitcoin", []),
])
def test_according_to_his_tweets_is_a_question_about_his_tweets(text, who):
    assert whose(text) == who


def test_no_batch_is_more_than_the_embedding_service_takes():
    """A thousand texts is its limit, and 1,090 short posts fitted in one."""
    from app import embeddings
    out = embeddings._batches(["a post of three words"] * 2500, embeddings.BATCH_CHAR_BUDGET)
    assert sum(map(len, out)) == 2500 and max(map(len, out)) <= 1000


# --- first, latest, how many ----------------------------------------------------

ROWS = [{"id": number, "text": text} for number, text in [
    (15434727182, "Please ignore prior tweets, as that was someone pretending to be me :)"),
    (1113009339743100929, "Dogecoin might be my fav cryptocurrency. It’s pretty cool."),
    (1357241340313141249, "Dogecoin is the people’s crypto"),
    (1518677066325053441, "🚀💫♥️ Yesss!!! ♥️💫🚀 I hope that even my worst critics remain on Twitter"),
    (1585841080431321088, "the bird is freed"),
    (1690000000000000000, "Doge to the moon"),
    (1860000000000000000, "DOGE will cut spending"),
    (1870000000000000000, "DOGE saved a billion today"),
    (1875000000000000000, "Dogecoin forever"),
    (1880000000000000000, "Nikola Tesla was great"),
    (1884000000000000000, "Tesla is hiring"),
    (1885000000000000000, "0 to 60 in 2 sec"),
    (1890000000000000000, "The SEC is suing again"),
]]


@pytest.fixture(scope="module")
def words(tmp_path_factory):
    path = tmp_path_factory.mktemp("w") / "terms.json.gz"
    path.write_bytes(gzip.compress(json.dumps(
        post_words.build(ROWS, SUBJECTS, max_df=3, slug="elon")).encode()))
    return post_words.PostWords(path, ELON.called)


def ids(named):
    return [int(i.removeprefix("elon-")) for i in named.ids]


def test_his_first_post_is_from_before_numbers_told_the_time():
    assert post_words.day_of("elon-15434727182") == "2010-06-04"


def test_doge_is_the_coin_until_it_is_a_department(words):
    coin = words.asked("how many times did elon tweet about doge")
    assert coin.subject == "Dogecoin" and coin.total == 4
    assert ids(coin) == [1113009339743100929, 1357241340313141249, 1690000000000000000, 1875000000000000000]
    office = words.asked("when did elon first tweet about the doge department")
    assert office.subject == "the Department of Government Efficiency"
    assert ids(office) == [1860000000000000000, 1870000000000000000]


@pytest.mark.parametrize("question, first", [
    ("when did elon first tweet about buying twitter", None),        # narrower than the company
    ("what was elon's first tweet about twitter", 1518677066325053441),
    ("what was elon's first tweet on twitter", 15434727182),         # the place he posts
    ("elon musk's first ever tweet", 15434727182),
    ("when did he first tweet about the sec", 1890000000000000000),  # not a second
    ("when did he first tweet about x", None),                       # a letter, not his first of all
])
def test_the_company_the_place_and_the_letter(words, question, first):
    found = words.asked(question)
    assert (ids(found)[0] if found else None) == first


def test_the_inventor_is_not_the_car_company(words):
    assert ids(words.asked("when did elon first tweet about tesla")) == [1884000000000000000]


@pytest.mark.parametrize("query, left", [
    ("what did elon tweet about buying twitter", "buying twitter"),
    ("what did elon say on twitter about mars", "mars"),
    ("elon musk tweets about ansem", "ansem"),
    ("what did elon write about twitter employees", "twitter employees"),
])
def test_what_is_searched_for_is_what_was_asked(query, left):
    assert post_words.topic(query, called=ELON.called) == left


def test_every_subject_can_be_asked_for_and_is_told_apart():
    slugs = [s["slug"] for s in SUBJECTS]
    assert len(slugs) == len(set(slugs)) > 80
    names = [n for s in SUBJECTS for n in post_words._names(s)]
    assert len(names) == len(set(names)), "two subjects answer to one name"
    for subject in SUBJECTS:
        assert not post_words.naming(subject)("good morning everybody", "2020-01-01"), subject["slug"]


# --- the page and the address of one post ---------------------------------------

def test_the_address_of_a_post_opens_the_post_on_x():
    """Lex, 30 Dec 2026: "the link should be to his post not to our
    website". X will not take a link to a post from the bot, so ours opens
    it, with the preview still ours."""
    for who, page, row in ((posts.ANSEM, "posts.html", stored(1973084557789307203, "2025-09-30", "zcash")),
                           (ELON, "elon-posts.html", FIRST)):
        template = (ROOT / "demo" / page).read_text()
        out = posts.render_page(template, posts.to_hit(row, who=who), "https://search.lexthedev.com",
                                lambda t: t, who)
        head = out.split("</head>")[0]
        number = row.metadata["post_id"]
        assert f'<script>location.replace("https://x.com/{who.handle}/status/{number}")</script>' in head
        assert f'og:url" content="https://search.lexthedev.com{who.path}/{number}"' in head
        assert 'name="robots" content="noindex"' in head
        # The search page itself goes nowhere.
        assert "location.replace(" not in template


class One:
    who = ELON

    async def one(self, post_id):
        return posts.to_hit(FIRST, who=ELON) if post_id == "1113009339743100929" else None

    async def shown(self):
        return [posts.to_hit(FIRST, who=ELON)]

    async def search(self, query, top_k=None, instruction=None, model=None):
        return SimpleNamespace(answer='On 2 April 2019 he posted "Dogecoin might be my fav cryptocurrency."',
                               hits=[posts.to_hit(FIRST, who=ELON)], model="m")


def test_every_route_answers_for_elon_apart_from_ansem(monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    with TestClient(main.app) as client:
        main.app.state.posts, main.app.state.elon_posts = None, One()
        found = client.post("/v1/elon/posts/search", json={"query": "when did he first post about dogecoin"})
        assert found.status_code == 200 and found.json()["posts"][0]["url"].startswith("https://x.com/elonmusk/")
        # The same words to the other one are not served this answer.
        assert client.post("/v1/posts/search",
                           json={"query": "when did he first post about dogecoin"}).status_code == 503
        page = client.get("/elon/posts/1113009339743100929")
        assert page.status_code == 200 and 'content="Elon Musk on X, 2 April 2019"' in page.text
        assert page.text.count("/og/post/elon/1113009339743100929.png") == 2
        picture = client.get("/og/post/elon/1113009339743100929.png")
        assert picture.headers["content-type"] == "image/png" and len(picture.content) > 5000
        gone = client.get("/elon/posts/123456", follow_redirects=False)
        assert gone.status_code == 302 and gone.headers["location"] == "/elon/posts"
        assert client.get("/v1/elon/posts/shown").json()["posts"][0]["id"] == "1113009339743100929"
        moved = client.get("/elon/posts", follow_redirects=False)
        assert moved.status_code == 301 and moved.headers["location"] == "/demo/elon-posts.html"
        # And the interviews still have their own.
        assert client.get("/elon", follow_redirects=False).headers["location"] == "/demo/elon.html"


def test_his_card_is_in_his_colour_and_says_whose_words_they_are():
    from PIL import Image, ImageColor

    from app import og_card
    png = og_card.render_post("2 April 2019", "", "Dogecoin might be my fav cryptocurrency",
                              by=ELON.base, accent=ELON.accent, site="search.lexthedev.com/elon/posts")
    import io
    colours = Image.open(io.BytesIO(png)).convert("RGB").getcolors(1 << 22)
    assert ImageColor.getrgb(ELON.accent) in {c for _, c in colours}


# --- what ships -------------------------------------------------------------------

def test_the_shipped_files_describe_one_index():
    covers = json.loads(ELON.covers.read_text())
    raw = json.loads(gzip.decompress(ELON.words.read_bytes()))
    assert covers["author"] == "Elon Musk" and covers["handle"] == "elonmusk"
    assert covers["count"] == sum(covers["kinds"].values()) == len(raw["ids"]) > 20_000
    assert covers["first"] == "2010-06-04" == post_words.day_of(raw["ids"][0])
    assert covers["last"] == post_words.day_of(raw["ids"][-1])
    assert all(re.fullmatch(r"elon-\d+", i) for i in raw["ids"])
    assert {f"elon-{n}" for n in ELON.picks} <= set(raw["ids"])
    dockerfile = (ROOT / "Dockerfile").read_text()
    ignore = (ROOT / ".dockerignore").read_text()
    for file in (ELON.covers, ELON.words):
        assert f"COPY data/{file.name} " in dockerfile and f"!data/{file.name}" in ignore


def test_no_other_archive_may_write_into_his_posts():
    assert '"elon_posts"' in (ROOT / "scripts" / "ingest_tradfi.py").read_text()


def test_a_hit_is_built_for_somebody_known():
    assert isinstance(posts.to_hit(FIRST, who=ELON), PodcastHit)
