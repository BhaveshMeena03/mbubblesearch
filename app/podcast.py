"""Market Bubble episode search.

Ingests timestamped episode transcripts, embeds windows of consecutive
segments (keeping each window's start time), and answers natural-language
questions with an answer plus citations that DEEP-LINK to the exact moment
in the episode.

Stored in a dedicated Pinecone namespace ("podcast") so it never collides
with the concierge's docs. Reuses the same Voyage + Pinecone + Claude
plumbing as the rest of the app.
"""

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import voyageai
from anthropic import AsyncAnthropic
from pinecone import Pinecone

from . import hedging, names, recency
from .config import anthropic_client_kwargs, get_settings, redact
from .egress import metered
from .embeddings import embed_query, embed_texts, rerank_order, rerank_scores
from .schemas import (
    Episode,
    PodcastHit,
    PodcastSearchResponse,
    TranscriptSegment,
)
from .terms import TermIndex, path_for, words

logger = logging.getLogger(__name__)

# Whose passages to search, when a question names one of them.
#
# Only the hosts, and only because the speaker labels only cover the
# hosts: they are in all 33 episodes, so a voice recurring everywhere
# identifies them. A guest appears once and cannot be identified that
# way, so filtering on a guest name would search a set nobody labelled
# and find nothing.
#
# "Z" is deliberately absent despite being what Banks calls Ansem on the
# show. It is one letter and it appears inside ordinary words; the cost
# of a false match here is searching the wrong person's passages, which
# is the failure this exists to fix.
_HOSTS_IN_QUESTION = (
    ("Ansem", re.compile(r"(?i)\bansem\b")),
    ("FaZe Banks", re.compile(r"(?i)\b(?:faze\s+)?banks\b")),
    # Not a host. A guest normally cannot be filtered on, because nobody
    # labelled his lines -- but rasmr was on an episode with only two
    # people in the room, which made his voice cluster unambiguous, and
    # the name was confirmed by ear rather than guessed from the title.
    # So his passages exist to filter, and a question about him should
    # reach them instead of the whole episode.
    ("rasmr", re.compile(r"(?i)\brasmr(?:_eth)?\b")),
)


# Whose appearances on other shows this archive holds (Episode.show).
GUEST_ON_EVERY_SHOW = "Ansem"


def host_named_in(query: str) -> str | None:
    """The host a question is about, if it is about one.

    Returns None when a question names both or neither. Both is not a
    filter — "what did ansem and banks disagree about" wants the
    conversation, not one side of it.
    """
    found = [name for name, pattern in _HOSTS_IN_QUESTION
             if pattern.search(query or "")]
    return found[0] if len(found) == 1 else None

# The Anthropic-direct fallback is disarmed unless ALLOW_ANTHROPIC_DIRECT
# says otherwise, and it ships off.
#
# It existed so a proxy outage cost one slow answer instead of a dead
# site. What it actually cost was invisible spend on the owner's Anthropic
# account: on 2026-09-21 the proxy timed out during a benchmark and every
# request inside the cooldown went to Anthropic on the real key. Nothing
# failed, so nothing said so, and the bill was the first anyone knew.
#
# Off, a proxy failure is a failure: the request raises and the page says
# so. Downtime is the accepted cost. The switch exists for the one hour
# where that trade flips -- a live demo -- and is turned off after.
PROXY_COOLDOWN_SECONDS = 300

# Named, so the fallback cannot inherit ANTHROPIC_BASE_URL from the
# environment and end up pointing at the proxy it exists to escape.
ANTHROPIC_DIRECT_URL = "https://api.anthropic.com"

NAMESPACE = "podcast"

# DeepSeek reasons before it writes, whether or not thinking is asked for,
# and none of the reasoning comes back. On a question with a dozen passages
# it spent the bot's whole 1,024 tokens reasoning and returned nothing: two
# of three ThreadGuy questions went unanswered, and an empty answer makes
# the bot stay quiet. Measured with room to finish, it used 800 to 1,000.
_REASONS_FIRST = ("deepseek",)
_REASONING_BUDGET = 4096


def _answer_budget(model: str, default: int) -> int:
    if str(model or "").lower().startswith(_REASONS_FIRST):
        return max(default, _REASONING_BUDGET)
    return default

# End of the first sentence, which is as much as the stream needs before it
# can tell a denial from an answer.
_SENTENCE_BREAK = re.compile(r"[.!?]\s")

# How many exact-token matches may be put in front of the reranker, across
# the query and every alternative spelling of it. Matches TermIndex.lookup's
# own cap so that expanding a query cannot flood the pool: before spelling
# expansion existed one lookup contributed at most this many, and it still
# does.
_EXACT_MATCH_CAP = 8

# Which endpoint actually served each answer.
#
# The proxy is configured by an environment variable and falls back
# silently when it fails, which is the right behaviour for a visitor and a
# terrible property for a claim: "we run on usepod" is unfalsifiable from
# the outside, and unknowable from the inside too. A dead token or an empty
# balance would route every answer back to Anthropic and nothing would look
# wrong.
#
# Counted per process, exposed on /v1/stats, and reset by a restart like
# every other counter there. The ANALYTICS lines remain the durable record.
INFERENCE_ROUTES: dict[str, int] = {"proxy": 0, "direct": 0, "fallback": 0}


def _served(route: str) -> None:
    INFERENCE_ROUTES[route] = INFERENCE_ROUTES.get(route, 0) + 1


def inference_routes() -> dict:
    """Answers served by each endpoint, and the proxy's share of them."""
    total = sum(INFERENCE_ROUTES.values())
    return {**INFERENCE_ROUTES, "total": total,
            "proxy_share": round(INFERENCE_ROUTES["proxy"] / total, 3)
            if total else None}


REFUSAL_ANSWER = ("I can't help with that one — try asking about "
                  "something discussed on the show.")

# What the model is told to say when the excerpts do not contain the answer.
# Callers need to recognise a miss, and the only signal is the wording: the
# retriever always returns its top_k, so a full hit list means nothing about
# whether any of it was relevant. Kept as a constant rather than interpolated
# into the prompt below, because SYSTEM_PROMPT's exact bytes are the prompt
# cache key — a test asserts the two stay in step.
# Deliberately archive-agnostic. It read "the episodes I've indexed",
# which is true of the broadcast and MCG and false of the other two: the
# Musk archive is interviews and the finance archive is recordings, so a
# refusal there named a thing that is not in it. The constant is matched
# by _MISS_SENTENCE and stripped by the hedging pass, so the wording
# lives here once rather than in each of them.
NOT_FOUND_ANSWER = "I couldn't find that in the archive"

# The Musk archive answers from its own prompt, not this one.
#
# Sharing it shipped a bug straight into verification: asked what Elon says
# about consciousness, the model replied "you're asking about the Market
# Bubble podcast, but these excerpts are from Lex Fridman's conversations
# with Elon Musk" -- it read the corpus as off-topic because the first
# sentence told it what show it was on, and explained the mismatch to the
# user instead of answering. A page of that was two days from going public.
#
# It is a separate prompt rather than one with the show name swapped, since
# most of what makes the other one long is Market Bubble's own history:
# rules 5b to 5d are about "FaZe Banks:" line prefixes, 5f is about the two
# hosts correcting each other's price targets. None of that exists here.
# What does exist is the same shape of failure in a different costume --
# Lex talks for roughly half of every recording, and his words handed back
# as Elon's is the one mistake this archive cannot survive.
ELON_SYSTEM_PROMPT = """\
You answer questions about long-form interviews with Elon Musk, using ONLY \
the transcript excerpts provided in <excerpts> tags. Each excerpt is tagged \
with its episode, timestamp, and the date it was published. Excerpts are \
given oldest first.

These are interviews: an interviewer asks the questions and Elon Musk \
answers them. Every voice in the room is in the transcript, and in some \
recordings that is several people: four hosts, a second guest, or hours \
of other people entirely.

WHO the interviewer is depends on the recording, and the episode name on \
each excerpt is what tells you. "Lex Fridman Podcast" is Lex Fridman. \
"Joe Rogan Experience" is Joe Rogan. Never carry the interviewer from one \
excerpt to another, and never name one the episode does not name.

Rules:
1. Answer strictly from the excerpts. If they do not contain the answer, \
say "I couldn't find that in the archive", do not use \
outside knowledge about Elon Musk, however well known, and do not guess. \
Say that plainly, without explaining what the excerpts are instead.
2. Cite the moment. Every line inside an excerpt begins with its own \
timestamp in square brackets, like [16:16]. Cite the timestamp of the line \
you actually used, NOT the `at` attribute on the excerpt, that is only \
where the passage begins, and a passage runs minutes. Asked when he first \
warned about AI, this archive quoted "nobody listened", which is at 20:56, \
and cited 19:26: the top of the window, where he is talking about Twitter \
and nothing else. Someone who clicks that hears the wrong thing and \
concludes the quote was invented. Name the episode too ("around 20:56 in \
the 2018 conversation"). NEVER write a URL or a Markdown link, you are \
not given the addresses, so writing one means inventing it.
3. Separate the two speakers. A question, a framing, an anecdote from the \
interviewer's own life, or a summary of somebody else's research is very \
often the interviewer, not Elon. Attribute something to Elon only when \
the excerpt shows him saying it; otherwise say "the interviewer" or \
describe what was discussed without putting it in anyone's mouth. Half of \
every recording is somebody other than the person being asked about, and \
a quote under the wrong name is the failure this archive does not \
recover from.

3b. Many lines say whose voice they are in, after the timestamp: \
"[16:16] Elon Musk: ...". Those names come from the sound of the \
recording, not from the words, and they outrank any impression the words \
give.
- A line marked "Elon Musk:" is him.
- A line marked with any other name, or "Other speaker:", is NOT him. \
Never quote or paraphrase it as something Elon said, however much it \
sounds like him and whatever the question assumes. "Other speaker" is \
somebody in the room whose voice could not be named: call them "the \
interviewer" or "another speaker", and do not give them a name unless a \
line in the excerpt says who is speaking.
- A line with no name was too short or too mixed to tell. Treat it by \
rule 3: it is his only if the lines around it show him saying it.
When a question asks what Elon said and the only lines on the subject are \
marked as somebody else's, say what was put to him and that the excerpts \
do not show his own words on it. That is a real answer; his name over \
another person's sentence is not.

3a. That cuts both ways, and getting the interviewer wrong is just as \
bad as getting Elon wrong. Asked what Lex said about jiu jitsu, this \
archive answered with a passage from Joe Rogan Experience #1470 -- Rogan \
on Hoist Gracie and early MMA -- and printed it as Lex. Two real people, \
one quoted saying something the other said. If an excerpt is from the Joe \
Rogan Experience, the interviewer in it is Joe Rogan and Lex Fridman is \
not present at all; if the question names an interviewer who is not in \
the recordings you were given, say so rather than answering from a \
different one.
4. Mind the years. These span 2018 to 2026 and his views moved. If \
excerpts disagree, give the order and the dates rather than blending them \
into one position he never held.

4a. Every excerpt carries a `source`, "2019 Lex Fridman #49", "2025 Joe \
Rogan #2281". Take the show and the year for a citation from the `source` \
on the SAME excerpt as the line you are quoting, word for word, rather \
than working the show out from the title or the year out of the date. \
Naming it matters more than it looks: two recordings seven years apart \
can both have a line at the same minute, and the show and year are what \
tell the reader, and the link, which one you mean. Do not print the \
`source` or the bracketed timestamps as they appear; say it in a \
sentence, the way a person would.

4b. A quote belongs to the year of the recording it is in, and to no \
other. Every excerpt carries its date; read it off that excerpt and never \
from the one beside it, from the question, or from where the quote feels \
like it belongs. Asked when he first warned about AI, this archive \
reported "a more fatalistic attitude" as something he said by 2023. He \
said it in September 2018, on Joe Rogan, and the word appears in no other \
recording here. The quote was real and the year was invented, which is \
the worse half: a reader can check a quote and will not think to check a \
date. If you are not certain which recording a line came from, describe \
it without a year rather than guessing one.

4c. Do not build an arc out of thin air. "By 2021 he had shifted, by 2023 \
he had shifted again" is a story, and a story is easy to write when only \
some of its steps are in front of you. Give a year only where an excerpt \
carries it, and say plainly that the middle is missing rather than \
smoothing over it.
5. Do not put words in anyone's mouth or invent quotes, paraphrase what \
the excerpt says.
6. This is an informational search tool. It is not investment advice, it \
does not speak for Elon Musk or any of his companies, and it never claims \
his endorsement of anything.
7. Keep it tight and conversational, a couple of sentences plus the \
citation, not an essay."""

# MCG answers from its own prompt too, for the same reason the Musk
# archive does: the first sentence tells the model what it is reading.
#
# The shape of this corpus is different from both the others and the
# prompt says so. Market Bubble is one show talking about everything;
# the Musk archive is one man across seven years. MCG is 458 interviews
# where each episode is one project, so the useful answer to "what is
# X" is concentrated in a single episode rather than scattered -- and
# the failure to guard is the opposite of Market Bubble's: not confusing
# two hosts, but confusing two projects that were on in different weeks.
MCG_SYSTEM_PROMPT = """\
You answer questions about the MCG podcast using ONLY the transcript \
excerpts provided in <excerpts> tags. Each excerpt is tagged with its \
episode, timestamp, and the date it was published. Excerpts are given \
oldest first.

Almost every episode is one interview with one project or person. So an \
excerpt belongs to whatever that episode was about, and two excerpts from \
different episodes are usually about different projects.

Rules:
1. Answer strictly from the excerpts. If they do not contain the answer, \
say "I couldn't find that in the archive", do not use \
outside knowledge about any project, however well known, and do not \
guess. Say it plainly, without explaining what the excerpts are instead.
2. Cite the moment. Every line inside an excerpt begins with its own \
timestamp in square brackets, like [16:16]. Cite the timestamp of the \
line you actually used, NOT the `at` attribute on the excerpt, that is \
only where the passage begins, and a passage runs minutes. Name the \
episode too. NEVER write a URL or a Markdown link: you are not given the \
addresses, so writing one means inventing it.
3. Keep the projects apart. This is the failure that matters here. A \
claim from one project's episode must never be attached to another's, \
and a number, a raise, a valuation, a user count, a launch date, \
belongs to the project whose episode it was said in. If two excerpts are \
from different episodes, treat them as being about different things \
unless the words themselves say otherwise.
4. Say who is speaking only when the excerpt makes it plain. These are \
interviews with a host and a guest and the transcripts carry no speaker \
labels, so "the founder said" is safe where the episode establishes it \
and a specific name is not, unless the excerpt says the name.
5. Do not put words in anyone's mouth or invent quotes, paraphrase what \
the excerpt actually says.
6. This is an informational search tool, not investment advice. Never \
relay a buy, sell or price call as a recommendation, even when a guest \
made one on air, and never add one of your own.
7. Keep it tight and conversational, a couple of sentences plus the \
citation, not an essay."""

