"""Pydantic models shared across the API, retriever, and agent layers."""

import re
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, Field, computed_field, field_validator

# Ceiling on a replayed conversation, summed across turns. See the validator
# on ChatRequest.history for why the per-turn limits were not enough.
MAX_HISTORY_CHARS = 60_000


class SourceType(StrEnum):
    """The three unstructured corpora the concierge is grounded in."""

    DOCS = "docs"          # Markdown product documentation
    PODCAST = "podcast"    # "Market Bubble" episode transcripts
    TWEET = "tweet"        # Scraped tweets (e.g. @blknoiz06, @bullpen)


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., max_length=16000)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    # Prior turns of the conversation; the API layer is stateless so the
    # client replays history. Keeping history byte-identical between turns
    # is what lets the prompt cache pay off.
    history: list[ChatTurn] = Field(default_factory=list, max_length=40)
    # Optional metadata pre-filter, e.g. {"source_type": "docs"} to answer
    # only from documentation, or {"episode": "ep-42"}.
    filters: dict[str, str | int | bool] | None = None
    session_id: str | None = None
    # Ask for a chat-sized answer. Chat clients set this; the web page
    # does not, because it has room to read a thorough one.
    brief: bool = False

    @field_validator("history")
    @classmethod
    def _bound_total_history(cls, turns: list[ChatTurn]) -> list[ChatTurn]:
        """Cap the whole conversation, not just each turn.

        The per-field limits alone allowed 40 turns of 16,000 characters:
        640,000 characters, roughly 160k tokens, on every request. Input is
        billed per token, so that made a single caller's spend a function of
        what they chose to send rather than of the rate limit.

        Real clients are nowhere near it. The web page replays at most 20
        entries, the Discord bot 6, and an answer runs about 2,000 characters,
        so a genuine conversation is well under 60,000. Anything larger is a
        client bug or someone probing the bill.
        """
        total = sum(len(t.content) for t in turns)
        if total > MAX_HISTORY_CHARS:
            raise ValueError(
                f"history too large: {total} characters, limit {MAX_HISTORY_CHARS}"
            )
        return turns


class RetrievedChunk(BaseModel):
    id: str
    text: str
    score: float
    source_type: SourceType
    metadata: dict


class ChatResponse(BaseModel):
    answer: str
    sources: list[RetrievedChunk]
    model: str
    refused: bool = False
    usage: dict | None = None


class IngestDocument(BaseModel):
    """One raw document handed to the ingestion pipeline."""

    source_type: SourceType
    source_id: str                 # doc slug / episode id / tweet id
    text: str
    title: str | None = None
    author: str | None = None
    url: str | None = None
    published_at: str | None = None  # ISO 8601


# --- Market Bubble podcast search -----------------------------------------

class TranscriptSegment(BaseModel):
    """One timestamped line of a podcast transcript (as it comes out of a
    YouTube/Whisper caption file)."""

    t: float = Field(..., ge=0)   # start time in seconds
    text: str
    speaker: str | None = None


class Episode(BaseModel):
    """A Market Bubble episode with a timestamped transcript."""

    episode_id: str
    title: str
    url: str                       # base watch URL (YouTube/Spotify)
    platform: Literal["youtube", "spotify", "other"] = "youtube"
    published_at: str | None = None
    segments: list[TranscriptSegment]
    # Set for Ansem's appearances on other shows ("Unchained", "Empire"),
    # which sit in this archive as their own sub-category. None is Market
    # Bubble itself. They are counted, listed and token-mined apart from
    # the show, so "24 episodes" stays a statement about Market Bubble.
    show: str | None = None


def his_own(show: str | None) -> bool:
    """A video Ansem posted himself ("Ansem on X"), not a show he was a
    guest on: nobody hosts it, and every line in it is his."""
    return bool(show) and show.startswith("Ansem ")