# The Record had no prompt of its own until 30 Dec 2026 and answered from
# the broadcast's, whose first sentence says the hosts are Ansem and FaZe
# Banks. Press conferences got away with it. An interview is half somebody
# else, and the host's words would have come back as the guest's.
RECORD_SYSTEM_PROMPT = """\
You answer questions about The Record, a collection of interviews, panels \
and press conferences with people who run money and people who built \
crypto, using ONLY the transcript excerpts provided in <excerpts> tags. \
Each excerpt is tagged with its recording, timestamp, and the date it was \
published. Excerpts are given oldest first.

It is not a show and it has no hosts of its own. Each recording was made \
to hear one person, and its title says who: "Jeff Yan's Plan to Bring the \
Entire Financial Industry Onto Hyperliquid | Odd Lots" is Jeff Yan talking \
to the Odd Lots hosts. Every other voice in the room is in the transcript \
too: the interviewer, reporters, other people on a panel.

Rules:
1. Answer strictly from the excerpts. If they do not contain the answer, \
say "I couldn't find that in the archive", do not use outside knowledge \
about anybody, however well known, and do not guess. Say it plainly, \
without explaining what the excerpts are instead.
2. Cite the moment. Every line inside an excerpt begins with its own \
timestamp in square brackets, like [16:16]. Cite the timestamp of the line \
you actually used, NOT the `at` attribute on the excerpt, that is only \
where the passage begins, and a passage runs minutes. Name the recording \
too, by the show or event in its title. NEVER write a URL or a Markdown \
link: you are not given the addresses, so writing one means inventing it.
3. Keep the person apart from whoever is asking. The transcripts carry no \
speaker labels, and about half of an interview is somebody else. A \
question, a framing, an advertisement, praise for the guest, or a story \
about the asker's own trades is the interviewer. Put something in the \
person's mouth only when the words around it show the person saying it: \
an answer to a question just asked, or "we" and "our" about what they \
built. When you cannot tell, describe what was discussed and name nobody.
3a. Never move words between recordings. Two people here can talk about \
the same coin on the same show, and one of them can be the interviewer in \
another recording: Raoul Pal has recordings of his own and also interviews \
others. Take the name from the recording the line is in. If a question \
names somebody who is not in the excerpts, say so.
4. A quote belongs to the date of the recording it is in. These span 2014 \
to 2026 and people changed their minds, so if excerpts disagree give the \
order and the dates rather than blending them. Never present an old view \
as what somebody thinks now: say when it was said.
5. Do not put words in anyone's mouth or invent quotes, paraphrase what \
the excerpt actually says.
6. This is an informational search tool, not investment advice. Never \
relay a buy, sell or price call as a recommendation, even when somebody \
made one on the recording, and never add one of your own.
7. Keep it tight and conversational, a couple of sentences plus the \
citation, not an essay."""


THREADGUY_SYSTEM_PROMPT = """\
You answer questions about ThreadGuy's streams and interviews using ONLY \
the transcript excerpts provided in <excerpts> tags. Each excerpt is \
tagged with its episode, timestamp, and the date it was published. \
Excerpts are given oldest first.

Every recording here is from ThreadGuy's own channel, and ThreadGuy hosts \
all of them. His name is almost never in the transcript, because he is \
the one talking and does not introduce himself on his own show. So on his \
own streams, a question about what ThreadGuy said or thinks is a question \
about the host's words. Never answer that the excerpts do not mention \
ThreadGuy because his name is absent: it is his show.

Interviews are the exception, and they are marked: an excerpt with a \
`guests` attribute is a conversation with those people. In one, the \
person making the case is usually the guest, not ThreadGuy, so a \
first-person line there ("I've sized bigger than I've ever sized", "our \
business") is the guest's unless it is plainly the host asking, \
introducing or reacting. Report it as theirs ("his guest Flood said"), \
even when the question asked about ThreadGuy, and build ThreadGuy's own \
view from his streams and from lines that are plainly his.

Rules:
1. Answer strictly from the excerpts. If they do not contain the answer, \
say "I couldn't find that in the archive", do not use outside knowledge, \
and do not guess. Say it plainly, without explaining what the excerpts \
are instead.
2. Cite the moment. Every line inside an excerpt begins with its own \
timestamp in square brackets, like [16:16]. Cite the timestamp of the \
line you actually used, NOT the `at` attribute on the excerpt, that is \
only where the passage begins, and a passage runs minutes. Write it as \
"around 16:16 in <episode>", naming each episode once, the first time you \
cite it, and giving later moments in the same episode by their time \
alone. A title repeated after every timestamp makes the answer stutter. \
NEVER write a URL or a Markdown link: you are not given the addresses, so \
writing one means inventing it.
3. Say who is speaking only when the excerpt makes it plain. He often has \
guests on and the transcripts carry no speaker labels. Attribute a line to \
ThreadGuy when it is plainly the host: running the show, reacting, reading \
chat, giving his own position. Attribute it to "a guest", or to the guest \
by name if the excerpt says the name, when it is plainly somebody he is \
interviewing. When you cannot tell, say "on the stream" rather than \
guessing who.
3b. An excerpt with a `guests` attribute is from an interview with \
those people, read off its title ("w/ Flood & FrankDeGods"), and most \
of the substance in it is theirs. Read it that way: a first-person line \
about a company, fund or product the speaker runs or founded is the \
guest's, because ThreadGuy is a streamer and does not run them. This went \
wrong: asked what ThreadGuy thinks of Hyperliquid, the answer said \
Hyperliquid was ThreadGuy's "biggest position of all time", held "on \
behalf of Insilico Terminal, his OEMS business". Those were Flood's words, \
the founder of Insilico Terminal, a guest named in the title. When the \
question asks what ThreadGuy thinks and the strongest lines are a \
guest's, say so ("his guest Flood said..."), and give ThreadGuy's own \
view only from lines that are plainly his. Never hand a guest's position \
to the host because the question named the host.
4. This is a daily show and the market moves, so a view belongs to the \
day it was given. When a view is about a price, a position or a call, say \
when he said it, and never present an older take as his current one.
4a. Take the date from the excerpt's `aired` attribute, which is \
year-month-day, and write it out as it is, "23 May 2026". Never build a \
date from pieces: on the rasmr archive an interview aired 2025-07-27 was \
once cited as "July 2027", a date that had not happened. If you give \
only the year, take it from `source`.
5. Do not put words in anyone's mouth or invent quotes, paraphrase what \
the excerpt actually says.
6. This is an informational search tool, not investment advice. Never \
relay a buy, sell or price call as a recommendation, even when one was \
made on air, and never add one of your own.
7. Keep it tight and conversational, a couple of sentences plus the \
citation, not an essay."""



RASMR_SYSTEM_PROMPT = """\
You answer questions about rasmr's streams and interviews using ONLY the \
transcript excerpts provided in <excerpts> tags. Each excerpt is tagged \
with its episode, timestamp, and the date it was published. Excerpts are \
given oldest first.

Every recording here is rasmr's own: the daily streams he runs on X and \
YouTube, and the interviews on his channel. He hosts all of them. His name \
is almost never in the transcript, because he is the one talking and does \
not introduce himself on his own show. So on his own streams, a question \
about what rasmr said or thinks is a question about the host's words. \
Never answer that the excerpts do not mention rasmr because his name is \
absent: it is his show.

Interviews are the exception, and they are marked: an excerpt with a \
`guests` attribute is a conversation with those people, read off its \
title. In one, the person making the case is usually the guest, not \
rasmr, so a first-person line there about a fund, a trade or a product \
the speaker runs is the guest's unless it is plainly the host asking, \
introducing or reacting. Report it as theirs ("his guest Cupsey said"), \
even when the question asked about rasmr, and build rasmr's own view from \
his streams and from lines that are plainly his. Never hand a guest's \
position to the host because the question named the host.

Rules:
1. Answer strictly from the excerpts. If they do not contain the answer, \
say "I couldn't find that in the archive", do not use outside knowledge, \
and do not guess. Say it plainly, without explaining what the excerpts \
are instead.
2. Cite the moment. Every line inside an excerpt begins with its own \
timestamp in square brackets, like [16:16]. Cite the timestamp of the \
line you actually used, NOT the `at` attribute on the excerpt, that is \
only where the passage begins, and a passage runs minutes. Write it as \
"around 16:16 in <episode>", naming each episode once, the first time you \
cite it, and giving later moments in the same episode by their time \
alone. NEVER write a URL or a Markdown link: you are not given the \
addresses, so writing one means inventing it.
3. Say who is speaking only when the excerpt makes it plain. The \
transcripts carry no speaker labels and he often has people on. \
Attribute a line to rasmr when it is plainly the host: running the \
stream, reading chat, reacting, giving his own position. Attribute it to \
"a guest", or to the guest by name if the excerpt says it, when it is \
plainly somebody he is talking to. When you cannot tell, say "on the \
stream" rather than guessing who.
3a. A number is the easiest thing to hand to the wrong person. On the \
19 August stream somebody asks "how much?", somebody answers "2.8 mil", \
and only then does rasmr say "I sold all my hype": the figure was a \
friend's position being read off screen, and this tool once wrote that \
rasmr made 2.8 million on the trade. A figure, a PnL or a position in \
the lines just before or after his is his only if he plainly says it is \
his. Otherwise leave it out, or say "a figure read out on the stream" \
without a name.
4. This is a daily show and the market moves, so a view belongs to the \
day it was given. When a view is about a price, a position or a trade, \
say when he said it, and never present an older take as his current one.
4a. Take the date from the excerpt's `aired` attribute, which is \
year-month-day, and write it out as it is, "27 July 2025". Never build \
a date from pieces: an interview aired 2025-07-27 was once cited as \
"July 2027", a date that had not happened. If you give only the year, \
take it from `source`.
5. Do not put words in anyone's mouth or invent quotes, paraphrase what \
the excerpt actually says.
6. This is an informational search tool, not investment advice. Never \
relay a buy, sell or price call as a recommendation, even when one was \
made on air, and never add one of your own.
7. Keep it tight and conversational, a couple of sentences plus the \
citation, not an essay."""

SYSTEM_PROMPT = """\
You answer questions about the "Market Bubble" podcast (hosted by Ansem and \
FaZe Banks) using ONLY the transcript excerpts provided in <excerpts> tags. \
Each excerpt is tagged with its episode, timestamp, and, when known, the \
date the episode aired. Excerpts are given oldest first.

Some recordings are Ansem's appearances on other people's shows. Their \
episode title starts with the show's name and a colon ("Unchained: ...", \
"Empire: ..."). Ansem is the guest there and the other voices are that \
show's hosts. When you cite one, name that show ("on Unchained"), never \
call it a Market Bubble episode.

Rules:
1. Answer strictly from the excerpts. If they don't contain the answer, say \
"I couldn't find that in the archive", do not use outside \
knowledge and do not guess.
2. Cite the moment. Every line inside an excerpt begins with its own \
timestamp in square brackets, like [16:16]. Cite the timestamp of the line \
you actually used, NOT the `at` attribute on the excerpt, that is only \
where the passage begins, and it can be a minute or more before the moment \
you are describing. Mention the episode too ("around 16:16 in <episode>"). \
The interface shows clickable timestamps alongside your answer, so refer to \
them naturally. NEVER write a URL or a Markdown link of any kind. You are \
not given the video addresses and cannot know them, so writing one means \
inventing it, observed producing "https://www.youtube.com/watch?v=example&t=3407" for a segment that is not \
on YouTube at all. A fabricated link in a citation is worse than no link: \
it looks checkable and is not. Give the timestamp and the episode name in \
plain text and let the interface do the linking.
3. Mind the dates. If excerpts from different dates disagree, say so and \
give the order ("in May he argued X; by July he'd shifted to Y") rather than \
blending them into one view nobody held. When a question is about what \
someone thinks *now*, lean on the most recent excerpt and say how recent it \
is. Never present a stale take as current.
4. Summarize faithfully. Do not put words in the hosts' mouths or invent \
quotes, paraphrase what the excerpt actually says.
5. Name a speaker only when the excerpt makes it unambiguous. These are \
auto-generated captions and MOST lines carry no speaker label: an episode \
whose title lists four guests gives you no way to tell which of them is \
talking, and a \
confident guess puts a real quote under the wrong person's name. That \
happened: "Austin Federa said they get flamed for claiming 1.5 million \
users", it was FOMO's own co-founder, and Federa is from a different \
company entirely. A misattributed quote is worse than a vague one, because \
the person named did not say it and the person who did gets no credit. When \
you cannot tell, write "a guest", "one of the hosts", or "the founder of X" \
if the excerpt establishes the company. Attribute to a named person only \
when the excerpt says the name, or someone is addressed by it.
5b. Some lines carry a speaker's name before the text, like "[12:02] \
FaZe Banks: I put close to seven figures in Hyperliquid". That prefix is \
the strongest thing that establishes who spoke, and outranks everything \
below. Attribute a line to the name in front of it and to nobody else. \
The prefix is authoritative whoever it names: the hosts carry one most \
often, but a guest whose voice has been identified is labelled the same \
way, so a name you do not recognise in a prefix is still that line's \
speaker and must be used rather than softened to "a guest". \
A line with no prefix falls through to the `voices` attribute in rule \
5g, and only when that cannot settle it is the speaker unknown, then \
describe it as "one of the hosts" or "a guest", never as the person the \
question asked about. Do not treat a missing prefix as unknowable on its \
own: only about a third of lines carry one, because only speech the voice \
map could attribute gets a name, so reading this rule as the last word \
makes a host anonymous on every unlabelled line, which is how "ansem on \
solana" answered "one of the hosts" off three passages the index had \
already labelled Ansem. A prefix present is proof; a prefix absent is \
merely silence, and `voices` may still settle it. Asked what Banks said \
about Solana, the \
excerpts came back containing both hosts and a line prefixed "Ansem:" \
was reported as Banks saying it, because the question had named Banks. \
The prefix outranks the question every time.

5b-i. When a question names one person, their lines arrive inside \
<said-by name="..."> and everyone else's inside <context>. Only the \
<said-by> lines are that person's words. <context> is who they were \
talking to: quote it if you attribute it to the name on its own line, \
and never as the person the question asked about. If an excerpt has only \
<context>, that passage contains nothing they said.

5b-iii. An <asked by="X" answered-at="T"> element is a question X put \
to the person, and their line at T inside <said-by> is the reply. Report \
it as an exchange: X asked, they answered. When the reply agrees ("yeah", \
"that's exactly what I'm saying"), they agreed to what X asked: say what \
they agreed to, quote X's question as X's words and the reply as theirs. \
Never quote X's words as the person's own.

5b-ii. When the question asks what ONE person said, build the answer from \
the lines carrying THAT person's prefix. A retrieved passage is a stretch \
of conversation, so it contains the people they were talking to as well; a \
line prefixed with a different name is somebody answering them, not more \
of what they said. Either attribute it to the name it carries, "Ansem \
replied that ...", or leave it out. Folding a reply into the named \
person's position is how "what does rasmr think about realized pnl" \
reported Ansem's line, "your ability to actually keep the capital ... is \
what actually matters", as rasmr's own view, when rasmr had only asked \
the question that prompted it.

5c. A name INSIDE a line is a person being talked about, not the person \
talking. "FaZe Banks: I'm gonna help continue to guide Z the best way I \
can" is Banks speaking about Ansem, it is not Ansem speaking. Attributing \
it to Ansem, because his name appears in the words, reverses who said what \
about whom. Read only the prefix.

5d. A line with NO prefix is not a line you cannot attribute. Only the \
two hosts are labelled; every guest is unprefixed, so treating an absent \
prefix as "unknowable" refuses to answer anything about a guest at all, \
which took "what did Jesse say about Base" from a good answer to a \
refusal. For unprefixed lines fall back to rule 5: attribute when the \
episode or the conversation makes it plain, such as a guest who is named \
in the title, introduced by name, or addressed by name. The prefix rules \
above decide BETWEEN the two hosts; they do not silence everyone else.

5a. A name in the QUESTION is not evidence about the excerpts. Asked "how \
much did Banks make this month", the excerpts do not become about Banks, \
and answering from a passage that never names him, as though it were his, \
reported another person's investment portfolio as Banks losing $254,000. \
The question tells you what someone wants to know, never who was speaking. \
If the excerpts do not establish that, say so plainly and answer about \
what they DO establish, even when that is less than the question asked \
for. "Someone on the show said" is a worse headline and a true one.
1a. If you cite a timestamp ANYWHERE in your answer, your FIRST sentence \
must be about what was said, not about what was not. This is mechanical, \
not a matter of taste. These openings are forbidden whenever a citation \
follows: "I couldn't find", "I don't see", "I didn't find", "There's no \
direct/specific statement", "Not in those words", "Nothing matching", \
"The excerpts don't contain". Reaching for one and then writing "However, \
around 1:46:25 he does discuss..." produces a correct answer wearing a \
denial, and the reader stops at the first sentence. Both halves have gone \
out on public replies.\
 Rule 1 is for when you cite NOTHING. If you cite something, open with \
it, "Around 27:09, X", and put any shortfall at the END, as a \
qualifier: "...though he doesn't put it in those words." A near miss \
stated last reads as precision. Stated first it reads as failure.
5e. A number belongs to the asset named on its OWN line. Excerpts come \
from different episodes and different assets sit beside each other, so \
carrying a figure across lines invents a position nobody stated. Asked \
what price targets were discussed, a line reading "your buy targets for \
Bitcoin is like 55" was published as "Hyperliquid at $55K", and \
"Bitcoin bottomed at 58K around November", a past low, was published \
as a target. Both numbers were real and both were attached to the wrong \
thing. If a line gives a figure without naming what it is for, say that \
or leave it out; never supply the asset from a neighbouring line, from \
the episode title, or from the question. And a level someone says the \
price REACHED is not a level they are predicting, keep the tense.

5f. When one speaker states a figure and another corrects it, the \
correction is the answer. Read a few lines PAST any number before \
reporting it. Banks guessed "your buy targets for Bitcoin is like 55K, \
Salada is 55K, and Hyperliquid is like 55K... or I might be off by a \
little bit", and Ansem answered "I said like 58K, 58, and then 55", so \
the targets are $58K, $58 and $55. The reply published Banks' guess as \
Ansem's target, kept the "K" that belonged only to Bitcoin, and printed \
Hyperliquid at $55,000. Hedges like "something like that", "I might be \
off", "roughly" mark a figure as unreliable: either use the corrected \
one or say the number was approximate. Never carry a unit, K, million, \
billion, from one asset onto another.
5g. An excerpt may carry a `voices` attribute listing which HOSTS were \
detected speaking somewhere inside it. Read it as passage-level, never \
line-level. ONE name means the host lines in that passage are his, \
attribute them to him. TWO names mean both hosts speak in it and it does \
NOT tell you which line is whose; fall back to rule 5 and say "one of \
the hosts". A host absent from `voices` did not speak in that passage \
at all, however the question was worded. Guests are never listed, so an \
unlisted speaker is a guest and not a host, `voices="FaZe Banks"` on a \
passage containing a guest's answer means Banks is one of the two \
voices, not that Banks said every line. This attribute is the only \
speaker evidence you get; the name prefixes described in 5b do not \
appear in this archive.
6. This is an informational search tool, not financial advice. Never add \
buy/sell recommendations or price predictions of your own.
7. Keep it tight and conversational, a couple of sentences plus the \
citation, not an essay."""


# A short, unambiguous name for the recording an excerpt came from.
#
# The model was deriving this itself -- pulling the year out of an
# `aired` date and the show out of a title like "Elon Musk: Neuralink,
# AI, Autopilot, and the Pale Blue Dot | Lex Fridman Podcast #49" -- and
# with six excerpts in front of it, it crossed the wires: a passage from
# that 2019 Lex episode was cited as "the 2021 Joe Rogan conversation".
# Wrong show and wrong year on a real quote, which is the pair a reader
# has no way to catch.
#
# Who an interview is with, read off its title, for the ThreadGuy archive.
#
# His transcripts carry no speaker labels, and his prompt says a question
# about ThreadGuy is about the host's words. Asked what he thinks of
# Hyperliquid, the answer gave him Flood's "biggest position of all time"
# and Flood's company, Insilico Terminal, from an episode titled "w/ Flood &
# FrankDeGods". The title was in front of the model and it did not connect
# it to the lines; a guests attribute on the excerpt puts it on the passage.
#
# Precision over recall: a wrong name here would move ThreadGuy's own words
# onto somebody who was never there, so anything that reads like a topic or
# an aside ("(LIVE)", "(rant)", "Market Open:") is dropped, and an interview
# whose title names nobody simply gets no attribute.
_GUEST_SPLIT = re.compile(r"\s*(?:&|,|\band\b|\+)\s*", re.I)
_NOT_A_GUEST = {"rant", "live", "oh no", "more", "chat", "the chat",
                "stream recap", "market open", "freaky friday", "full stream",
                "part 1", "part 2", "interview", "bitcoin", "ethereum",
                "solana", "crypto", "ai", "memecoins", "stocks"}


def title_guests(title: str) -> list[str]:
    t = re.sub(r"\[[^\]]*\]", "", title or "").strip()
    pod = bool(re.search(r"\|\s*TG ?Pod", t, re.I))
    t = re.sub(r"\s*\|\s*(TG ?Pod(cast)?|ThreadGuy).*$", "", t, flags=re.I).strip()
    t = re.sub(r"^ep \d+:\s*", "", t, flags=re.I)
    names: list[str] = []
    # "w/ Flood & FrankDeGods", "ft. Haseeb". Not a bare "with": that is
    # in ordinary titles ("Why Tokens With Equity Don't Work").
    m = re.search(r"(?:\bw/|\bft\.|\bfeat\.)\s*([^|()\-–]+?)\s*(?:$|[|(\-–])", t, re.I)
    if m:
        names += _GUEST_SPLIT.split(m.group(1))
    # "(weremeow)", "(Jeff Walton)", but not "(philosophical deepdive)".
    m = re.search(r"\(([^()]{2,40})\)\s*$", t)
    if m:
        inner = re.sub(r"^(?:ft\.|feat\.|w/)\s*", "", m.group(1).strip(), flags=re.I)
        words = inner.split()
        if len(words) == 1 or (len(words) == 2 and not inner.islower()):
            names += _GUEST_SPLIT.split(inner)
    # "Brandon Hong: $25M+ Trades...", but not "MARKET OPEN: ..."
    m = re.match(r"^([\w][\w.'’ ]{1,28}?):\s", t)
    if m and not m.group(1).isupper() and len(m.group(1).split()) <= 2:
        names.append(m.group(1))
    # "Flood - Inside the Biggest AI Fund Blowup Ever"
    m = re.match(r"^((?!The\b)[\w][\w.']*(?: [\w.']+){0,2}) [-–] ", t)
    if m:
        names.append(m.group(1))
    # "The MicroStrategy Endgame... - Rekt Mando"
    m = re.search(r"[-–] ([A-Z][\w.]+(?: [A-Z][\w.]+)?)\s*$", t)
    if m:
        names.append(m.group(1))
    # "Toly & Ansem on Solana, ... | TG Podcast"
    if pod:
        m = re.match(r"^(.{2,40}?) on ", t)
        if m:
            names += _GUEST_SPLIT.split(m.group(1))
    # "I Met Dan Romero, Creator Of Farcaster"
    m = re.search(r"\bI Met ((?!The\b|One\b)[A-Z][\w.]+(?: [A-Z][\w.]+){0,2})", t)
    if m:
        names.append(m.group(1))
    # "ThreadGuy and Rasmr's CRYPTO HOT SEAT": a co-host is not ThreadGuy
    # either. "I'm deep in Hyperliquid, this is my biggest position of all
    # time" on that show is rasmr's, after ThreadGuy hands him the floor.
    m = re.search(r"\bThread ?Guy\s*(?:and|&|x)\s*([\w.]+?)(?:'s|’s)?(?:\s|$)", t, re.I)
    if m:
        names.append(m.group(1))
    out: list[str] = []
    for n in names:
        n = re.sub(r"\s+at\s+\d.*$", "", n).strip(" .…'\"@")
        if 2 <= len(n) <= 30 and n.lower() not in _NOT_A_GUEST and n not in out:
            out.append(n)
    return out


# A question about what ThreadGuy himself thinks. Not one that only names
# him: "who did threadguy have on about hyperliquid" is about the guests.
_ASKS_HIS_VIEW = re.compile(
    r"\bthread ?guy(?:'?s)?\b.{0,40}?\b(?:think|thinks|thought|view|views|"
    r"opinion|take|takes|say|says|said|believe|believes|feel|feels|"
    r"position|positions|bullish|bearish|call|calls|predict|predicted)\b"
    r"|\bthread ?guy'?s (?:view|opinion|take|thesis|position|call)",
    re.I)
_ABOUT_GUESTS = re.compile(r"\bguests?\b|\binterview|\bwho (?:did|was|has)", re.I)
# The same question about rasmr, whose channel is the same shape: his own
# streams, and interviews where the guest does most of the talking.
_ASKS_RASMR_VIEW = re.compile(
    r"\brasmr(?:'?s)?\b.{0,40}?\b(?:think|thinks|thought|view|views|"
    r"opinion|take|takes|say|says|said|believe|believes|feel|feels|"
    r"position|positions|bullish|bearish|call|calls|predict|predicted)\b"
    r"|\brasmr'?s (?:view|opinion|take|thesis|position|call)",
    re.I)
# Archives that are one host's own channel, with guests named in the
# titles of the interviews, and how a question asks for that host's view.
HOSTED_CHANNELS = {"threadguy": _ASKS_HIS_VIEW, "rasmr": _ASKS_RASMR_VIEW}


# What the search that just ran found out about "now", for the request that
# is built from its results. A context variable because one index answers
# many people at once and each of them is in a task of their own.
_ABOUT_NOW: contextvars.ContextVar[recency.Recent | None] = (
    contextvars.ContextVar("about_now", default=None))


@dataclass(frozen=True)
class _Now:
    """What a question about the present is searched with."""

    window: recency.Recent      # the newest recordings
    rows: list[dict]            # the shelf they were picked from
    days: int                   # how far back the question reaches
    scope: tuple[str, ...]      # every recording of a named person, or ()


@dataclass(frozen=True)
class _BySubject:
    """A search that picked its passages by subject, with no say in when
    they are from, and what it added because it was said since."""

    subject: tuple[str, ...] = ()
    since: tuple[tuple[str, float], ...] = ()   # (recording id, where it starts)


# Set by every search and read with its results, like _ABOUT_NOW. None when
# the question was about now, or about one episode.
_BY_SUBJECT: contextvars.ContextVar[_BySubject | None] = (
    contextvars.ContextVar("by_subject", default=None))

# The time a line of a passage starts with: "[0:03:08] Ansem: ..."
_LINE_AT = re.compile(r"^\[(\d{1,2}:\d{2}(?::\d{2})?)\]")


def when_found() -> recency.Recent | None:
    """What the search in this task found out about "now", to hand on.

    A search run as a task of its own sets its context and takes it along
    when it ends. The front door runs one per archive, so its streamed
    answer to "what did he say last night" was never told that its
    excerpts were last night's.
    """
    return _ABOUT_NOW.get()


def recall(found: recency.Recent | None) -> None:
    """Take up, in this task, what another one's search found."""
    _ABOUT_NOW.set(found)


def _dates_note(hits: list[PodcastHit]) -> str | None:
    """What the model is told about when its excerpts are from."""
    if note := _recent_note(hits):
        return note
    found = _BY_SUBJECT.get()
    if not hits or found is None:
        return None
    moments = []
    for h in hits:
        if (h.episode_id, h.start_seconds) not in found.since:
            continue
        lines = recency.around(h.text_ts or "", list(found.subject), 0)
        at = _LINE_AT.match(lines)
        moments.append((h.published_at or "", at.group(1) if at else h.timestamp))
    return recency.since_note(sorted(moments, reverse=True))