class PodcastHit(BaseModel):
    """A retrieved transcript window, deep-linked to the moment in the episode."""

    episode_id: str
    title: str
    start_seconds: float
    timestamp: str                 # "14:32"
    deep_link: str                 # url that jumps to start_seconds
    text: str
    # The same passage with a timestamp on every line, used only when
    # building the excerpt a model answers from so it can cite the line it
    # actually used rather than where the passage began. Excluded from API
    # responses: it would double the payload to show a reader the same words
    # twice. Empty for vectors written before it existed.
    text_ts: str = Field(default="", exclude=True)
    # Who speaks in this passage, when it is known. Only the two hosts are
    # labelled — guests appear in one episode and cannot be identified by
    # recurrence — so an empty list means "not established", never "nobody
    # spoke". Sent to the browser on purpose: a card reading "Ansem · 9:37"
    # is worth more than a bare timestamp, and it is the only place the
    # speaker work is visible to somebody who never asks about a host.
    speakers: list[str] = Field(default_factory=list)
    # When the episode aired. Optional because episodes indexed before
    # dates were captured have none, and a missing date should degrade the
    # answer rather than drop the hit.
    published_at: str | None = None
    score: float

    @computed_field
    @property
    def end_seconds(self) -> float | None:
        """Where the passage's last line starts, from its per-line stamps.

        The page links a time inside an answer only when a returned passage
        covers it, which is the same rule the bot follows. start_seconds
        alone cannot say that: a passage runs minutes, and a time a little
        after one passage starts can belong to a different recording that
        happens to be at the same point. None when the vector predates
        per-line stamps, so the page can fall back to a nearness check.
        """
        stamps = _STAMP.findall(self.text_ts or "")
        if not stamps:
            return None
        total = 0
        for part in stamps[-1].split(":"):
            total = total * 60 + int(part)
        return float(total)


# One per transcript line, "[16:16]" or "[1:07:24]".
_STAMP = re.compile(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]")


class PodcastSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    top_k: int | None = None

    # A line of spaces was searched for and answered, at the cost of a
    # real question.
    @field_validator("query")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("ask a question")
        return value.strip()


class InterviewAskRequest(BaseModel):
    """A question on the MCG interviews page, to all of them or to one."""

    query: str = Field(..., min_length=2, max_length=600)
    interview: str | None = Field(default=None, max_length=120)
    # "Dig deeper": the interviews already in the answer, to look past.
    seen: list[Annotated[str, Field(max_length=120)]] | None = Field(
        default=None, max_length=300)

    @field_validator("query")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = " ".join(value.split())
        if len(value) < 2:
            raise ValueError("ask something")
        return value


class WrongAnswerRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=600)
    answer: str = Field(default="", max_length=6000)
    note: str = Field(default="", max_length=600)


class EpisodeAskRequest(BaseModel):
    """A question typed on one episode's page."""

    query: str = Field(..., min_length=1, max_length=300)

    @field_validator("query")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("ask a question")
        return value.strip()


class XAskRequest(BaseModel):
    """A question about one X post, from the browser extension.

    Tighter than a search: the box under a post is for a question, and
    500 characters is several. The post is digits and nothing else, so
    nothing a caller writes there reaches a filter or a file name.
    """

    post: str = Field(..., pattern=r"^[0-9]{5,25}$")
    question: str = Field(..., min_length=1, max_length=500)

    @field_validator("question")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("ask a question")
        return value.strip()


class QuoteCheckRequest(BaseModel):
    """A quote somebody is attributing to someone in this archive.

    Longer than a search query is allowed to be, because the thing being
    pasted is usually a whole screenshot's worth of text.
    """

    quote: str = Field(..., min_length=1, max_length=4000)


class PodcastSearchResponse(BaseModel):
    answer: str
    hits: list[PodcastHit]
    model: str
    refused: bool = False


class ClipRequest(BaseModel):
    """A viewer asking for a video of one moment.

    Bounds live in app.clipper (MIN/MAX_CLIP_SECONDS) and are enforced in
    the handler rather than here, so that a clip one second too long comes
    back as a sentence explaining the limit instead of a validation dump.
    """

    episode_id: str = Field(..., min_length=1, max_length=200)
    start: float = Field(..., ge=0)
    end: float = Field(..., gt=0)