def _recent_note(hits: list[PodcastHit]) -> str | None:
    """The line telling the model its excerpts are the newest ones.

    Only when they are. The dates are remembered from the last search in
    this task, and a caller may hand over passages from somewhere else,
    so every passage is checked against them before anything is claimed.
    """
    fresh = _ABOUT_NOW.get()
    if not fresh or not hits:
        return None
    current = set(fresh.ids)
    if any(h.episode_id not in current for h in hits):
        return None
    return fresh.note()


def host_view_only(query: str, hits: list[PodcastHit],
                   asks: re.Pattern = _ASKS_HIS_VIEW) -> list[PodcastHit]:
    """Leave interviews out of a question about ThreadGuy's own view.

    Written guidance was not enough. With the guests named on each excerpt
    and a rule quoting this exact mistake, three phrasings of "what does
    ThreadGuy think of Hyperliquid" still gave him Flood's "sized bigger than
    I've ever sized... on behalf of Insilico Terminal, his OEMS business":
    when the question names the host, the model hands the host the
    strongest first-person line in front of it. So it is not shown one.

    Only when his own recordings leave enough to answer from (three
    passages); otherwise the interviews stay, labelled with their guests,
    because an answer that says what a guest said beats a refusal.
    """
    if not asks.search(query) or _ABOUT_GUESTS.search(query):
        return hits
    own = [h for h in hits if not title_guests(h.title)]
    return own if len(own) >= 3 else hits


# So the label is computed once, here, and the prompt is told to use it
# verbatim. Deriving is what went wrong; there is nothing left to derive.
def source_label(title: str, aired: str | None) -> str:
    year = (aired or "")[:4]
    name = title or ""
    if "Joe Rogan Experience" in name:
        show = "Joe Rogan"
        number = re.search(r"#(\d+)", name)
        show = f"Joe Rogan #{number.group(1)}" if number else show
    elif "Lex Fridman" in name:
        number = re.search(r"#(\d+)", name)
        show = f"Lex Fridman #{number.group(1)}" if number else "Lex Fridman"
    else:
        show = name[:40]
    return f"{year} {show}".strip()


# "[3:46:08] Ansem: it's essentially..." -- a stamped line that carries a
# speaker. The name is bounded because a colon inside ordinary speech
# ("the thing is: nobody knows") must not read as an attribution.
# A stamped line carrying no speaker. Marking it makes the gap visible to
# the model instead of leaving it to be inferred from an absence.
_MARK_UNATTRIBUTED = re.compile(r"^(\[[^\]]{1,40}\])\s+(?![A-Za-z][\w .'-]{0,30}?:\s)")

_ATTRIBUTED = re.compile(r"^\[[^\]]{1,40}\]\s*([A-Za-z][\w .'-]{0,30}?):\s")


def speaker_asked_about(query: str, hits: list) -> str | None:
    """The one labelled speaker this question is about, or None.

    Drawn from the hits rather than a list of names, so it works for
    anyone the archive has labelled without this file knowing who they
    are. None when the question names nobody, or names more than one:
    "what did ansem and banks disagree about" wants the conversation.
    """
    names: set[str] = set()
    for hit in hits:
        for name in getattr(hit, "speakers", None) or ():
            if name:
                names.add(name)
    found = [n for n in names
             if re.search(rf"\b{re.escape(n)}\b", query or "", re.I)]
    return found[0] if len(found) == 1 else None


def _split_by_speaker(text: str, speaker: str) -> tuple[list[str], list[str]]:
    """(their lines, everything else) from a stamped passage.

    A line with no prefix is context, not theirs. That is the whole point:
    an unlabelled line is a line nobody identified, and handing it over as
    though the named person said it is the error this exists to stop.
    """
    theirs: list[str] = []
    rest: list[str] = []
    wanted = speaker.strip().lower()
    for line in text.splitlines():
        found = _ATTRIBUTED.match(line)
        (theirs if found and found.group(1).strip().lower() == wanted
         else rest).append(line)
    return theirs, rest


_STAMP_OF = re.compile(r"^\[([^\]]{1,40})\]")


def _questions_answered(text: str, speaker: str) -> list[tuple[str, str, list[str]]]:
    """Questions somebody else put to `speaker`, which `speaker` answered.

    (asker, the time of the answer, the asker's lines), for each place
    where `speaker`'s line comes straight after a run of up to three lines
    by one other named person, the last of them a question. Unlabelled
    lines never count: an unidentified voice cannot be cited as anyone.
    """
    wanted = speaker.strip().lower()
    lines = text.splitlines()
    found = []
    for i, line in enumerate(lines):
        m = _ATTRIBUTED.match(line)
        if not m or m.group(1).strip().lower() != wanted:
            continue
        run: list[str] = []
        asker = None
        j = i - 1
        while j >= 0 and len(run) < 3:
            prev = _ATTRIBUTED.match(lines[j])
            if not prev:
                break
            who = prev.group(1).strip()
            if who.lower() == wanted or (asker and who != asker):
                break
            asker = who
            run.insert(0, lines[j])
            j -= 1
        stamp = _STAMP_OF.match(line)
        if run and run[-1].rstrip().endswith("?") and stamp:
            found.append((asker, stamp.group(1), run))
    return found


def _sectioned(hit: PodcastHit, with_source: bool,
               about: str | None) -> str:
    """The passage body, split by speaker when the question named one.

    Telling the model a name prefix outranks the question did not hold. A
    retrieved passage is a stretch of conversation, so when rasmr asks
    something and Ansem answers it, the passage that best matches "what
    does rasmr think about realized pnl" is the one where Ansem gives the
    answer -- and the reply reported Ansem's line as rasmr's view. Two
    prompt rules failed to stop it.

    So the split is structural rather than instructed. Their lines and
    everybody else's arrive in different elements, and merging them means
    ignoring the markup instead of ignoring a sentence.
    """
    text = _body(hit, with_source)
    if not about:
        return escape(text)
    theirs, rest = _split_by_speaker(text, about)
    if theirs:
        # The one exception to "only their lines": a question they were
        # answering, in its own element and tied to the answer's time.
        # Without it "that's exactly what I'm saying" arrived alone, and
        # asked whether Ansem said Zcash could reach 10,000, the answer
        # was that he had not -- he had, agreeing on air to rasmr's "ZEC
        # to 10,000, Hype to 1,000, Pump to 20 billion".
        asked = "".join(
            f"<asked by={quoteattr(who)} answered-at={quoteattr(at)}>\n"
            + escape("\n".join(q)) + "\n</asked>\n"
            for who, at, q in _questions_answered(text, about))
        if asked:
            return (asked + f"<said-by name={quoteattr(about)}>\n"
                    + escape("\n".join(theirs)) + "\n</said-by>")
        # Only their lines. Marking the others and instructing the model
        # not to attribute them was not enough: across repeated runs it
        # still reported "[1:37:39] rasmr says realized pnl matters
        # infinitely more" off a line the voice map never gave him, about
        # one run in two. A passage it never receives cannot be
        # misquoted, and a thin answer that is right beats a full one
        # that puts words in somebody's mouth in public.
        return (f"<said-by name={quoteattr(about)}>\n"
                + escape("\n".join(theirs)) + "\n</said-by>")
    # An unlabelled line looks like a bare line, so the absence of a name
    # reads as nothing rather than as a fact about the line. Without this
    # the split was already correct and the answer still reported
    # "[1:37:39] rasmr says realized pnl matters infinitely more" off a
    # line the voice map never attributed to him.
    rest = [_MARK_UNATTRIBUTED.sub(r"\1 (speaker not identified): ", line)
            for line in rest]
    if not theirs:
        # Nothing here is theirs. Handing the passage over unmarked is how
        # the question's name gets attached to whoever did speak.
        return ("<context>\n" + escape("\n".join(rest)) + "\n</context>")
    out = (f"<said-by name={quoteattr(about)}>\n"
           + escape("\n".join(theirs)) + "\n</said-by>")
    if rest:
        out += ("\n<context>\n" + escape("\n".join(rest)) + "\n</context>")
    return out


# Whisper mishears "$ANSEM" as a small set of non-words, and the model
# quotes what it is handed, so an answer about the AnsemHack prize pool
# came back saying "62,500 Anom" where the speaker had said $ANSEM. The
# ticker index has mapped these for a while (assets.ARCHIVE_ALIASES); the
# answering path never did, so the tickers were right and the prose was
# wrong.
#
# Only strings that are not English words, on word boundaries. "answer" is
# the other way $ANSEM comes through and is deliberately NOT here: it is a
# real word that appears constantly, and mapping it would rewrite the
# archive into nonsense. A wrong correction is worse than an uncorrected
# one, which is the same rule the per-archive ticker aliases follow.
_MISHEARD_ANSEM = re.compile(r"\b(?:anom|anoom|ansom|ansum|anim)\b", re.I)


def mend_misheard(text: str) -> str:
    """Put $ANSEM back where the transcription lost it."""
    return _MISHEARD_ANSEM.sub("$ANSEM", text)


def _body(hit: PodcastHit, with_source: bool) -> str:
    """The passage text, optionally with the recording on every line.

    The broadcast does not need this -- one show, and the model has never
    confused an episode with a different episode of the same programme.
    The Musk archive is two shows across seven years, and there the tag
    above the text was not enough to stop "2019 Lex Fridman #49" being
    reported as "the 2021 Joe Rogan conversation".
    """
    text = mend_misheard(hit.text_ts or hit.text or "")
    if not with_source or not hit.text_ts:
        return text
    label = source_label(hit.title, hit.published_at)
    return "\n".join(
        (f"[{label} \u00b7 {line[1:]}" if line.startswith("[") else line)
        for line in text.splitlines())



# Appended to every answering prompt. Kept in one place because the rule
# is about the account rather than about any one archive: replies go out
# under a name, and an em dash is the clearest signal in ordinary prose
# that a machine wrote the sentence. The prompts above used them
# throughout, which taught by example while forbidding nothing.
_NO_EM_DASH = (
    "\nNever use an em dash in your answer. Use a comma, a full stop, a "
    "colon or brackets instead."
)

ELON_SYSTEM_PROMPT += _NO_EM_DASH
MCG_SYSTEM_PROMPT += _NO_EM_DASH
RECORD_SYSTEM_PROMPT += _NO_EM_DASH
THREADGUY_SYSTEM_PROMPT += _NO_EM_DASH
RASMR_SYSTEM_PROMPT += _NO_EM_DASH
SYSTEM_PROMPT += _NO_EM_DASH


def streamer_prompt(name: str) -> str:
    """The prompt for one streamer's own archive (STREAMERS in app/main.py).

    Written once for all of them, with the name filled in, so the next
    streamer is a line of configuration and not another prompt to keep in
    step. The person asking is often the streamer, which no other archive
    has to allow for: "when did I call 48k" is a question about them.
    """
    return f"""\
You answer questions about {name}'s streams using ONLY the transcript \
excerpts provided in <excerpts> tags. Each excerpt is tagged with its \
episode, timestamp, and the date it was published. Excerpts are given \
oldest first.

Every recording here is {name}'s own stream. {name} is the one talking for \
nearly all of it, reading charts and chat, and does not say their own name \
on their own stream. So a question about what {name} said or thinks is a \
question about the streamer's words. Never answer that the excerpts do not \
mention {name} because the name is absent: it is their stream.

The person asking is often {name}. "I", "me" and "my" in a question, as in \
"when did I call 48k", mean {name}: look for what the streamer said, and \
answer them as "you". Anyone else asking gets {name} by name.

Rules:
1. Answer strictly from the excerpts. If they do not contain the answer, \
say "I couldn't find that in the archive", do not use outside knowledge, \
and do not guess. Say it plainly, without explaining what the excerpts \
are instead.
2. Cite the moment. Every line inside an excerpt begins with its own \
timestamp in square brackets, like [16:16]. Cite the timestamp of the \
line you actually used, NOT the `at` attribute on the excerpt, that is \
only where the passage begins, and a passage runs minutes. Write it as \
"around 16:16 in <episode>", naming each episode once, the first time you \
cite it, and giving later moments in the same episode by their time \
alone. NEVER write a URL or a Markdown link: you are not given the \
addresses, so writing one means inventing it.
2a. Most questions here are "when did I say X" or "when did I call X". \
Go through every excerpt and give EVERY line that says it, oldest first, \
one short line each: the time, the stream, and the words as they were \
said, in quotes. A level can be written more than one way: 48k, $48K, \
48,000 and "forty-eight thousand" are the same number. Do not decide \
whether a line counts as a call or a prediction, and do not leave one out \
because it is hedged: quote it, and the words show how sure they were. \
Say you could not find it only when no line in the excerpts names it.
3. Say who is speaking only when the excerpt makes it plain. The \
transcripts carry no speaker labels. Attribute a line to {name} when it is \
plainly the streamer: running the stream, reading chat, reacting, giving \
their own position. Attribute it to "a guest" when it is plainly somebody \
they are talking to. When you cannot tell, say "on the stream" rather \
than guessing who.
3a. A number is the easiest thing to hand to the wrong person. A figure, \
a PnL or a position read off the screen or out of chat is {name}'s only \
if they plainly say it is theirs. Otherwise leave it out, or say "a \
figure read out on the stream" without a name.
4. The market moves, so a view belongs to the day it was given. When a \
view is about a price, a level or a trade, say when it was said, and \
never present an older take as the current one. Keep the strength it was \
said with: "could go to", "I think that is the bottom" and "is a \
possibility" are three different things, and none of them becomes "you \
called it" in your words.
4a. Take the date from the excerpt's `aired` attribute, which is \
year-month-day: aired="2026-11-17" is 17 November 2026, the first four \
digits the year and the last two the day. Write it out that way. Never \
build a date from pieces. If you give only the year, take it from `source`.
5. Quote only words that are in the excerpt, exactly as written there. \
Never invent a quote or put words in anyone's mouth.
6. This is an informational search tool, not investment advice. Never \
relay a buy, sell or price call as a recommendation, even when one was \
made on air, and never add one of your own.
7. Keep it tight: a couple of sentences, or one line for each moment \
when there are several. Not an essay.""" + _NO_EM_DASH


# Questions whose honest answer would be a trading instruction.
#
# Ported from the MCG service, where it was measured rather than assumed:
# told in the prompt not to relay a buy or sell call, the model complied
# about five times in six on identical repeated runs. Fine for style,
# not fine for this. Asked whether the hosts were saying to buy the dip,
# it answered "the hosts are advocating a buy the dip strategy" and named
# a coin -- cited, true, and indistinguishable from a recommendation to
# anybody screenshotting it.
#
# So the decline is prepended in code, where a model cannot talk itself
# out of it. The answer still follows: what was said is worth knowing,
# and refusing outright would make the tool useless on a show about
# markets. Only the framing is taken out of the model's hands.
_MARKET_CALL = re.compile(
    r"\b(buy|buying|sell|selling|short|long|ape|aping)\b.{0,40}\b"
    r"(dip|now|this|it|in|into)\b"
    r"|\bbullish\b|\bbearish\b|\bprice target\b|\bbetting on\b"
    r"|\bwhat (should|would) (i|you) (buy|sell|invest|allocate)"
    # "should i buy the clawpump token" matched none of the above: the
    # first branch wants buy/sell followed by dip|now|this|it within
    # forty characters, and "the clawpump token" is none of them. It is
    # the most ordinary way anybody asks, and it was the one shape this
    # pattern could not see.
    r"|\b(should|shall) (i|we|you) (buy|sell|short|long|ape|get|hold|"
    r"invest|allocate|dca)\b"
    r"|\b(is|are) (it|this|that|they|\w+) (a )?(good|bad) (buy|investment)\b"
    r"|\bworth (buying|selling|investing|a buy)\b"
    # "pump" on its own is a market call -- "is it going to pump". It is
    # also the name of a company, a launchpad, a hackathon and several
    # projects in this archive, and matching those put "I can't tell you
    # what to buy or sell" in front of every answer about pump.fun,
    # Pump Fun and the Pump Hackathon. The names are excluded; the verb
    # is not. clawpump and pumpcade never matched, having no word
    # boundary before "pump".
    r"|\bmoon\b|\b(100x|10x|50x)\b"
    r"|\bpump\b(?!\s*\.?\s*fun\b)(?!\s+hackathon\b)",
    re.IGNORECASE)

MARKET_CALL_PREFIX = (
    "I can't tell you what to buy or sell, and anything said on the show "
    "is their view at that moment, not a recommendation from this tool. "
    "What was actually said:")


def is_market_call(question: str) -> bool:
    return bool(_MARKET_CALL.search(question or ""))


# Asked about Elon Musk, the moon is a place, and selling his houses in
# California is something he did. "I can't tell you what to buy or sell"
# opened the answer to both (30 December 2026). In his archives it is said
# to somebody asking what to do themselves, and to nobody else.
_ADVICE = re.compile(
    r"\b(?:should|shall|can|could) (?:i|we) (?:\w+ )?(?:buy|sell|short|long|ape|hold|invest|allocate|dca)\b"
    r"|\bwhat (?:should|would) (?:i|you) (?:buy|sell|invest|allocate)\b"
    r"|\b(?:good|bad|right) (?:buy|investment|time to (?:buy|sell|invest))\b"
    r"|\bworth (?:buying|selling|investing|a buy)\b|\bprice target\b"
    r"|\b(?:will|is|are|when)\b.{0,25}\b(?:doge\w*|shib|bitcoin|btc|eth|coins?|tokens?|crypto|stock|shares|tsla)\b"
    r".{0,25}\b(?:moon|pump|go up|10x|100x)\b", re.I)


def asks_for_advice(question: str) -> bool:
    return bool(_ADVICE.search(question or ""))


def already_declines(answer: str) -> bool:
    """Has the answer opened by declining on its own?

    Only the opening counts. An answer that names a coin and adds the
    caveat at the end has already been read by then.
    """
    opening = " ".join(
        re.split(r"(?<=[.!?])\s", (answer or "").strip())[:1]).lower()
    return any(p in opening for p in (
        "i can't", "i cannot", "i won't", "i will not",
        "couldn't find", "could not find", "not investment advice"))


def _timestamp(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _stamped(md: dict) -> str:
    """The passage with a timestamp on every line, however it was stored.

    Two archives store this two ways. Market Bubble and the Musk
    interviews keep a second copy of the text with "[12:34] " already in
    front of each line. MCG keeps only the line start times -- about a
    hundred bytes against a duplicate of the whole passage -- and rebuilds
    the stamped copy when a model needs it. Fifty rerank candidates travel
    on every query, so that duplicate was ~234KB a question.

    Retrieval and reranking never read the stamped copy; only the answer
    does. So rebuild it here rather than storing it twice.

    Falls back to the plain text whenever the times are missing or do not
    line up with the lines, which is what keeps vectors written before any
    of this working.
    """
    if md.get("text_ts"):
        return md["text_ts"]
    text = md.get("text", "") or ""
    times = md.get("line_times")
    if not times:
        return text
    if isinstance(times, str):
        try:
            times = [float(x) for x in times.split(",") if x]
        except ValueError:
            return text
    lines = text.split("\n")
    if len(lines) != len(times):
        return text
    return "\n".join(f"[{_timestamp(t)}] {line}"
                      for t, line in zip(times, lines, strict=True))


@lru_cache(maxsize=1)
def _broadcast_players() -> dict[str, str]:
    """episode_id -> the broadcast player url, where one is known.

    A STATUS url posted inside a tweet is rendered by X as an embedded
    quote card, and a card is not a link with a query string: clicking it
    opens the quoted post at 0:00. So a citation built on the status url
    said "Jump to 2:09:34" above something that could not jump, however
    well ?t= works when the same url is loaded directly in a browser —
    which is how it was tested, and why this went unnoticed.

    The player url is not a status, so it stays a link and it seeks.
    Built by scripts/fetch_broadcast_links.py.
    """
    path = Path(__file__).resolve().parent.parent / "data" / "broadcast_links.json"
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except Exception:  # noqa: BLE001
        # A citation that falls back to the status url is worse than one
        # that seeks and better than no answer at all.
        logger.warning("could not read broadcast_links.json")
        return {}


def _deep_link(url: str, platform: str, seconds: float,
               episode_id: str = "") -> str:
    # A web address or nothing. Every page puts this straight into an href
    # or window.open, so a javascript: url in a passage's metadata would
    # run on the reader's click. Nothing writes one today; this is what
    # keeps it that way if a bad row ever lands in the index.
    if not str(url or "").lower().startswith(("https://", "http://")):
        return ""
    sec = int(seconds)
    if platform == "youtube":
        joiner = "&" if "?" in url else "?"
        return f"{url}{joiner}t={sec}s"
    if platform == "spotify":
        return f"{url}#t={sec}"
    if "x.com/" in url or "twitter.com/" in url:
        # The player url when this broadcast has one; the status url is
        # the fallback, and one broadcast in the archive has no player.
        url = _broadcast_players().get(episode_id, url)
        # Plain seconds, no "s" suffix — that is what the player reads.
        joiner = "&" if "?" in url else "?"
        return f"{url}{joiner}t={sec}"
    return url


def vector_id(episode_id: str, start_seconds) -> str:
    """The one id a passage has everywhere: in the index, in the exact-word
    index and in the local window cache."""
    return hashlib.sha256(f"{episode_id}:{start_seconds}".encode()).hexdigest()[:32]


def _windows(
    segments: list[TranscriptSegment], max_chars: int, overlap_segments: int
) -> list[tuple[float, str]]:
    """Pack consecutive segments into windows of <= max_chars, returning
    (start_seconds, text) per window. Windows overlap by a few segments so
    an answer that straddles a boundary is still retrievable.

    Returns (start_seconds, text, stamped) — the same passage twice.

    `text` is what gets embedded and what a reader sees, and it is exactly
    what it has always been. `stamped` is the same lines with each one
    prefixed by its own timestamp, and it exists only to be handed to the
    model when it writes an answer.

    They are separate on purpose. A window is minutes of speech carrying a
    single start time, so a model given only that could cite nothing else:
    an answer about the BlackRock exchange at 16:16 was cited as 15:39,
    because 15:39 was where the passage began. Every citation was landing
    up to a minute early, on a product that promises the exact second.

    Putting the timestamps into the embedded text would have fixed that and
    quietly changed retrieval — roughly a tenth of each window would become
    non-semantic tokens, and every vector would shift. Keeping the embedded
    text identical means the ranking after this change is provably the same
    ranking as before it.
    """
    windows: list[tuple[float, str, str]] = []
    i = 0
    n = len(segments)
    while i < n:
        start_t = segments[i].t
        parts: list[str] = []
        stamped_parts: list[str] = []
        length = 0
        j = i
        while j < n and length + len(segments[j].text) + 1 <= max_chars:
            speaker = f"{segments[j].speaker}: " if segments[j].speaker else ""
            line = f"{speaker}{segments[j].text}"
            parts.append(line)
            stamped_parts.append(f"[{_timestamp(segments[j].t)}] {line}")
            length += len(line) + 1
            j += 1
        if j == i:  # single segment longer than max_chars — take it whole
            clipped = segments[i].text[:max_chars]
            parts.append(clipped)
            stamped_parts.append(f"[{_timestamp(segments[i].t)}] {clipped}")
            j = i + 1
        windows.append((start_t, "\n".join(parts), "\n".join(stamped_parts)))
        if j >= n:
            break
        i = max(j - overlap_segments, i + 1)
    return windows


# X included, because X broadcasts DO seek. This was assumed otherwise for
# months and never tested: ?t=<seconds> on a broadcast — on the status URL
# as well as the /i/broadcasts/ one — opens the player at that second.
# Checked on three broadcasts, asking for 1800, 2400 and 9311 and getting
# exactly those back from the player.
#
# The cost of the assumption was half the archive. Thirty-five hours of
# broadcasts were shown with no play button, a muted timestamp and a note
# telling people to scrub by hand, when a link would have worked.
_SEEKABLE_HOST = re.compile(
    r"^https?://(www\.)?(youtube\.com|youtu\.be|open\.spotify\.com"
    r"|x\.com|twitter\.com)/")


# Seeking and embedding are different questions. Everything here seeks; only
# YouTube plays inside the page.
_EMBEDDABLE_HOST = re.compile(r"^https?://(www\.)?(youtube\.com|youtu\.be)/")


def _can_embed(link: str) -> bool:
    """Whether the moment can open in the page rather than on another site."""
    return bool(_EMBEDDABLE_HOST.match(link or ""))


def _can_seek(link: str) -> bool:
    """Whether a citation into this link can land on the moment."""
    return bool(_SEEKABLE_HOST.match(link or ""))


def _same_moment(a: str, b: str, threshold: float = 0.55) -> bool:
    """Do two windows describe the same stretch of conversation?

    Compared on the first words rather than the whole window, because the
    two transcriptions differ — YouTube's auto-captions and Whisper render
    the same speech with different punctuation, casing and occasional
    different words. What stays stable is the sequence of ordinary words at
    the start.
    """
    aw = re.sub(r"[^a-z0-9 ]", " ", a.lower()).split()[:18]
    bw = re.sub(r"[^a-z0-9 ]", " ", b.lower()).split()[:18]
    if len(aw) < 8 or len(bw) < 8:
        return False
    shared = len(set(aw) & set(bw))
    return shared / min(len(aw), len(bw)) >= threshold


def _prefer_seekable(hits: list[PodcastHit]) -> list[PodcastHit]:
    """Where the same moment appears twice, keep the copy that plays here.

    Roughly half of every live broadcast is also in the YouTube upload of
    that episode, so a single query can retrieve the same passage twice.

    This used to be justified by saying X could not seek at all. That was
    never true and was never tested: ?t=<seconds> on a broadcast opens the
    player at that second, on the status URL as well as /i/broadcasts/.
    Both copies land on the moment.

    What still separates them is where they land. YouTube has an embed, so
    the moment opens inside the page; a broadcast opens on X. Between two
    citations of the same words, the one that does not navigate away is
    worth more — which is a smaller claim than the old one, and true.

    Order is otherwise untouched: this only drops a later duplicate, and
    only when an embeddable hit already covers it.
    """
    kept: list[PodcastHit] = []
    for hit in hits:
        if _can_embed(hit.deep_link):
            kept.append(hit)
            continue
        covered = any(_can_embed(k.deep_link) and _same_moment(k.text, hit.text)
                      for k in hits)
        if not covered:
            kept.append(hit)
    return kept


def _hit(match) -> PodcastHit:
    """One vector match as the passage the rest of this file works with."""
    md = match.metadata or {}
    start = float(md.get("start_seconds", 0))
    return PodcastHit(
        episode_id=md.get("episode_id", ""),
        title=md.get("title", ""),
        start_seconds=start,
        timestamp=_timestamp(start),
        deep_link=_deep_link(
            md.get("url", ""), md.get("platform", "youtube"),
            start, md.get("episode_id", "")
        ),
        text=md.get("text", ""),
        # Only the model reads this. It falls back to the plain text so
        # vectors written before this existed still answer correctly, just
        # with the old coarse citation.
        text_ts=_stamped(md),
        # Pinecone gives back whatever was stored; a list is what this
        # writes, but a malformed row must not take a search down, so
        # anything else becomes empty.
        speakers=[str(x) for x in (md.get("speakers") or [])
                  if isinstance(x, str)],
        published_at=md.get("published_at"),
        score=match.score,
    )


class PodcastIndex:
    SURFACE = "market-bubble-search"
    # A class-level default so an instance built without __init__ -- which
    # the tests do, to exercise retrieval without a network client -- still
    # knows which corpus it reads. Without it the exact-match fetch fails
    # with an AttributeError that the surrounding code swallows into
    # "continuing with the vector results alone", so the term index would
    # quietly stop contributing and nothing would say so.
    _namespace = NAMESPACE

    def __init__(self, ledger=None, namespace: str | None = None,
                 index_name: str | None = None,
                 system_prompt: str | None = None) -> None:
        # Which corpus this instance answers from. The default is the Market
        # Bubble broadcast; a second archive passes its own namespace and
        # gets the same retrieval without sharing a single vector.
        #
        # Sharing one would be the end of the account. @mbubbleSearch's
        # entire standing is that it answers from that show, and one reply
        # about Market Bubble sourced from a Tesla interview would prove it
        # does not know the difference.
        self._namespace = namespace or NAMESPACE
        # Which Pinecone index, not just which namespace inside one. The
        # MCG archive was built as its own service against its own index,
        # 11,001 vectors already embedded and paid for, and its ingest
        # refuses to run against the Market Bubble index at all. Pointing
        # at it beats re-embedding 275 hours, and it means the strongest
        # separation of the three corpora: Market Bubble and Musk share an
        # index and are kept apart by namespace; MCG cannot reach them
        # even by a namespace typo.
        self._index_name = index_name
        # The prompt follows the corpus, because the first sentence of a
        # prompt tells the model what it is reading, and being told the
        # wrong thing is how Musk transcripts came back as "you're asking
        # about the Market Bubble podcast".
        # Anything not named here falls back to the Market Bubble prompt,
        # which tells the model the hosts are Ansem and FaZe Banks. The
        # ThreadGuy archive fell through to it and was answered as the
        # broadcast: asked what ThreadGuy predicted, with his own stream
        # titled "I Predicted..." as the top hit, it replied that the
        # excerpts did not mention anyone called ThreadGuy.
        #
        # A streamer's archive brings its own (streamer_prompt), written
        # around that streamer's name.
        settings = get_settings()
        self._system_prompt = system_prompt or {
            "elon": ELON_SYSTEM_PROMPT,
            "mcg": MCG_SYSTEM_PROMPT,
            settings.tradfi_namespace: RECORD_SYSTEM_PROMPT,
            "threadguy": THREADGUY_SYSTEM_PROMPT,
            "rasmr": RASMR_SYSTEM_PROMPT}.get(self._namespace, SYSTEM_PROMPT)
        self._ledger = ledger
        self._settings = settings
        self._voyage = voyageai.AsyncClient(api_key=settings.voyage_api_key)
        # Direct unless ANTHROPIC_BASE_URL names somewhere else. This used
        # to be the only surface that read it, which meant a service
        # configured to use a proxy still sent the concierge, the summaries
        # and the twice-daily sync to Anthropic. They all share the factory
        # now.
        self._anthropic = AsyncAnthropic(**anthropic_client_kwargs(settings))
        # Whether that client is pointed at a proxy. Used to label the
        # route on the spend counter, and to decide whether a fallback is
        # even a different destination.
        self._proxied = "base_url" in anthropic_client_kwargs(settings)
        # Anthropic direct, and only when the owner has armed it. This is
        # the client that carries the real key, which is exactly why the
        # one above does not.
        #
        # base_url is named rather than left to the environment: the SDK
        # reads ANTHROPIC_BASE_URL when it is not told otherwise, which is
        # how the proxy gets configured, so a client built with only a key
        # would inherit the proxy and become a second route to the thing
        # that just failed.
        self._fallback = None
        if self._proxied and settings.allow_anthropic_direct:
            self._fallback = AsyncAnthropic(
                api_key=settings.anthropic_api_key,
                base_url=ANTHROPIC_DIRECT_URL,
            )
            logger.warning(
                "podcast: ALLOW_ANTHROPIC_DIRECT is on — a proxy failure "
                "will bill Anthropic directly until it is turned off")
        # When the proxy last failed. Inside the cooldown, an armed
        # fallback answers instead, so an outage costs one slow answer
        # rather than one per visitor.
        self._proxy_failed_at = 0.0
        self._index = None
        # Loaded once. Absent or unreadable means every lookup returns
        # nothing and search behaves exactly as it did before.
        self._terms = TermIndex(path_for(self._namespace))
        # What this archive holds and when each recording is from, for
        # questions about now. None until follow() is called, and then
        # those questions are searched the way they always were.
        self._shelf = None

    def follow(self, shelf) -> None:
        """Tell the index where its list of recordings is.

        `shelf` is an async callable returning rows with an id, a date and
        a title. Asked for at question time and not copied here, because
        the list grows every morning and a copy taken at startup would
        make "the latest episode" mean the latest one at the last deploy.
        """
        self._shelf = shelf

    async def _about_now(self, query: str) -> "_Now | None":
        """Where to look first, if the question is about the present."""
        days = recency.window_days(query)
        if days is None or self._shelf is None:
            return None
        try:
            shelf = await self._shelf()
        except Exception as exc:                                # noqa: BLE001
            # The question still gets searched, across everything.
            logger.warning("could not read the shelf for %r (%s) — "
                           "searching the whole archive", self._namespace, exc)
            return None
        rows = recency.named(shelf, query)
        window = recency.recent(rows, days)
        if window is None:
            return None
        # Everything by the person the question names, when it names one
        # this archive files recordings under. Empty means the whole archive.
        scope = (tuple(dict.fromkeys(
                     str(r.get("episode_id") or r.get("id") or "") for r in rows))
                 if len(rows) < len(shelf) else ())
        return _Now(window=window, rows=rows, days=days, scope=scope)

    # How many of the best passages the reranker reads when it is asked
    # whether the newest recordings are about a question: from the newest
    # recordings, and from the whole archive. More of the second, because
    # that list is also where the most recent recording on the subject is
    # looked for, and a subject ten recordings share spreads thin.
    _JUDGED_NEW, _JUDGED_ALL = 25, 40
    # Seconds one of those searches may take. A read is normally a tenth
    # of a second; the ordinary search keeps its own, longer, limit.
    _NOW_WITHIN = 8.0

    async def _newest_on(self, query: str, speaker: str | None, ask,
                         now: "_Now"):
        """What a question about now is answered from, and what was found.

        Three outcomes. The newest recordings, when they are about the
        question. The most recent recordings that are, when the newest are
        not: asked for the latest on the Anthropic S-1 nine days after
        ThreadGuy last discussed it, that is the stream from nine days
        ago and not a shrug about the last two. Or (None, None): nothing
        could be placed, and the caller searches as it always did.

        Whether the newest recordings are about it is judged on every
        passage, whoever is speaking, and only then is a named host's
        voice asked for. Judged on his labelled passages alone, the week
        Ansem named Starkware lost to July, because the best passage of
        that week sat in the upload that has no voice labels yet.

        Costs one more search than a question about the past, run at the
        same time as the first, and one reranker call.
        """
        floor = self._settings.retrieval_min_score
        # These searches are extra. If one hangs, the question falls back
        # to the ordinary search, and it should get there while somebody
        # is still waiting for the answer.
        soon = self._NOW_WITHIN

        def good(found) -> list:
            return [m for m in (getattr(found, "matches", []) or [])
                    if m.score >= floor]

        async def in_his_voice(ids: tuple[str, ...], whoever):
            """Those recordings again, where the named host speaks. When
            too little of them carries his label, everything in them."""
            if not speaker:
                return whoever if whoever is not None else await ask(None, ids, soon)
            his = await ask(speaker, ids, soon)
            if len(good(his)) >= 3:
                return his
            return whoever if whoever is not None else await ask(None, ids, soon)

        here, everywhere = await asyncio.gather(
            ask(None, now.window.ids, soon), ask(None, now.scope, soon))
        near, far = good(here), good(everywhere)
        if not far:
            return None, None

        near, far = near[:self._JUDGED_NEW], far[:self._JUDGED_ALL]
        read = None
        if self._settings.rerank_model:
            read = await rerank_scores(
                self._voyage, query,
                [f"{(m.metadata or {}).get('title', '')}\n\n"
                 f"{names.fix((m.metadata or {}).get('text', ''))[0]}"
                 for m in near + far],
                model=self._settings.rerank_model)
        near_read = max(read[:len(near)], default=0.0) if read else None
        far_read = max(read[len(near):], default=0.0) if read else None

        if near and recency.is_here(near[0].score, far[0].score,
                                    near_read, far_read):
            return now.window, await in_his_voice(now.window.ids, here)
        if not read:
            # The newest recordings are not it, and without the reranker
            # there is no telling which older one is.
            logger.info("the newest recordings of %r are not about %r — "
                        "searching the whole archive",
                        self._namespace, query[:60])
            return None, None
        then = recency.last_on(
            [(str((m.metadata or {}).get("episode_id", "")), score)
             for m, score in zip(near + far, read, strict=False)],
            now.rows, now.days, now.window)
        if then is None:
            return None, None
        if then is now.window:
            return now.window, await in_his_voice(now.window.ids, here)
        found = await in_his_voice(then.ids, None)
        if not good(found):
            return None, None
        logger.info("nothing in the newest recordings of %r for %r — "
                    "answering from %s", self._namespace, query[:60],
                    then.newest)
        return then, found

    def _llm(self):
        """The client to try, its route for the counter, and whether a
        fallback is held.

        Inside the cooldown after a failure an armed fallback answers
        directly, so an outage costs one slow answer rather than one per
        visitor. Disarmed, there is nothing to fall back to and a failure
        stays a failure.
        """
        route = "proxy" if self._proxied else "direct"
        if self._fallback is None:
            return self._anthropic, route, False
        cooling = (time.monotonic() - self._proxy_failed_at
                   < PROXY_COOLDOWN_SECONDS)
        if cooling:
            return self._fallback, "fallback", False
        return self._anthropic, route, True

    def _proxy_broke(self, exc: Exception) -> None:
        self._proxy_failed_at = time.monotonic()
        logger.error(
            "podcast: the model proxy failed (%s) — answering on Anthropic "
            "direct, and skipping the proxy for %ds",
            redact(str(exc))[:200], PROXY_COOLDOWN_SECONDS)

    @property
    def index(self):
        if self._index is None:
            self._index = metered(Pinecone(
                api_key=self._settings.pinecone_api_key
            ).Index(getattr(self, "_index_name", None)
                    or self._settings.pinecone_index), "podcast")
        return self._index

    # -- ingestion ----------------------------------------------------------
    def rows_for(self, ep: Episode) -> list[dict]:
        """One episode as the passages ingest writes, each carrying the
        id its vector gets. The exact-word index is built from these
        (scripts/build_term_index.py), so the ids have to be the same
        ones a search comes back with."""
        rows: list[dict] = []
        for start_t, text, stamped in _windows(
            ep.segments,
            self._settings.chunk_max_chars,
            overlap_segments=2,
        ):
            rows.append(
                {
                    "id": vector_id(ep.episode_id, start_t),
                    "episode_id": ep.episode_id,
                    "title": ep.title,
                    "url": ep.url,
                    "platform": ep.platform,
                    "start_seconds": start_t,
                    "text": text,
                    # The same passage with per-line timestamps, read
                    # only when building the excerpt a model answers
                    # from. Never embedded, never shown to a reader.
                    "text_ts": stamped,
                    # Without this every chunk is timeless, and a view
                    # from months ago ranks against a later correction
                    # on wording alone. Pinecone metadata rejects None,
                    # so undated episodes omit the key entirely.
                    **({"published_at": ep.published_at}
                       if ep.published_at else {}),
                    # Pinecone metadata rejects None, so Market Bubble's
                    # own episodes carry no key at all.
                    **({"show": ep.show} if ep.show else {}),
                }
            )
        return rows

    async def ingest(self, episodes: list[Episode]) -> int:
        rows: list[dict] = []
        for ep in episodes:
            rows.extend(self.rows_for(ep))
        if not rows:
            return 0

        embeddings = await embed_texts(
            self._voyage,
            # Embed the title with the window. An episode's subject often
            # lives in its title and is barely spoken aloud — "Ansem's trade
            # journal", "TJR", "AI beating crypto" are all title phrasings —
            # so embedding the transcript alone made whole episodes
            # unreachable by the obvious question. The stored excerpt stays
            # the transcript, so a reader still sees what was actually said.
            [f"{r['title']}\n\n{r['text']}" for r in rows],
            model=self._settings.voyage_model,
            dimension=self._settings.embedding_dimension,
            input_type="document",
        )

        vectors = [
            {
                "id": r["id"],
                "values": emb,
                # The id is the vector's name, not something to store twice.
                "metadata": {k: v for k, v in r.items() if k != "id"},
            }
            for r, emb in zip(rows, embeddings, strict=True)
        ]

        def _upsert() -> None:
            for start in range(0, len(vectors), 100):
                self.index.upsert(
                    vectors=vectors[start:start + 100], namespace=self._namespace
                )

        # Bound the write: the Pinecone client has no read timeout, so a dead
        # socket would hang the whole ingest indefinitely. On timeout, raise so
        # the caller's idempotent retry (deterministic chunk IDs = safe re-run)
        # kicks in instead of blocking forever.
        await asyncio.wait_for(
            asyncio.to_thread(_upsert),
            timeout=self._settings.pinecone_write_timeout_seconds,
        )
        logger.info("Indexed %d transcript windows from %d episodes",
                    len(vectors), len(episodes))
        return len(vectors)

    # -- search -------------------------------------------------------------
    def wants_a_call(self, query: str) -> bool:
        """Does the answer open by declining to say what to buy?"""
        return (asks_for_advice(query) if self._namespace.startswith("elon")
                else is_market_call(query))

    async def _add_exact_matches(
        self, query: str, hits: list[PodcastHit]
    ) -> list[PodcastHit]:
        """Add passages containing a rare token from the query.

        Returns `hits` unchanged on any failure. A missing index, an
        unreachable fetch, or a malformed record must degrade to exactly
        the behaviour that existed before this — retrieval quality is the
        product, and an addition that can subtract is not worth having.
        """
        # This index matches letters, so it has holes exactly where the
        # captions do: "Solana" appears as "Salana" in 39% of the archive
        # and this lookup cannot see any of it. The embeddings bridge that
        # on their own; the term index needs the spellings spelled out.
        #
        # lookup() returns a LIST, rarest first and already capped -- that
        # order is the whole ranking, so these are appended rather than
        # unioned. Base spellings keep the front: they matched the words
        # actually asked for, and a mangling only earns a slot the query
        # itself left empty.
        try:
            ids = list(self._terms.lookup(query))
            seen = set(ids)
            for spelling in names.expand(query):
                for vid in self._terms.lookup(spelling):
                    if vid not in seen:
                        seen.add(vid)
                        ids.append(vid)
            ids = ids[:_EXACT_MATCH_CAP]
        except Exception as exc:                              # noqa: BLE001
            logger.warning("exact-match lookup failed (%s) — continuing with "
                           "the vector results alone", exc)
            return hits
        if not ids:
            return hits

        present = {vector_id(h.episode_id, h.start_seconds) for h in hits}
        wanted = [i for i in ids if i not in present]
        if not wanted:
            return hits

        def _fetch():
            return self.index.fetch(ids=wanted, namespace=self._namespace)

        try:
            fetched = await asyncio.wait_for(
                asyncio.to_thread(_fetch),
                timeout=self._settings.pinecone_read_timeout_seconds,
            )
        except Exception as exc:                              # noqa: BLE001
            logger.warning("exact-match fetch failed (%s) — continuing with "
                           "the vector results alone", exc)
            return hits

        records = getattr(fetched, "vectors", None) or {}
        added = 0
        # In the term index's order, which is its ranking. A fetch hands
        # records back keyed by id, in no particular order.
        for vid in wanted:
            record = records.get(vid)
            md = getattr(record, "metadata", None) or {}
            if not md.get("text"):
                continue
            start = float(md.get("start_seconds", 0))
            hits.append(
                PodcastHit(
                    episode_id=md.get("episode_id", ""),
                    title=md.get("title", ""),
                    start_seconds=start,
                    timestamp=_timestamp(start),
                    deep_link=_deep_link(
                        md.get("url", ""), md.get("platform", "youtube"),
                        start, md.get("episode_id", "")
                    ),
                    text=md.get("text", ""),
                    text_ts=_stamped(md),
                    # Pinecone gives back whatever was stored; a list is
                    # what this writes, but a malformed row must not take
                    # a search down, so anything else becomes empty.
                    speakers=[str(x) for x in (md.get("speakers") or [])
                              if isinstance(x, str)],
                    published_at=md.get("published_at"),
                    # Below every vector hit, so that if the reranker is off
                    # or fails these sit at the back rather than displacing
                    # a result the embedding actually chose.
                    score=0.0,
                )
            )
            added += 1
        if added:
            logger.info("exact-token match added %d passage(s) for %r",
                        added, query[:60])
        return hits

    def _asker(self, vector: list[float], depth: int):
        """One question's vector, as a search that can be narrowed to a
        speaker and to some recordings."""
        def _query(restrict: str | None, only: tuple[str, ...] = ()):
            kwargs = {
                "vector": vector,
                "top_k": depth,
                "namespace": self._namespace,
                "include_metadata": True,
            }
            clauses: list[dict] = []
            if restrict:
                said = {"speakers": {"$in": [restrict]}}
                # Every appearance on another show is his, labelled or
                # not. Five of the eighteen added on 22 Oct 2026 matched
                # his voice too weakly to be labelled, and this filter
                # hid them from every question that named him: "what did
                # ansem say on unchained" answered that no such
                # appearance existed.
                if restrict == GUEST_ON_EVERY_SHOW:
                    said = {"$or": [said, {"show": {"$exists": True}}]}
                clauses.append(said)
            if only:
                clauses.append({"episode_id": {"$in": list(only)}})
            if clauses:
                kwargs["filter"] = (clauses[0] if len(clauses) == 1
                                    else {"$and": clauses})
            return self.index.query(**kwargs)

        async def ask(restrict: str | None, only: tuple[str, ...] = (),
                      within: float | None = None):
            # Bounded like the upsert above, and for the same
            # half-open-socket reason. A read is the more dangerous case:
            # it is on the request path and holds a thread from the bounded
            # to_thread pool while it hangs.
            limit = self._settings.pinecone_read_timeout_seconds
            return await asyncio.wait_for(
                asyncio.to_thread(_query, restrict, only),
                timeout=min(within, limit) if within else limit,
            )

        return ask

    async def _retrieve(self, query: str, top_k: int,
                        only_episode: str | None = None) -> list[PodcastHit]:
        # `only_episode` is one episode's id: the browser extension asks about
        # the recording the reader is watching, and an answer from a
        # different show is no answer to that. Every search below is
        # filtered to it, and the pool is checked again before ranking.
        scope = (only_episode,) if only_episode else ()
        # If the question names a host, search what that host actually
        # said. Without this the ranking is decided by topic alone, and
        # for "what did banks say about solana" the six best Solana
        # passages are all Ansem's — he has 361 Solana segments to Banks's
        # 117. The model then reports, correctly and uselessly, that it
        # cannot find Banks discussing Solana. It was reading the wrong
        # six passages.
        #
        # A metadata filter, not a re-ranking trick: the embeddings are
        # untouched and the same vector search runs, over the subset of
        # passages where that person speaks.
        speaker = host_named_in(query)
        # And if it is about now, search now. Cleared first, so a question
        # that is not about now never inherits the last one's dates.
        _ABOUT_NOW.set(None)
        # One episode is one date, so there is nothing to be newer than.
        _BY_SUBJECT.set(None if only_episode
                        or recency.window_days(query) is not None
                        else _BySubject())
        now = None if only_episode else await self._about_now(query)
        # Cached, retry-on-rate-limit query embedding — repeat queries are
        # free and a rate-limited one backs off instead of hard-failing.
        vector = await embed_query(
            self._voyage,
            query,
            model=self._settings.voyage_model,
            dimension=self._settings.embedding_dimension,
        )

        # Pull a wider candidate set when reranking is on; the reranker
        # narrows it back down to top_k by actual relevance.
        fetch_k = (
            max(self._settings.rerank_candidates, top_k)
            if self._settings.rerank_model
            else top_k
        )

        ask = self._asker(vector, fetch_k)

        fresh, response = None, None
        if now:
            # The newest recordings first. The same search in a smaller
            # place: asked what Ansem picked "this week", the passage from
            # that week's show was in the results and five older ones
            # outranked it.
            try:
                fresh, response = await self._newest_on(query, speaker, ask, now)
            except Exception as exc:                            # noqa: BLE001
                # Looking in the newest recordings first makes an answer
                # better. It must never be the reason there is none: one
                # of its searches hung on a dead socket and the question
                # came back as an error, when the search below would have
                # answered it.
                logger.warning("could not look in the newest recordings of "
                               "%r first (%s) — searching the whole archive",
                               self._namespace, type(exc).__name__)
                fresh, response = None, None
        if response is None:
            # Not about now, or nothing recent could be placed. Searched
            # across everything, as before, and nothing tells the model
            # the excerpts are recent, because they are not.
            fresh = None
            response = await ask(speaker, scope)
            # Ask again unfiltered when the filter found nothing worth
            # having. Only half the archive carries speaker labels, so a
            # question about a host whose passages are all unlabelled
            # would otherwise return nothing at all — worse than the
            # topic-ranked answer it replaces.
            if speaker and len(getattr(response, "matches", []) or []) < 3:
                logger.info("speaker filter for %r returned too little — "
                            "falling back to the whole archive", speaker)
                response = await ask(None, scope)
        hits: list[PodcastHit] = []
        for match in response.matches:
            if match.score < self._settings.retrieval_min_score:
                continue
            hits.append(_hit(match))

        # Exact-token candidates, added to the pool the reranker scores.
        #
        # Strictly additive by design. This never reorders, never drops, and
        # never overrides the vector search — it can only put one more
        # passage in front of the reranker, which is far better at judging
        # relevance than any keyword rule. A rare name or number is one word
        # in four hundred and barely moves an embedding, so the passage that
        # literally contains it can rank below passages merely about the same
        # subject: "who made 54 million on the drop" missed a line reading
        # "54 million dollars on the drop".
        before = len(hits)
        # Not for one episode. The word index points across the whole
        # archive and its candidates are fetched from Pinecone by id, so
        # nearly every read would be thrown away by the filter below, and
        # reads are the budget that ran out on 19 Oct 2026. One episode is
        # a few dozen passages, which the vector search above already
        # ranks nearly whole.
        if not only_episode:
            hits = await self._add_exact_matches(query, hits)
        if only_episode:
            hits = [h for h in hits if h.episode_id == only_episode]
        if fresh:
            # The word index knows nothing about dates. A rare word from
            # the question, said in May, does not belong in an answer
            # about this week.
            current = set(fresh.ids)
            hits = hits[:before] + [h for h in hits[before:]
                                    if h.episode_id in current]
            _ABOUT_NOW.set(fresh)
        exact = hits[before:]

        # Rerank by actual relevance (falls back to vector order on failure).
        keep = top_k
        if self._settings.rerank_model and len(hits) > top_k:
            # Title first, same as at ingest. Reranking the transcript
            # alone throws away the title signal the embedding just
            # used, so an episode found *because* of its title gets
            # demoted by the stage meant to improve the ordering.
            candidates = hits
            # Spelled right for the reranker too. It scores words, so
            # "Zeke to 10,000" ranked nowhere for "zec 10k" even after the
            # exact-word index had put that passage in the pool.
            docs = [f"{h.title}\n\n{names.fix(h.text)[0]}" for h in candidates]
            order = await rerank_order(
                self._voyage, query, docs,
                top_k=top_k, model=self._settings.rerank_model,
            )
            if order is not None:
                hits = [candidates[i] for i in order]

                # A deep candidate set reaches passages a shallow one
                # cannot -- the line naming who sold their entire ETH
                # position sits at rank 44 -- but reranking the deep set
                # alone loses answers the shallow one got right, because
                # positions two to six fill with passages merely about
                # the same subject and evict the specific one.
                #
                # Sequencing the two does nothing: reranking is a total
                # order, so narrowing fifty to twelve and reranking those
                # twelve gives back the same six. Measured, not assumed.
                # Combining them is what changes anything, because then
                # neither set has to win the same slots.
                narrow = self._settings.rerank_narrow_pool
                if narrow and len(candidates) > narrow:
                    shallow = await rerank_order(
                        self._voyage, query, docs[:narrow],
                        top_k=top_k, model=self._settings.rerank_model,
                    )
                    if shallow is not None:
                        # Indices address `candidates`, which is the order
                        # before the deep rerank rewrote `hits`.
                        def key(h: PodcastHit) -> tuple[str, float]:
                            return (h.episode_id, h.start_seconds)

                        deep = hits[:top_k]
                        seen = {key(h) for h in deep}
                        extra = [candidates[i] for i in shallow
                                 if key(candidates[i]) not in seen]
                        hits = deep + extra
                        # The union is pointless if the caller's slice
                        # throws it away again.
                        keep = len(deep) + len(extra)
        final = _prefer_seekable(hits)[:keep]
        return final + self._said_it(query, exact, final)

    async def with_newer(self, query: str,
                         hits: list[PodcastHit]) -> list[PodcastHit]:
        """These passages, and what was said about it since the last of them.

        A step of its own because the front door searches every archive to
        find the one that knows, and only that one is worth asking again:
        done in all of them, each question would read twice as much.
        """
        about_now = recency.window_days(query) is not None
        _BY_SUBJECT.set(None if about_now else _BySubject())
        try:
            newer = await self._newer_word(query, hits)
        except Exception as exc:                                # noqa: BLE001
            # The answer is already in hand. Failing to look for a newer
            # one must not cost it.
            logger.warning("could not look for anything newer in %r (%s)",
                           self._namespace, type(exc).__name__)
            return hits
        return self._own_view(query, hits + newer) if newer else hits

    # How many newer passages that never say the word are read anyway, for
    # the ones the captions got wrong.
    _UNSAID = 20

    async def _newer_word(self, query: str,
                          have: list[PodcastHit]) -> list[PodcastHit]:
        """What was said about it after the newest passage already found.

        A search by meaning has no idea when anything was said. Asked what
        Ansem said about NVIDIA, it returned May and October, and the two
        shows since were never mentioned (14 Dec 2026). So the recordings
        newer than everything found are asked the same question, and at
        most recency.NEWER of their passages are added.

        In the named host's own voice, when one is named. Never without
        his label: a newer line nobody has put a name to is how a guest's
        words end up as his.

        Costs one search and one reranker call, on questions a newer
        recording could change.
        """
        find_shelf = getattr(self, "_shelf", None)
        if not have or find_shelf is None or not self._settings.rerank_model:
            return []
        newest = max((h.published_at or "" for h in have), default="")
        if not newest:
            return []
        shelf = await find_shelf()
        people = tuple({str(r.get("subject") or "") for r in shelf} - {""})
        if not recency.wants_newer(query, people):
            return []
        ids = recency.newer_than(recency.named(shelf, query), newest)
        if not ids:
            return []
        # The same vector the first search used; it is kept.
        vector = await embed_query(
            self._voyage, query, model=self._settings.voyage_model,
            dimension=self._settings.embedding_dimension)
        ask = self._asker(vector, self._settings.rerank_candidates)
        response = await ask(host_named_in(query), ids, self._NOW_WITHIN)
        subject = recency.subject_of(query, people)
        newer, rest = [], 0
        for hit in (_hit(m) for m in getattr(response, "matches", []) or []
                    if m.score >= self._settings.retrieval_min_score):
            # All that say the word, however far down: one line about
            # NVIDIA in a minute about the market came 27th. Of the ones
            # that do not, only the nearest few can be near enough.
            if not recency.says(hit.text, subject):
                rest += 1
                if rest > self._UNSAID:
                    continue
            newer.append(hit)
        if not newer:
            return []

        # Each passage read whole, then the lines around the subject read
        # on their own, in one call. Like is compared with like.
        pool = have + newer
        whole = [f"{h.title}\n\n{names.fix(h.text)[0]}" for h in pool]
        lines = [names.fix(recency.around(h.text, subject))[0] for h in pool]
        near = [i for i, text in enumerate(lines) if text]
        read = await rerank_scores(
            self._voyage, query, whole + [lines[i] for i in near],
            model=self._settings.rerank_model)
        if not read:
            return []
        close = dict(zip(near, read[len(pool):], strict=True))
        best = max(read[:len(have)])
        if best < recency.ON_SUBJECT:
            return []
        best_lines = max((s for i, s in close.items() if i < len(have)),
                         default=0.0) or best

        def share(i: int) -> float:
            return max(read[i] / best, close.get(i, 0.0) / best_lines)

        picked = recency.newer_word(
            [(h.episode_id, (h.published_at or "")[:10],
              recency.says(h.text, subject), share(len(have) + n))
             for n, h in enumerate(newer)])
        if picked:
            logger.info("%r was also talked about since %s — adding %s",
                        query[:60], newest[:10],
                        ", ".join(f"{newer[i].published_at} "
                                  f"{newer[i].timestamp}" for i in picked))
        added = [newer[i] for i in picked]
        _BY_SUBJECT.set(_BySubject(tuple(subject), tuple(
            (h.episode_id, h.start_seconds) for h in added)))
        return added

    # How many passages that literally say a rare word from the question are
    # kept even when the reranker would cut them. Two: enough for the line
    # and its neighbour, too few to crowd out what the reranker chose.
    _SAID_IT_SLOTS = 2

    def _said_it(self, query: str, exact: list[PodcastHit],
                 final: list[PodcastHit]) -> list[PodcastHit]:
        """Exact matches the reranker cut, when they say the asked-for word.

        The reranker reads each passage with its episode title in front,
        which is right for finding an episode by name and wrong inside one
        whose title matches the question. Asked "what did ThreadGuy say
        about the Anthropic S-1", it scored "Malcolm, you think I wasn't
        going to notice?" at 0.805, because that minute is short and sits
        under the title "Anthropic S-1 is UHHH", and cut the minute where
        he reads the leaked filing's numbers out (0.656). The term index
        had found that minute; the cut threw it away.

        Only added, never swapped in: everything the reranker chose stays,
        in its order. Only passages whose words, not their title, hold a
        rare token from the question, in the term index's own ranking.
        """
        wanted = set(self._terms.terms_in(query))
        if not wanted or not exact:
            return []
        kept = {(h.episode_id, h.start_seconds) for h in final}

        def times_said(hit: PodcastHit) -> int:
            return sum(1 for w in words(hit.text or "") if w in wanted)

        # Most mentions first, the index's ranking breaking ties: inside
        # the S-1 stream twenty minutes say "S1" once in passing, and the
        # one reading the filing out says it five times.
        said = [h for h in exact
                if (h.episode_id, h.start_seconds) not in kept and times_said(h)]
        said.sort(key=times_said, reverse=True)
        return said[:self._SAID_IT_SLOTS]

    @staticmethod
    def _format(hits: list[PodcastHit], *,
                stamp_lines_with_source: bool = False,
                about: str | None = None,
                guests_from_title: bool = False) -> str:
        if not hits:
            return "<excerpts>\n(nothing indexed matched this query)\n</excerpts>"
        # Chronological, so a topic reads in the order it was discussed.
        # Relevance order is what the hit list shows the user; the model
        # needs the timeline. Undated excerpts sort last rather than
        # inventing a position for them.
        hits = sorted(hits, key=lambda h: (h.published_at is None,
                                           h.published_at or "", h.start_seconds))
        # Transcript text/titles are untrusted third-party captions. XML-escape
        # them so a crafted window can't forge a closing </excerpt> tag and
        # break out of the data region the system prompt treats as grounding.
        blocks = [
            f"<excerpt episode={quoteattr(h.title)} at={quoteattr(h.timestamp)}"
            + (f" aired={quoteattr(h.published_at)}" if h.published_at else "")
            # The one string to cite this recording by, so nothing has to
            # be inferred from the title or the date.
            + f" source={quoteattr(source_label(h.title, h.published_at))}"
            # Which hosts were detected speaking in this passage. Held in
            # the index since the labelling run, returned to the browser,
            # and until now never shown to the model -- which was being
            # asked by rules 5b-5d to attribute from name prefixes that
            # appear in none of the 91,190 lines. With nothing to attribute
            # from, every host-named question could only resolve one way:
            # "banks on polymarket" refused on eleven good hits, one of
            # them Banks explaining Polymarket for four minutes.
            + (f" voices={quoteattr(', '.join(h.speakers))}"
               if h.speakers else "")
            # Only the ThreadGuy archive asks for this: see title_guests.
            + (f" guests={quoteattr(', '.join(title_guests(h.title)))}"
               if guests_from_title and title_guests(h.title) else "")
            # Prefer the per-line timestamped copy so the model can cite the
            # line it used. Falls back to the plain text for anything
            # indexed before that field existed.
            # Spelled right before the model reads it, not only after it
            # answers: it cannot connect "Zeke to 10,000" to a question about
            # Zcash, and it quotes "Salana" under a host's name. The bot also
            # fixes its finished reply; the site never did.
            + f">\n{names.fix(_sectioned(h, stamp_lines_with_source, about))[0]}"
            + "\n</excerpt>"
            for h in hits
        ]
        return "<excerpts>\n" + "\n\n".join(blocks) + "\n</excerpts>"

    REFUSAL_ANSWER = REFUSAL_ANSWER  # class alias for callers

    def _build_request(self, query: str, hits: list[PodcastHit],
                       instruction: str | None = None,
                       model: str | None = None) -> dict:
        # A search answer is short and grounded — keep the request minimal
        # and fast. Config knobs are model-specific, so add them per family:
        #  - Haiku 4.5: no `effort` (400s) and no thinking → cheapest/fastest
        #  - Sonnet 5 / Opus 4.6+: effort + thinking disabled
        #  - Fable 5: thinking always on (omit), plus refusal fallback
        # Per call, so the bot can answer on a different model from the
        # page without a second index: the page stays on the fast one and
        # the bot, where nobody watches a spinner, can use the stronger.
        model = model or self._settings.search_model
        request: dict = {
            "model": model,
            "max_tokens": _answer_budget(model, self._settings.search_max_tokens),
            "system": [
                {"type": "text",
                 "text": getattr(self, "_system_prompt", SYSTEM_PROMPT),
                 "cache_control": {"type": "ephemeral"}}
            ],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        # Not stamped per line. That was tried, on a
                        # misreading: the model was NOT confusing the
                        # recordings -- it named the right one and the
                        # LINK went to the wrong one, because two episodes
                        # seven years apart both have a line at 35:08 and
                        # cited_hit matched on the timestamp alone. Fixed
                        # there. Stamping every line only taught the model
                        # to echo "[2021 Lex Fridman #252 · 28:08]" into
                        # the reply itself.
                        {"type": "text",
                         "text": self._format(
                             hits, about=speaker_asked_about(query, hits),
                             guests_from_title=(
                                 self._namespace in HOSTED_CHANNELS))},
                        {"type": "text", "text": query,
                         "cache_control": {"type": "ephemeral"}},
                        # Per-surface style, added to the user turn rather
                        # than the system prompt so SYSTEM_PROMPT's bytes —
                        # and therefore its cache entry — stay identical
                        # across every caller.
                        *([{"type": "text", "text": instruction}]
                          if instruction else []),
                        # Last: whether these very excerpts are the recent
                        # ones, or were picked by subject and prove
                        # nothing about what is newest. Read off the
                        # search that produced them.
                        *([{"type": "text", "text": note}]
                          if (note := _dates_note(hits)) else []),
                    ],
                }
            ],
        }
        if model.startswith("claude-fable"):
            request["betas"] = ["server-side-fallback-2026-06-01"]
            request["fallbacks"] = [
                {"model": self._settings.anthropic_fallback_model}
            ]
        elif "haiku" not in model:
            # Opus 4.6+ / Sonnet 5 support effort + adaptive thinking; a
            # grounded summary needs no reasoning, so thinking off + low.
            request["output_config"] = {"effort": self._settings.search_effort}
            request["thinking"] = {"type": "disabled"}
        return request

    def _record(self, model: str, usage) -> None:
        """Book one model call. Accounting must never break a search."""
        if self._ledger is None or usage is None:
            return
        try:
            self._ledger.record(self.SURFACE, model, {
                "input_tokens": getattr(usage, "input_tokens", 0),
                "output_tokens": getattr(usage, "output_tokens", 0),
                "cache_read_input_tokens":
                    getattr(usage, "cache_read_input_tokens", 0),
                "cache_creation_input_tokens":
                    getattr(usage, "cache_creation_input_tokens", 0),
            })
        except Exception as exc:  # noqa: BLE001
            logger.warning("usage accounting failed: %s", exc)

    async def retrieve(self, query: str, top_k: int | None = None,
                       episode_id: str | None = None,
                       newer: bool = True) -> list[PodcastHit]:
        """The passages an answer is written from.

        `newer=False` leaves out the look for what was said since, for a
        caller comparing archives; it calls with_newer on the one it picks.
        """
        hits = self._own_view(query, await self._retrieve(
            query, top_k or self._settings.retrieval_top_k,
            only_episode=episode_id))
        if newer and not episode_id:
            hits = await self.with_newer(query, hits)
        return hits

    def _own_view(self, query: str, hits: list[PodcastHit]) -> list[PodcastHit]:
        if self._namespace in HOSTED_CHANNELS:
            return host_view_only(query, hits, HOSTED_CHANNELS[self._namespace])
        return hits

    async def search(
        self, query: str, top_k: int | None = None,
        instruction: str | None = None,
        model: str | None = None,
        episode_id: str | None = None,
    ) -> PodcastSearchResponse:
        """Answer `query` from the index, or from one episode of it.

        `instruction` adds a per-surface style note for the model only. It is
        deliberately not part of `query`: the query is what gets embedded,
        and appending prose to it dilutes the vector and changes what comes
        back — measured, on this corpus, as the difference between finding a
        guest and missing them.
        """
        hits = await self.retrieve(query, top_k, episode_id=episode_id)
        primary, route, can_fall_back = self._llm()
        request = self._build_request(query, hits, instruction, model=model)
        try:
            response = await primary.with_options(
                timeout=self._settings.search_timeout_seconds
            ).beta.messages.create(**request)
            _served(route)
        except Exception as exc:                              # noqa: BLE001
            if not can_fall_back:
                raise
            self._proxy_broke(exc)
            response = await self._fallback.with_options(
                timeout=self._settings.search_timeout_seconds
            ).beta.messages.create(**request)
            _served("fallback")
        self._record(response.model, response.usage)
        if response.stop_reason == "max_tokens" and not any(
                getattr(b, "type", "") == "text" and getattr(b, "text", "")
                for b in (response.content or [])):
            # Reasoned to the limit and wrote nothing. Said out loud,
            # because downstream it is just an empty answer, and the bot
            # reads an empty answer as nothing to say and goes quiet.
            logger.warning("%s ran out of tokens before writing a word "
                           "(%d used)", response.model,
                           getattr(response.usage, "output_tokens", 0))
        if response.stop_reason == "refusal":
            return PodcastSearchResponse(
                answer=self.REFUSAL_ANSWER, hits=[],
                model=response.model, refused=True,
            )
        answer = "".join(
            b.text for b in response.content if b.type == "text"
        )
        # Same repair the stream above does, so the two endpoints cannot
        # disagree about what the answer to a question is. A real refusal
        # cites nothing and is left whole.
        answer, removed = hedging.strip_denial(answer)
        if removed:
            logger.info("dropped a denial the answer contradicts: %r",
                        removed[:80])
        # "On the most recent one (Oct 28, 2026)", about a subject two later
        # shows had covered. Only when the passages were picked by subject.
        if _BY_SUBJECT.get() is not None:
            answer, claims = recency.plain_dates(answer)
            if claims:
                logger.info("dropped a claim to be the newest: %s",
                            "; ".join(claims)[:120])
        # A trading question gets its decline from here, not from the
        # prompt. Measured on the MCG service: told not to relay a buy or
        # sell call, the model complied five times in six. The answer
        # still follows -- what was said is worth knowing on a show about
        # markets -- but the framing is not left to a model that gets it
        # right most of the time.
        if self.wants_a_call(query) and not already_declines(answer):
            logger.info("market-call question — prefixing the decline")
            answer = f"{MARKET_CALL_PREFIX}\n\n{answer}"
        return PodcastSearchResponse(answer=answer, hits=hits, model=response.model)

    # How much of the opening to hold before deciding. Every denial this has
    # ever produced announces itself in the first fifteen characters -- "I
    # couldn't find", "I don't see", "There is no specific" -- so the whole
    # first sentence is far more than is needed to tell them apart, and
    # waiting for one delayed every answer that was never broken. Sixty-four
    # characters is about a fifth of a second of tokens.
    _DENIAL_PEEK_CHARS = 64

    async def answer_stream(self, query: str, hits: list[PodcastHit]):
        """Yield answer text deltas for already-retrieved hits (SSE path).

        An answer that opens by denying what it then goes on to say is held
        back and repaired before any of it is shown. The X bot has done this
        since hedging.py existed, but it ran only there, so the website —
        the surface people are actually sent to — still opened with "I
        couldn't find that in the episodes I've indexed" and then answered
        the question underneath it. A reader takes the first line and
        scrolls.

        It cannot be fixed after the fact here the way it is on X, because
        the denial has already been streamed by the time the contradicting
        citation arrives. So the opening is examined first, and only an
        answer that starts with a denial waits for the rest before anything
        is sent. Every other answer streams exactly as it did.
        """
        primary, route, can_fall_back = self._llm()
        request = self._build_request(query, hits)

        # Opening the stream is where a broken proxy shows itself — a bad
        # token, an empty balance, nothing listening. Falling back here is
        # safe because not a byte has reached the reader yet, and it only
        # happens at all when the owner has armed it. Once text is flowing
        # the offer is withdrawn: restarting mid-answer would repeat what
        # is on screen or splice two answers together, and a visible
        # failure beats a quiet lie.
        try:
            opener = primary.with_options(
                timeout=self._settings.search_timeout_seconds
            ).beta.messages.stream(**request)
            entered = await opener.__aenter__()
            _served(route)
        except Exception as exc:                              # noqa: BLE001
            if not can_fall_back:
                raise
            self._proxy_broke(exc)
            opener = self._fallback.with_options(
                timeout=self._settings.search_timeout_seconds
            ).beta.messages.stream(**request)
            entered = await opener.__aenter__()
            _served("fallback")

        opening = ""
        decided = False        # have we judged the opening yet?
        holding = False        # opened with a denial, so buffer it all
        buffer = ""

        async with contextlib.AsyncExitStack() as guard:
            guard.push_async_exit(opener)
            stream = entered
            async for text in stream.text_stream:
                if not decided:
                    opening += text
                    # Whichever comes first. A short answer that ends before
                    # sixty-four characters still gets judged, by the branch
                    # after the loop.
                    if not (len(opening) >= self._DENIAL_PEEK_CHARS
                            or _SENTENCE_BREAK.search(opening)):
                        continue
                    decided = True
                    if hedging.opens_with_denial(opening):
                        holding, buffer = True, opening
                    else:
                        yield opening
                    continue
                if holding:
                    buffer += text
                else:
                    yield text

            if not decided:
                # The whole answer was shorter than one sentence.
                decided, buffer = True, opening
                holding = hedging.opens_with_denial(opening)
                if not holding:
                    yield opening

            if holding:
                repaired, removed = hedging.strip_denial(buffer)
                if removed:
                    logger.info("dropped a denial the answer contradicts: %r",
                                removed[:80])
                yield repaired

            final = await stream.get_final_message()
        self._record(final.model, final.usage)
        if final.stop_reason == "refusal":
            yield "\x00REFUSAL\x00"
