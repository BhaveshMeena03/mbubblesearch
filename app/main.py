"""API layer — asynchronous FastAPI server for the Bullpen Concierge.

Endpoints:
    POST /v1/chat         -> full JSON response with sources + usage
    POST /v1/chat/stream  -> Server-Sent Events token stream
    POST /v1/ingest       -> (internal) push documents into the vector DB
    GET  /healthz         -> liveness probe
"""

import asyncio
import contextlib
import gzip
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import random
import re
import time
from collections import Counter, deque
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from html import escape as html_escape
from pathlib import Path
from urllib.parse import quote_plus

import anthropic
import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pinecone.errors import exceptions as pinecone_error
from voyageai import error as voyage_error

from . import (
    attribution,
    call_prices,
    egress,
    episode_pages,
    first_pages,
    first_said,
    longtail,
    longtail_prices,
    market,
    mcg_on_x,
    mcg_transcript,
    og_card,
    quotes,
    recency,
    said,
    seo,
    sources,
    x_posts,
    x_videos,
)
from . import calls as on_air_calls
from . import guests as guest_pages
from . import mcg_guests as mcg_guest_index
from . import mcg_interviews as own_words
from . import polymarket as ticker_markets
from . import posts as posts_page
from .agent import REFUSAL_MESSAGE, ConciergeAgent
from .answer_cache import AnswerCache, make_key
from .assets import aggregate as aggregate_assets
from .assets_store import AssetStore
from .clawpump import NAMESPACE as CLAWPUMP_NAMESPACE
from .clawpump import ClawPumpAgent
from .clipper import (
    MAX_CLIP_SECONDS,
    MIN_CLIP_SECONDS,
    ClipService,
    ffmpeg_available,
)
from .config import get_settings, redact
from .dedupe import canonical_episode_ids, episode_number, group_by_show
from .ingest import IngestionPipeline
from .podcast import REFUSAL_ANSWER as PODCAST_REFUSAL
from .podcast import (
    PodcastIndex,
    _timestamp,
    inference_routes,
    recall,
    streamer_prompt,
    when_found,
)
from .posts import PostsIndex
from .questions import QuestionLog
from .retriever import Retriever
from .schemas import (
    ChatRequest,
    ChatResponse,
    ClipRequest,
    Episode,
    EpisodeAskRequest,
    IngestDocument,
    InterviewAskRequest,
    PodcastHit,
    PodcastSearchRequest,
    PodcastSearchResponse,
    QuoteCheckRequest,
    RetrievedChunk,
    WrongAnswerRequest,
    XAskRequest,
    his_own,
)
from .security import (
    RateLimiter,
    daily_budget,
    global_rate_limit,
    per_client_daily,
    public_rate_limit,
    require_admin,
)
from .summaries import SHIPPED as SUMMARIES_FILE
from .summaries import SummaryStore, load_shipped
from .traffic import Traffic
from .usage import UsageLedger, writable_path
from .youtube_map import broadcast_of, upload_of, youtube_first, youtube_moment

logging.basicConfig(level=logging.INFO)


class _RedactProxyToken(logging.Filter):
    """Keep the inference proxy's token out of the logs.

    usepod authenticates with a token in the URL PATH, and httpx logs every
    request line at INFO — so the first live request wrote a working
    credential into Render's log history, where it stays. Anything holding
    it can spend the balance.

    Filtering here rather than silencing httpx: the request lines are how
    you tell which route answered, and a filter catches whatever else
    decides to log a URL later. Applied to the root handler so it covers
    every logger in the process, and to the record's args as well as its
    message, because "%s" formatting keeps the URL in args until render.

    That version had three ways past it, found on 30 Oct 2026 by logging
    an httpx error the way production would: the traceback that
    logger.exception() prints, uvicorn's own "Exception in ASGI
    application" (uvicorn's loggers have their own handlers, so a filter
    on the root's never saw them), and an exception passed as an argument,
    whose repr carries the URL and is not a string. So this renders the
    whole record, traceback included, and redacts what renders. And it is
    installed as the record factory rather than on a handler, so every
    record from every logger passes through it, whoever prints it.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn's access formatter unpacks record.args itself and breaks
        # on anything else, and a request line is the caller's own text:
        # it cannot carry our token.
        if record.name == "uvicorn.access":
            return True
        try:
            message = record.getMessage()
        except Exception:                                   # noqa: BLE001
            return True     # a bad format string is logging's to report
        clean = redact(message)
        if clean != message:
            record.msg, record.args = clean, None
        if record.exc_info and not record.exc_text:
            record.exc_text = redact(
                logging.Formatter().formatException(record.exc_info))
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


_new_record = logging.getLogRecordFactory()


def _redacted_record(*args, **kwargs) -> logging.LogRecord:
    record = _new_record(*args, **kwargs)
    _RedactProxyToken().filter(record)
    return record


logging.setLogRecordFactory(_redacted_record)
logger = logging.getLogger(__name__)

# Lightweight usage counters (in-memory: reset on restart/redeploy — good
# enough for "is anyone using this?"). Structured log lines below are the
# durable record; grep the host's logs for ANALYTICS.
STATS: dict = {
    "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
    "podcast_searches": 0,
    "concierge_chats": 0,
    "episode_summary_views": 0,
    "asset_dashboard_views": 0,
    "asset_detail_views": 0,
    "mcg_asset_dashboard_views": 0,
    "mcg_asset_detail_views": 0,
    "threadguy_asset_dashboard_views": 0,
    "threadguy_asset_detail_views": 0,
    "mcg_clips_requested": 0,
    "unanswered_chats": 0,
    "refusals": 0,
}


# The same events, kept per day across deploys (see app/traffic.py). Built
# here so _track can reach it from anywhere; connected to Pinecone at
# startup, and a no-op until then.
TRAFFIC = Traffic()


def _track(kind: str, **fields) -> None:
    STATS[kind] = STATS.get(kind, 0) + 1
    TRAFFIC.event(kind)
    logger.info("ANALYTICS %s", json.dumps({"event": kind, **fields}))


def _refund_budgets(request: Request) -> None:
    """A request that turned out to cost nothing gives back both of the
    slots it took: its client's and the day's."""
    per_client_daily.refund(request)
    daily_budget.refund()


# Feedback loop: the questions the concierge could NOT answer from the
# knowledge base. This is the list of docs to write next — the single most
# useful signal for improving a support agent over time. Bounded ring buffer;
# the durable record is the "ANALYTICS kb_gap" log lines.
GAPS: deque = deque(maxlen=200)

# Heuristic markers for the agent's tier-3 fallback — when it answers but
# admits it can't ground an operational specific (see the system prompt's
# "say you don't have that information" instruction). Kept deliberately narrow
# to avoid flagging normal answers that happen to contain these words.
_UNKNOWN_MARKERS = (
    "don't have that information",
    "do not have that information",
    "don't have specific",
    "don't have information on",
    "couldn't find that",
    "could not find that",
    "i don't have details",
    "contact official bullpen support",
    "official bullpen support channels",
    "reach out to official",
)


def _looks_unanswered(answer: str) -> bool:
    a = answer.lower()
    return any(marker in a for marker in _UNKNOWN_MARKERS)


def _record_gap(query: str, reason: str) -> None:
    """reason: 'no_context' (retriever found nothing) or 'low_confidence'
    (answered but couldn't ground an operational specific)."""
    STATS["unanswered_chats"] += 1
    record = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "query": query[:300],
        "reason": reason,
    }
    GAPS.append(record)
    logger.info("ANALYTICS %s", json.dumps({"event": "kb_gap", **record}))


def _classify_outcome(query: str, chunks: list, answer: str, refused: bool) -> None:
    """Record a KB gap when the concierge couldn't help. A safety *refusal*
    is the guardrail working, not a missing doc, so it's counted separately
    and never treated as a gap."""
    if refused:
        STATS["refusals"] += 1
        return
    if not chunks:
        _record_gap(query, "no_context")
    elif _looks_unanswered(answer):
        _record_gap(query, "low_confidence")


async def _run_x_bot(app: FastAPI, settings) -> None:
    """Poll mentions forever, answering what is new.

    Runs beside the web app and must never take it down with it, so every
    error is caught and the loop keeps its cadence. The two it names are the
    ones that are expected rather than exceptional: an empty credit balance
    is a fact about billing, and a cancelled task is a shutdown.
    """
    from app.x_api import OutOfCreditsError, XClient, XCredentials
    from app.x_bot import STATE_PATH, MentionBot, load_guest_windows, load_highlights

    beat = app.state.x_bot_heartbeat
    beat.enabled = True
    beat.poll_seconds = settings.x_bot_poll_seconds
    beat.highlights = len(load_highlights())

    bot = MentionBot(
        XClient(
            XCredentials(settings.x_api_key, settings.x_api_secret,
                         settings.x_access_token, settings.x_access_secret),
            bot_user_id=settings.x_bot_user_id,
        ),
        app.state.podcast,
        # The Musk archive the page already uses, handed to the bot as
        # well rather than built a second time. It is None when nothing is
        # loaded, and the bot treats that as "answer from the show", so a
        # deploy with an empty second corpus behaves exactly as before.
        #
        # The bot routes per mention (see corpus_for) and the broadcast
        # wins every tie, so this can only add answers to questions the
        # show cannot answer. It never changes what a Market Bubble
        # question returns.
        elon_index=getattr(app.state, "elon", None),
        tradfi_index=getattr(app.state, "tradfi", None),
        # And the MCG archive, from its own Pinecone index. Routed by
        # project name -- corpus_for reads the 341 names off the shipped
        # episode index -- and the broadcast still wins every tie, so
        # "what did ansem say about clawpump" stays on the show.
        mcg_index=getattr(app.state, "mcg", None),
        # ThreadGuy's streams and interviews. Routed when a mention names
        # him, or asks in one of his threads without naming anything else.
        threadguy_index=getattr(app.state, "threadguy", None),
        # rasmr's, by the same two rules: his name or @rasmr_eth, or a
        # bare question in one of his threads.
        rasmr_index=getattr(app.state, "rasmr", None),
        # Each streamer's own archive that started (STREAMERS). Never a
        # shelf for anybody else's question: see streamer_for.
        streamers={who: {**STREAMERS[who], "index": index}
                   for who, index in getattr(app.state, "streamers", {}).items()},
        # What Ansem wrote on X. Asked only when the question is about what
        # he posted: see asks_for_his_posts.
        posts_index=getattr(app.state, "posts", None),
        elon_posts_index=getattr(app.state, "elon_posts", None),
        daily_reply_cap=settings.x_bot_daily_reply_cap,
        per_thread_cap=settings.x_bot_per_thread_cap,
        include_links=settings.x_bot_include_links,
        contract_address=settings.x_bot_contract_address,
        token_label=settings.x_bot_token_label,
        daily_spend_cap_usd=settings.x_bot_daily_spend_cap_usd,
        verified_only=settings.x_bot_verified_only,
        per_author_cap=settings.x_bot_per_author_cap,
        post_limit=settings.x_bot_post_limit,
        search_model=settings.x_bot_search_model or None,
        summary_limit=settings.x_bot_summary_limit,
        summaries=SummaryStore(),
        # Who was on screen, read off the show's own lower third. Read
        # once here rather than in the reply path, the same way the
        # highlights pool is. Absent or unreadable means the bot says the
        # episode has not been read, never that nobody was on it.
        guest_windows=load_guest_windows(),
        # Hosted transcription, so a clip posted with no caption can be
        # placed by what is said in it. None means that one path declines
        # and everything else is unchanged.
        groq_api_key=settings.groq_api_key,
        questions=QuestionLog(),
        priority_authors=settings.priority_author_ids,
        speaker_ids=settings.speaker_by_author_id,
        site=settings.x_bot_site,
        dev_author=settings.x_bot_dev_id,
    )
    # Says whether it can actually work, not just that it started. Both of
    # the silent outages — a state file it could not write, and a highlight
    # pool that never reached the image — would have been one glance here.
    logger.info("x_bot: build %s · cap %d/day · links %s",
                beat.version, settings.x_bot_daily_reply_cap,
                settings.x_bot_include_links)
    logger.info("x_bot:   state file : %s", STATE_PATH)
    logger.info("x_bot:   highlights : %d loaded", beat.highlights)
    logger.info("x_bot:   verified   : %s",
                "badged accounts only" if settings.x_bot_verified_only
                else "everyone")

    # Stand back before the first poll, because for part of a deploy there
    # are two of us.
    #
    # Render brings the new instance up and only signals the old one once
    # this one is healthy, so for that window both are polling the same
    # mentions. The guard in _answer re-reads the timeline immediately
    # before posting, but it cannot help when both instances check before
    # either has posted: @gvgnft asked one question on 1 September and got
    # two different answers five seconds apart, mid-deploy.
    #
    # Waiting here costs a slower first reply after a deploy — the mention
    # is still there, since since_id only advances past what was answered —
    # and removes the overlap that causes it.
    grace = settings.x_bot_startup_grace_seconds
    if grace:
        logger.info("x_bot: holding %ds before the first poll, so a "
                    "deploy's outgoing instance is gone first", grace)
        await asyncio.sleep(grace)

    while True:
        try:
            posted = await bot.tick(time.strftime("%Y-%m-%d", time.gmtime()))
            beat.polled()
            beat.posted(posted)
            if posted:
                logger.info("x_bot: posted %d repl%s today=%d",
                            posted, "y" if posted == 1 else "ies",
                            bot.state.replies_today)
        except asyncio.CancelledError:
            raise
        except OutOfCreditsError as exc:
            # Backs off rather than exiting: topping up should not need a
            # redeploy to be noticed.
            logger.error("x_bot: %s — retrying in an hour", exc)
            await asyncio.sleep(3600)
            continue
        except Exception:                                   # noqa: BLE001
            beat.failed()
            logger.exception("x_bot: poll failed (%d in a row) — continuing",
                             beat.consecutive_errors)
        # Jittered, so two instances that do overlap drift apart instead of
        # polling in lockstep. Two loops started seconds apart stay seconds
        # apart forever on a fixed cadence, which is exactly the condition
        # that let both of them read, compose and post inside the same five
        # seconds.
        await asyncio.sleep(
            MentionBot.pause_seconds(settings.x_bot_poll_seconds)
            * random.uniform(0.85, 1.15))


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Build heavyweight clients once, at startup, and share them.
    app.state.retriever = Retriever()
    # Next to the data files when that is writable, the temp directory when
    # it is not (it is not, in the container). Either way a redeploy clears
    # it — the ANALYTICS usage log lines are the durable record.
    app.state.usage = UsageLedger(
        path=writable_path(_ROOT / "data" / ".usage.json"))
    # Only where the binaries exist. On an image without ffmpeg the
    # endpoints answer 503 rather than accepting a job that can never run.
    app.state.clips = (ClipService(
        proxy=get_settings().clip_proxy or None,
        cookies=get_settings().yt_cookies_file or None)
                       if ffmpeg_available() else None)
    # The second corpus, on the same engine and its own namespace. Built
    # only when there is something in it: a page that says "the archive is
    # not loaded" is honest, an empty index that answers confidently is not.
    try:
        app.state.elon = (PodcastIndex(ledger=app.state.usage,
                                       namespace=ELON_NAMESPACE)
                          if _elon_episodes() else None)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("the Musk archive did not start: %s", exc)
        app.state.elon = None

    # The third corpus, in a Pinecone index of its own. Same reasoning as
    # the Musk archive: built only when there is something to answer from,
    # because an empty index that answers confidently is worse than a page
    # saying it is not loaded.
    try:
        # get_settings() rather than _s, which is not bound until later in
        # this function. Using it here raised a NameError that the except
        # below swallowed into "the MCG archive did not start", so the
        # routes deployed and answered 503 while the archive endpoint --
        # which reads a file and never touches settings -- worked fine.
        # A broad except around startup hides a typo as convincingly as it
        # hides an outage.
        _settings = get_settings()
        app.state.mcg = (PodcastIndex(ledger=app.state.usage,
                                      namespace=_settings.mcg_namespace,
                                      index_name=_settings.mcg_pinecone_index)
                         if _mcg_episodes() else None)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("the MCG archive did not start: %s", exc)
        app.state.mcg = None

    # The fourth corpus, a namespace beside the Musk one. Built only when
    # there is something in it, for the same reason as the other two: an
    # empty index that answers confidently is worse than one that is not
    # there at all, because the bot falls back to the broadcast when an
    # archive is missing and says nothing when it is present and empty.
    try:
        _s_tradfi = get_settings()
        app.state.tradfi = (
            PodcastIndex(ledger=app.state.usage,
                         namespace=_s_tradfi.tradfi_namespace)
            if _tradfi_episodes() else None)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("the finance archive did not start: %s", exc)
        app.state.tradfi = None

    # The fifth corpus. Same rule as the three above: built only when
    # there is something in it, because an empty archive that answers
    # confidently is worse than one that is plainly not there.
    try:
        _s_tg = get_settings()
        app.state.threadguy = (
            PodcastIndex(ledger=app.state.usage,
                         namespace=_s_tg.threadguy_namespace)
            if _threadguy_episodes() else None)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("the ThreadGuy archive did not start: %s", exc)
        app.state.threadguy = None

    # rasmr's streams and interviews, the sixth corpus. Same rule: only
    # when there is a shelf. A room on the front door and an archive the
    # bot answers from, the way ThreadGuy's is.
    try:
        app.state.rasmr = (PodcastIndex(ledger=app.state.usage, namespace="rasmr")
                           if _rasmr_episodes() else None)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("the rasmr archive did not start: %s", exc)
        app.state.rasmr = None

    # Streamers' own archives (STREAMERS). Each one only when its shelf
    # has rows, and one failing to start does not take the others down.
    app.state.streamers = {}
    for _who, _spec in STREAMERS.items():
        try:
            if _streamer_episodes(_who):
                app.state.streamers[_who] = PodcastIndex(
                    ledger=app.state.usage, namespace=_spec["namespace"],
                    system_prompt=streamer_prompt(_spec["name"]))
        except Exception as exc:                                # noqa: BLE001
            logger.warning("the %s archive did not start: %s", _who, exc)

    # What Ansem and Elon Musk wrote on X, each a source of its own. Built
    # only when the index has been filled, which the coverage file is the
    # record of. The bot is given them, the front door is not: see
    # app/posts.py.
    for _who in posts_page.ACCOUNTS.values():
        _posts = None
        try:
            if posts_page.coverage(_who).get("count"):
                _posts = PostsIndex(ledger=app.state.usage, who=_who)
        except Exception as exc:                                # noqa: BLE001
            logger.warning("%s's posts did not start: %s", _who.name, exc)
        setattr(app.state, _POSTS_STATE[_who.slug], _posts)

    # MCG's interviews from MCG's own transcripts, on a private page. Only
    # where both its settings are: see app/mcg_interviews.py.
    app.state.mcg_interviews = None
    if get_settings().mcg_api_key and get_settings().mcg_page_code:
        try:
            app.state.mcg_interviews = own_words.MCGInterviews(ledger=app.state.usage)
            app.state.mcg_interviews.start()
        except Exception as exc:                                # noqa: BLE001
            logger.warning("the MCG interviews did not start: %s", exc)
            app.state.mcg_interviews = None

    app.state.agent = ConciergeAgent(ledger=app.state.usage)
    app.state.clawpump_agent = ClawPumpAgent(ledger=app.state.usage)
    app.state.pipeline = IngestionPipeline()
    app.state.podcast = PodcastIndex(ledger=app.state.usage)
    app.state.summaries = SummaryStore()
    # Each archive is told where its list of recordings is, so "the latest
    # episode" and "this week" are searched in the newest ones.
    #
    # Asked for by name: a stand-in index, in a test or a future archive
    # built some other way, simply is not told, and searches as before.
    for _name, _shelf in (("podcast", _podcast_shelf),
                          ("elon", _shelf_of(_elon_episodes)),
                          ("mcg", _shelf_of(_mcg_episodes)),
                          ("tradfi", _shelf_of(_tradfi_episodes)),
                          ("threadguy", _shelf_of(_threadguy_episodes)),
                          ("rasmr", _shelf_of(_rasmr_episodes))):
        _follow = getattr(getattr(app.state, _name, None), "follow", None)
        if _follow is not None:
            _follow(_shelf)
    for _who, _index in app.state.streamers.items():
        _follow = getattr(_index, "follow", None)
        if _follow is not None:
            _follow(_shelf_of(lambda _w=_who: _streamer_episodes(_w)))
    app.state.assets = AssetStore()
    _s = get_settings()
    # The MCG archive keeps its assets beside its passages, in its own
    # index. Built unconditionally: unlike the search index above it needs
    # no episode list to be useful, and an empty store falls back to the
    # committed data/mcg_assets.json rather than failing.
    app.state.mcg_assets = AssetStore(index_name=_s.mcg_pinecone_index,
                                      namespace="assets")
    # ThreadGuy's sit in the default index, where "assets" is already
    # Market Bubble's, so they get a namespace named after the archive.
    app.state.threadguy_assets = AssetStore(index_name=_s.pinecone_index,
                                            namespace="threadguy_assets")
    # Build both asset reports now, in the background, so the first person
    # to open a dashboard is not the one who pays for it. Each takes about
    # eight seconds against a full archive and neither blocks startup: the
    # page falls back to its committed file where one exists (Market
    # Bubble's) until the warm lands, and a failure here is logged
    # rather than fatal.
    for _slot, _store, _file, _archive in (
            ("_assets_cache", app.state.assets,
             _ROOT / "data" / "assets.json", "podcast"),
            ("_mcg_assets_cache", app.state.mcg_assets,
             _ROOT / "data" / "mcg_assets.json", "mcg"),
            ("_threadguy_assets_cache", app.state.threadguy_assets,
             _ROOT / "data" / "threadguy_assets.json", "threadguy")):
        asyncio.create_task(_refresh_report(_store, _file, _slot, _archive))
    # One cache, shared by every surface. The key carries the surface name,
    # so sharing the store cannot leak an answer between knowledge bases.
    app.state.answers = AnswerCache(
        max_entries=_s.answer_cache_max_entries,
        ttl_seconds=_s.answer_cache_ttl_seconds,
    )
    # Bounded per-ticker cache for live market lookups, and the CoinGecko
    # symbol table. Both fill lazily — startup must not wait on a third party.
    app.state._market_cache = {}
    app.state._cg_table = None

    # Created whether or not the bot runs, so "switched off" and "died" are
    # distinguishable from outside. Render exports the commit it built, and
    # reporting it is the one signal that would have caught the outage where
    # a failed build left the previous image serving happily.
    from app.x_bot import Heartbeat
    app.state.x_bot_heartbeat = Heartbeat(
        version=(os.environ.get("RENDER_GIT_COMMIT") or "local")[:7],
        started_at=time.time(),
    )

    # The X mention bot, in this process rather than a service of its own.
    # It shares the PodcastIndex already built above, which is the point:
    # going over HTTP would put it behind this app's own per-client limiter
    # and have it compete with real visitors for the daily budget.
    #
    # Off unless X_BOT_ENABLED, so credentials present in the environment are
    # never on their own enough to start replying in public.
    app.state.x_bot_task = None
    if _s.x_bot_enabled:
        app.state.x_bot_task = asyncio.create_task(_run_x_bot(app, _s))
        # Says whether it can actually work, not just that it started.
        # Both of today's silent outages — a state file it could not write
        # and a highlight pool that was never copied into the image — would
        # have been one glance at these lines instead of an afternoon.
        from app.x_bot import STATE_PATH, load_highlights
        logger.info("X mention bot started (cap %d/day, links %s)",
                    _s.x_bot_daily_reply_cap, _s.x_bot_include_links)
        logger.info("  state file : %s", STATE_PATH)
        logger.info("  highlights : %d loaded", len(load_highlights()))
        logger.info("  priority   : %d account(s)",
                    len(_s.priority_author_ids))
    # Usage history: read what earlier deploys stored, then write every few
    # minutes. Both in the background; neither may hold up startup.
    def _traffic_index():
        from pinecone import Pinecone
        return Pinecone(api_key=_s.pinecone_api_key).Index(_s.pinecone_index)
    traffic_tasks = []
    if _s.traffic_enabled:
        TRAFFIC.connect(_traffic_index, salt=_s.admin_token or _s.pinecone_index,
                        dimension=_s.embedding_dimension)
        traffic_tasks = [asyncio.create_task(TRAFFIC.load()),
                         asyncio.create_task(TRAFFIC.run())]
    try:
        yield
    finally:
        for t in traffic_tasks:
            t.cancel()
        await TRAFFIC.close()
        if app.state.mcg_interviews:
            await app.state.mcg_interviews.stop()
        task = app.state.x_bot_task
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="Bullpen Concierge",
    version="1.0.0",
    lifespan=lifespan,
)

# The widget is embedded on a different origin (the host site), so the browser
# needs CORS approval to call this API.
#
# "*" is the deliberate choice here, not an unfinished TODO. What makes a
# wildcard dangerous is pairing it with credentials: the browser then attaches
# the visitor's cookies to a cross-origin call and any site can act as them.
# This API has no cookie or session auth at all, so allow_credentials stays
# off (the default) and a cross-origin request can do nothing a plain curl
# could not already do. Verified in production: the preflight returns
# access-control-allow-origin with no allow-credentials header.
#
# Two things must stay true for that reasoning to hold, so change them only
# together with this comment:
#   - never set allow_credentials=True while origins is "*"
#   - keep x-admin-token OUT of allow_headers, so a page in someone's browser
#     cannot be made to carry an admin token to the ingest endpoints
#
# The remaining cost of an open origin is that any site could embed the widget
# and spend model budget. That is bounded by the global RPM ceiling and the
# daily request budget, neither of which keys on origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["POST", "GET"],
    allow_headers=["content-type"],
)

# Serve the embeddable widget and the demo terminal page from this same
# process: /widget/bullpen-concierge.js and /demo/.
_ROOT = Path(__file__).resolve().parent.parent
# Before the /demo mount, so a shared search gets a card that names the
# question. X's crawler does not run JavaScript, so the page it fetches is
# the page as written — every search link would otherwise show the same
# generic "search every episode by meaning" card, and the hardcoded og:url
# told X the canonical page was the empty homepage, which is where clicking
# the card actually landed.
@app.get("/og/search.png", include_in_schema=False)
async def og_search_card(request: Request, q: str = ""):
    """The share card, drawn around the question that was actually asked.

    The static PNG had an example question printed in its search box, so
    sharing a search showed the reader two different questions -- the one
    baked into the image and the real one X overlays from og:title.

    Cached hard and keyed by an etag over the question: a crawler fetches
    each card once, and the same link shared twice costs nothing to draw
    again.
    """
    asked = (q or "").strip()[:180]
    tag = f'W/"{og_card.etag(asked)}"'
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers={"ETag": tag})
    try:
        png = await asyncio.to_thread(og_card.render, asked or None)
    except Exception:                                       # noqa: BLE001
        # A card is decoration; a search page that 500s because it could
        # not draw one is not. Fall back to the static image.
        logger.exception("og card render failed")
        return RedirectResponse("/demo/og-broadcast.png", status_code=302)
    return Response(png, media_type="image/png", headers={
        "ETag": tag,
        "Cache-Control": "public, max-age=86400, s-maxage=604800",
    })


@app.get("/demo/podcast.html", include_in_schema=False)
async def podcast_page(request: Request):
    return _search_page("podcast.html", request,
                        "Answered from the Market Bubble transcripts, with "
                        "the moment it was said.")


@app.get("/demo/home.html", include_in_schema=False)
async def home_page(request: Request):
    return _search_page("home.html", request,
                        "Answered from six archives of transcripts, with "
                        "the moment it was said.")


def _search_page(name: str, request: Request, answer_line: str) -> HTMLResponse:
    """A search page, headed by the question when its address has one."""
    page = (_ROOT / "demo" / name).read_text(encoding="utf-8")
    asked = (request.query_params.get("q") or "").strip()
    # The scheme the VISITOR used, not the one this process was handed.
    # Render terminates TLS at its proxy, so request.url is http:// even
    # though every real visitor arrives on https — and a canonical URL on
    # the wrong scheme is a different URL to a crawler.
    canonical = str(request.url)
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    if forwarded == "https" and canonical.startswith("http://"):
        canonical = "https://" + canonical[len("http://"):]
    if asked:
        # The question, as the title. Escaped because it lands inside an
        # HTML attribute and arrives from a URL anybody can craft.
        shown = html_escape(asked[:110], quote=True)
        # Matched by tag rather than by the page's exact title text. The
        # literal version silently stopped firing the moment the title was
        # copy-edited, and a share card that quietly reverts to the generic
        # title is the kind of break nobody notices for a week.
        #
        # Every replacement below goes in through a function, never as a
        # replacement string: re.sub reads backslashes in a string as group
        # references, so a shared link asking "\g<0>" was a 500.
        for tag_name in ("og:title", "twitter:title"):
            prefix = "property" if tag_name.startswith("og:") else "name"
            tag = f'<meta {prefix}="{tag_name}" content="&#8220;{shown}&#8221;">'
            page = re.sub(
                rf'<meta {prefix}="{tag_name}" content="[^"]*">',
                lambda _m, tag=tag: tag, page, count=1)
        # The card is drawn per question too, so the image and the title
        # stop showing two different ones.
        card = f"{canonical.split('?')[0].rsplit('/demo/', 1)[0]}/og/search.png?q={quote_plus(asked[:180])}"
        for tag_name in ("og:image", "twitter:image"):
            prefix = "property" if tag_name.startswith("og:") else "name"
            tag = f'<meta {prefix}="{tag_name}" content="{html_escape(card, quote=True)}">'
            page = re.sub(
                rf'<meta {prefix}="{tag_name}" content="[^"]*">',
                lambda _m, tag=tag: tag, page, count=1)
        for tag_name in ("og:description", "twitter:description"):
            prefix = "property" if tag_name.startswith("og:") else "name"
            tag = f'<meta {prefix}="{tag_name}" content="{answer_line}">'
            page = re.sub(
                rf'<meta {prefix}="{tag_name}" content="[^"]*">',
                lambda _m, tag=tag: tag, page, count=1)
    # Never let og:url override the URL somebody actually shared: it made
    # every search link canonicalise to the empty homepage.
    tag = f'<meta property="og:url" content="{html_escape(canonical, quote=True)}">'
    page = re.sub(r'<meta property="og:url" content="[^"]*">',
                  lambda _m: tag, page, count=1)
    return HTMLResponse(page)


# Python's mimetypes table does not know these on a slim Debian image, so
# StaticFiles falls back to application/octet-stream. A .webp poster served
# as a byte stream does not paint in every browser -- the Musk page's hero
# poster shipped that way -- and a .webm served as one is at the mercy of
# the client sniffing it. Registered before the mounts, which is when
# StaticFiles reads the table.
for _suffix, _type in ((".webp", "image/webp"), (".webm", "video/webm"),
                       (".avif", "image/avif"), (".woff2", "font/woff2")):
    mimetypes.add_type(_type, _suffix)

# llms.txt at the root, where the convention puts it and where anything
# reading it will look. The file lives in demo/ with the pages it
# describes so there is one place to update when the archive grows.
#
# The figures in it are written {{mcg.count|667}}: what to look up, and
# what to say if that fails. It used to be a plain file, corrected by hand,
# and it said 14 Musk interviews and 1,328 recordings while the archives
# held 24 and 1,377. Two channels are indexed every morning; a number
# typed into a file is wrong by lunch.
_LLMS_FIGURE = re.compile(r"\{\{([a-z_.]+)\|([^}]*)\}\}")


def _long_date(iso: str) -> str:
    """2026-10-08 as "8 October 2026", the way the file writes dates."""
    try:
        when = datetime.fromisoformat(iso[:10])
    except (TypeError, ValueError):
        return ""
    return f"{when.day} {when.strftime('%B %Y')}"


def render_llms(text: str, sizes: dict | None) -> str:
    """llms.txt with its figures filled in from the archives.

    Whatever cannot be looked up keeps the figure the file was last
    written with, so the worst this serves is what it used to serve.
    """
    def figure(found: re.Match) -> str:
        path, fallback = found.group(1), found.group(2)
        value: object = sizes
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value in (None, ""):
            return fallback
        if path.endswith(".last") or path.endswith(".first"):
            return _long_date(str(value)) or fallback
        if isinstance(value, float) and not value.is_integer():
            return f"{value:,.1f}"
        return f"{int(value):,}" if isinstance(value, (int, float)) else str(value)

    return _LLMS_FIGURE.sub(figure, text)


def total_sizes(by: dict[str, dict]) -> dict:
    """The front door's totals, from each archive's own count of itself."""
    firsts = [a["first"][:4] for a in by.values() if a.get("first")]
    lasts = [a["last"][:4] for a in by.values() if a.get("last")]
    return {
        "hours": round(sum(a["hours"] for a in by.values())),
        "recordings": sum(a["count"] for a in by.values()),
        "archives": len(by),
        "first": min(firsts) if firsts else "",
        "last": max(lasts) if lasts else "",
        "by": by,
    }


def _shelf_of(load):
    """An archive's list of recordings, in the shape its index asks for."""
    async def rows() -> list[dict]:
        return load()
    return rows


_SHOWS_SINCE: tuple[float, list[dict]] = (0.0, [])


async def _podcast_shelf() -> list[dict]:
    """Market Bubble's recordings: what shipped, and what aired since.

    The transcripts in the image are as old as the last deploy. A show
    indexed overnight is in the index and in the summaries within the
    hour, and "what did he say last night" is asked that morning, so the
    summaries are read as well, ten minutes at a time. If that read fails
    the shipped list still answers.
    """
    global _SHOWS_SINCE
    rows = [{"episode_id": e.get("episode_id"), "title": e.get("title"),
             "published_at": e.get("published_at")}
            for e in _episodes_by_id().values()]
    at, since = _SHOWS_SINCE
    if time.monotonic() - at > _SIZES_FOR:
        try:
            since = [{"episode_id": r.get("episode_id"),
                      "title": r.get("title"),
                      "published_at": r.get("published_at")}
                     for r in await app.state.summaries.list_all()
                     if r.get("episode_id")]
        except Exception as exc:                                # noqa: BLE001
            logger.warning("could not read what aired since the deploy: %s",
                           exc)
        _SHOWS_SINCE = (time.monotonic(), since)
    return rows + since


def _timed(query: str) -> str:
    """The question as the answer cache should remember it.

    An answer is kept for a day, and for most questions a day changes
    nothing. "What did he say this week" is right until the next recording
    lands, so those are remembered only for the hour they were asked in.
    """
    if recency.window_days(query) is None:
        return query
    return f"{query} @{datetime.now(UTC):%Y-%m-%dT%H}"


_SIZES_FOR = 600.0      # seconds a count is reused before it is taken again


async def _archive_sizes(request: Request) -> dict | None:
    """Every archive's size, each from the route its own page uses, so
    the front door cannot disagree with the page it links to.

    All six or nothing: a total that leaves an archive out is a wrong
    number, and the page already holds a recent right one to fall back on.
    """
    held = getattr(request.app.state, "archive_sizes", None)
    if held and time.monotonic() - held[0] < _SIZES_FOR:
        return held[1]
    try:
        show = await podcast_archive(get_summaries(request))
        counted = {"mcg": await mcg_archive(),
                   "elon": await elon_archive(),
                   "tradfi": await finance_archive(),
                   "threadguy": await threadguy_archive(),
                   "rasmr": await rasmr_archive()}
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not size the archives: %s", exc)
        return held[1] if held else None
    by = {"podcast": {"count": show["shows"] + show.get("appearances", 0),
                      "appearances": show.get("appearances", 0),
                      "hours": show["hours"]}}
    for name, a in counted.items():
        by[name] = {"count": a.get("episodes", a.get("recordings")),
                    "hours": a["hours"],
                    "first": a.get("first", ""), "last": a.get("last", "")}
    sizes = total_sizes(by)
    request.app.state.archive_sizes = (time.monotonic(), sizes)
    return sizes


@app.get("/v1/archives", dependencies=[Depends(public_rate_limit)])
async def archives(request: Request) -> dict:
    """How much there is, across everything, for the front door."""
    sizes = await _archive_sizes(request)
    if not sizes:
        # The page keeps the figures already written into its markup.
        raise HTTPException(status_code=503, detail="unavailable")
    return sizes


# --- the calls board -----------------------------------------------------------
#
# What the hosts called on air and what it did since. The rows and the
# prices they were built with come from data/calls.json, which
# scripts/build_calls.py writes after a person has read every row. Fresh
# prices are laid over that when the source answers, and when it does not
# the board is still whole.
_CALLS_FILE = _ROOT / "data" / "calls.json"
_CALLS_READ: tuple[float, dict] = (0.0, {})
# cached per set of listings so the two boards don't share prices
_CALL_PRICES: dict[tuple[str, ...], tuple[float, dict[str, float], str | None]] = {}
_CALL_PRICES_FOR = 600.0    # seconds a set of fresh prices is reused


def _calls_file() -> dict:
    """The built board, read again only when the file changes."""
    global _CALLS_READ
    try:
        changed = _CALLS_FILE.stat().st_mtime
    except OSError:
        return {}
    if changed != _CALLS_READ[0]:
        try:
            _CALLS_READ = (changed, json.loads(_CALLS_FILE.read_text(encoding="utf-8")))
        except Exception as exc:                                # noqa: BLE001
            logger.warning("could not read the calls board: %s", exc)
            _CALLS_READ = (changed, {})
    return _CALLS_READ[1]


async def _call_prices_now(listings: list[str]) -> tuple[dict[str, float], str | None]:
    """Fresh prices, at most once every ten minutes. Whatever was last
    fetched is handed back while the source is down: an hour-old price
    still beats the one from the morning the board was built."""
    wanted = tuple(sorted({str(x) for x in listings if x}))
    at, prices, day = _CALL_PRICES.get(wanted, (0.0, {}, None))
    if prices and time.monotonic() - at < _CALL_PRICES_FOR:
        return prices, day
    try:
        async with httpx.AsyncClient(timeout=8.0) as http:
            found = await call_prices.now(list(wanted), client=http)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("fresh call prices failed: %s", type(exc).__name__)
        found = {}
    if found:
        prices, day = found, datetime.now(UTC).date().isoformat()
    # Stamped either way, so a source that is down is asked again in ten
    # minutes and not on every page view.
    _CALL_PRICES[wanted] = (time.monotonic(), prices, day)
    return prices, day


@app.get("/v1/calls", dependencies=[Depends(public_rate_limit)])
async def calls_board() -> JSONResponse:
    """Calls the hosts made on air, quoted, linked and priced since."""
    shipped = _calls_file()
    if not shipped.get("calls"):
        raise HTTPException(status_code=503, detail="unavailable")
    live, day = await _call_prices_now(
        [str(r.get("listing") or "") for r in shipped["calls"]])
    # Never kept by a browser or anything in between. A row that turns out
    # to be wrong is taken off, and it has to be gone for everybody the
    # next time they look, not whenever a cache lets go of it.
    return JSONResponse(on_air_calls.board(shipped, live, day),
                        headers={"Cache-Control": "no-store"})


# ThreadGuy calls board, built by scripts/build_threadguy_calls.py
_THREADGUY_CALLS_FILE = _ROOT / "data" / "threadguy_calls.json"


@app.get("/v1/threadguy/calls", dependencies=[Depends(public_rate_limit)])
async def threadguy_calls_board() -> JSONResponse:
    """Calls ThreadGuy made on his streams, quoted, linked and priced since."""
    shipped = _pm_file(_THREADGUY_CALLS_FILE)
    if not shipped.get("calls"):
        raise HTTPException(status_code=503, detail="unavailable")
    live, day = await _call_prices_now(
        [str(r.get("listing") or "") for r in shipped["calls"]])
    return JSONResponse(on_air_calls.board(shipped, live, day, hosts=("ThreadGuy",)),
                        headers={"Cache-Control": "no-store"})


# --- who was early -------------------------------------------------------------
#
# Solana tokens named on the four shows, priced with the Coingecko API from
# when each was first said. Built by scripts/build_longtail.py and shipped as
# two files, the board and each token's day closes for its chart.
_EARLY_BOARD = _ROOT / "data" / "early.json"
_EARLY_CHARTS = _ROOT / "data" / "early_charts.json"


# Both answers come from memory, and one visit reads the board once and the
# charts once, so they get a roomier limit than the search routes. At the
# search limit a visitor opening a handful of tokens was being refused.
_early_rate_limit = RateLimiter(rpm=60)


@app.get("/v1/early", dependencies=[Depends(_early_rate_limit)])
async def early_board() -> JSONResponse:
    """Who named each token first, and what it did after."""
    shipped = _pm_file(_EARLY_BOARD)
    tokens = shipped.get("tokens") or []
    if not tokens:
        raise HTTPException(status_code=503, detail="unavailable")
    return JSONResponse({
        "built_at": shipped.get("built_at"),
        "checked": shipped.get("checked") or {},
        "summary": longtail_prices.summary(tokens),
        "shows": longtail_prices.by_show(tokens, list(longtail.SHOWS)),
        "tokens": tokens,
    }, headers={"Cache-Control": "public, max-age=300"})


@app.get("/v1/early/charts", dependencies=[Depends(_early_rate_limit)])
async def early_charts() -> JSONResponse:
    """Every token's day closes at once: the page asks for them one time."""
    charts = _pm_file(_EARLY_CHARTS).get("charts") or {}
    if not charts:
        raise HTTPException(status_code=503, detail="unavailable")
    return JSONResponse({"charts": charts}, headers={"Cache-Control": "public, max-age=300"})


@app.get("/v1/early/{symbol}/chart", dependencies=[Depends(_early_rate_limit)])
async def early_chart(symbol: str) -> JSONResponse:
    """One token's day closes, from two weeks before it was first named."""
    ticker = longtail.clean_symbol(symbol)
    points = (_pm_file(_EARLY_CHARTS).get("charts") or {}).get(ticker) if ticker else None
    if not points:
        raise HTTPException(status_code=404, detail="no chart for that ticker")
    return JSONResponse({"symbol": ticker, "chart": points},
                        headers={"Cache-Control": "public, max-age=300"})


# --- the polymarket board -----------------------------------------------------
#
# The Polymarket markets Market Bubble ran along the bottom of its broadcast,
# at the odds it showed, and how each one came out. data/polymarket_board.json
# is matched on a GitHub runner (scripts/polymarket_match.py, because
# Polymarket is blocked from the laptop) and kept row by row by a person in
# data/polymarket_verdicts.json; app/polymarket.py says what had to agree.
# Each market's standing is brought up to date here when Polymarket answers,
# and the board stands as it was built when it does not.
_PM_BOARD = _ROOT / "data" / "polymarket_board.json"
_PM_VERDICTS = _ROOT / "data" / "polymarket_verdicts.json"
_PM_READ: dict[str, tuple[float, dict]] = {}
_PM_STANDING: tuple[float, dict[str, dict], str | None] = (0.0, {}, None)
_PM_STANDING_FOR = 900.0    # seconds a set of fresh standings is reused
_GAMMA = "https://gamma-api.polymarket.com"


def _pm_file(path: Path) -> dict:
    """A shipped file, read again only when it changes."""
    try:
        changed = path.stat().st_mtime
    except OSError:
        return {}
    seen = _PM_READ.get(str(path))
    if not seen or seen[0] != changed:
        try:
            seen = (changed, json.loads(path.read_text(encoding="utf-8")))
        except Exception as exc:                                # noqa: BLE001
            logger.warning("could not read %s: %s", path.name, exc)
            seen = (changed, {})
        _PM_READ[str(path)] = seen
    return seen[1]


async def _pm_fetch_standing(http: httpx.AsyncClient, ids: list[str]) -> dict[str, dict]:
    """Where each market stands now, from Polymarket.

    Asked twice per batch: this endpoint drops closed markets unless asked
    for them and drops open ones when it is, without saying so.
    """
    out: dict[str, dict] = {}
    for i in range(0, len(ids), 50):
        chunk = [("id", x) for x in ids[i:i + 50]]
        for extra in ([], [("closed", "true")]):
            reply = await http.get(f"{_GAMMA}/markets", params=chunk + extra)
            reply.raise_for_status()
            for found in reply.json() or []:
                out[str(found.get("id"))] = ticker_markets.outcome(found)
    return out


async def _pm_standing_now(ids: list[str]) -> tuple[dict[str, dict], str | None]:
    """Fresh standings, at most once every fifteen minutes; the last ones
    fetched while Polymarket does not answer."""
    global _PM_STANDING
    at, found, when = _PM_STANDING
    if found and time.monotonic() - at < _PM_STANDING_FOR:
        return found, when
    try:
        async with httpx.AsyncClient(timeout=6.0, headers={
                "User-Agent": "marketbubblesearch/1.0 (+https://search.lexthedev.com)"}) as http:
            fresh = await _pm_fetch_standing(http, ids)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("fresh Polymarket standings failed: %s", type(exc).__name__)
        fresh = {}
    if fresh:
        found, when = fresh, datetime.now(UTC).isoformat(timespec="seconds")
    _PM_STANDING = (time.monotonic(), found, when)
    return found, when


@app.get("/v1/polymarket", dependencies=[Depends(public_rate_limit)])
async def polymarket_board() -> JSONResponse:
    """The markets on Market Bubble's ticker, the odds shown, and how they
    came out."""
    shipped, verdicts = _pm_file(_PM_BOARD), _pm_file(_PM_VERDICTS)
    if not shipped.get("episodes"):
        raise HTTPException(status_code=503, detail="unavailable")
    ids = sorted({str(r["market"]["id"]) for e in shipped["episodes"]
                  for r in e.get("rows") or [] if ticker_markets.shippable(r, verdicts)})
    live, when = await _pm_standing_now(ids) if ids else ({}, None)
    body = ticker_markets.board(shipped, verdicts, live)
    body["standing_checked_at"] = when or shipped.get("checked_at")
    body["live"] = bool(when)
    # Never kept: a row taken off has to be gone for everybody at once.
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


# --- the guests ----------------------------------------------------------------
#
# What a guest said on the show, on a page under that guest's name. Who is
# on it and which lines are theirs was settled by a person before any of
# this runs: data/guests.json is written by scripts/build_guests.py, and
# app/guests.py says what had to agree for a name to be there at all.
#
# These sit above the /demo mount because two of them answer for the
# templates in it. A template fetched as a file is a page of empty fields.
_GUESTS_FILE = _ROOT / "data" / "guests.json"
_GUESTS_READ: tuple[float, dict] = (0.0, {})
_GUEST_CARDS: dict[str, tuple[str, bytes]] = {}
# The same reason the calls board is never kept: a quote that turns out to
# be under the wrong name is taken off, and it has to be gone for everybody.
_NOT_KEPT = {"Cache-Control": "no-store"}


def _guests_file() -> dict:
    """The built pages, read again only when the file changes."""
    global _GUESTS_READ
    try:
        changed = _GUESTS_FILE.stat().st_mtime
    except OSError:
        return {}
    if changed != _GUESTS_READ[0]:
        try:
            _GUESTS_READ = (changed, json.loads(_GUESTS_FILE.read_text(encoding="utf-8")))
        except Exception as exc:                                # noqa: BLE001
            logger.warning("could not read the guests: %s", exc)
            _GUESTS_READ = (changed, {})
    return _GUESTS_READ[1]


def _guests_list_page(status_code: int = 200) -> HTMLResponse:
    shipped = _guests_file()
    if not shipped.get("guests"):
        raise HTTPException(status_code=503, detail="unavailable")
    template = (_ROOT / "demo" / "guests.html").read_text(encoding="utf-8")
    return HTMLResponse(guest_pages.render_index(template, shipped),
                        status_code=status_code, headers=_NOT_KEPT)


@app.get("/v1/guests", dependencies=[Depends(public_rate_limit)])
async def guests_list() -> JSONResponse:
    """Every guest with a page, newest appearance first."""
    shipped = _guests_file()
    if not shipped.get("guests"):
        raise HTTPException(status_code=503, detail="unavailable")
    return JSONResponse(guest_pages.index(shipped), headers=_NOT_KEPT)


@app.get("/v1/guests/{slug}", dependencies=[Depends(public_rate_limit)])
async def guest_quotes(slug: str) -> JSONResponse:
    """One guest: when they were on, and what they said, word for word."""
    found = guest_pages.page(_guests_file(), slug)
    if found is None:
        raise HTTPException(status_code=404, detail="No guest by that name.")
    return JSONResponse(found, headers=_NOT_KEPT)


@app.get("/guests", include_in_schema=False)
@app.get("/demo/guests.html", include_in_schema=False)
async def guests_page() -> HTMLResponse:
    return _guests_list_page()


@app.get("/demo/guest.html", include_in_schema=False)
async def guest_template() -> RedirectResponse:
    return RedirectResponse(url="/guests", status_code=302)


@app.get("/guests/{slug}", include_in_schema=False)
async def guest_page(slug: str) -> HTMLResponse:
    found = guest_pages.page(_guests_file(), slug)
    if found is None:
        # Still a 404 to anything that keeps score, and the list to a
        # person who followed a link to somebody since taken down.
        return _guests_list_page(status_code=404)
    template = (_ROOT / "demo" / "guest.html").read_text(encoding="utf-8")
    return HTMLResponse(guest_pages.render_page(template, found), headers=_NOT_KEPT)


@app.get("/og/guest/{slug}.png", include_in_schema=False)
async def guest_card(request: Request, slug: str):
    """A guest's share card: the name, and the line they are introduced by.

    Drawn once for each set of words and kept, since there are only as
    many as there are guests. The etag is over the words, so a card whose
    quote was changed is fetched again and one that was not is not.
    """
    found = guest_pages.page(_guests_file(), slug)
    if found is None:
        raise HTTPException(status_code=404, detail="No guest by that name.")
    words = guest_pages.card_words(found)
    # The leading word is the drawing: change it when the card's design
    # does, and every card is fetched again.
    tag = f'W/"{og_card.etag("guest-1|" + "|".join(words))}"'
    headers = {"ETag": tag, "Cache-Control": "public, max-age=3600"}
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers=headers)
    kept = _GUEST_CARDS.get(slug)
    if kept is None or kept[0] != tag:
        try:
            kept = (tag, await asyncio.to_thread(og_card.render_guest, *words))
        except Exception:                                       # noqa: BLE001
            logger.exception("guest card render failed")
            return RedirectResponse("/demo/og-guests.png", status_code=302)
        _GUEST_CARDS[slug] = kept
    return Response(kept[1], media_type="image/png", headers=headers)


# ─── a page per episode ──────────────────────────────────────────────
#
# Written on the server from the summaries that ship (app/episode_pages.py),
# so a search engine reads what an episode covered without running anything.

_EPISODE_PAGES: list[dict] | None = None
# id -> three questions the episode answers, written by
# scripts/episode_questions.py from the same summary the page shows.
_EPISODE_QUESTIONS = _ROOT / "data" / "episode_questions.json"


def _json_object(path: Path) -> dict:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not read %s: %s", path.name, exc)
        return {}
    return found if isinstance(found, dict) else {}


def _episode_catalog() -> list[dict]:
    """Every episode that has a page, newest first, built once.

    Only from files that ship with the image: no index is read, so a
    crawler walking six hundred pages costs nothing. A recording indexed
    since the last deploy gets its page with the next one, and the
    morning job makes one every day.

    Each archive on its own, so one that cannot be read costs only its
    own pages.
    """
    global _EPISODE_PAGES
    if _EPISODE_PAGES is not None:
        return _EPISODE_PAGES
    found: dict[str, dict] = {}
    try:
        players = _json_object(x_posts.BROADCAST_LINKS)
        calls = sorted((c for c in _calls_file().get("calls") or []
                        if c.get("source") == "show"),
                       key=lambda c: float(c.get("start_seconds") or 0))
        for row in _listed(list(load_shipped(SUMMARIES_FILE).values())):
            try:
                player = players.get(row.get("episode_id"))
                made = episode_pages.from_summary(
                    row, player=player if isinstance(player, str) else "", calls=calls,
                    youtube=youtube_moment)
            except Exception as exc:                            # noqa: BLE001
                # One row that cannot be read is one page. The catalog is
                # built once and kept, so letting it end the loop took
                # every page after it down until the next deploy.
                logger.warning("no page for %s: %s", row.get("episode_id"), exc)
                continue
            if made:
                found.setdefault(made["id"], made)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("no Market Bubble episode pages: %s", exc)
    for archive, rows, notes, pairs in (
            ("mcg", _mcg_episodes, _mcg_summaries, x_posts.MCG_PAIRS),
            ("threadguy", _threadguy_episodes, _threadguy_summaries,
             x_posts.THREADGUY_PAIRS)):
        try:
            written, paired = notes(), _json_object(pairs)
            for row in rows():
                try:
                    made = episode_pages.from_note(
                        archive, row, written.get(row.get("id")), paired.get(row.get("id")))
                except Exception as exc:                        # noqa: BLE001
                    logger.warning("no page for %s: %s", row.get("id"), exc)
                    continue
                if made:
                    found.setdefault(made["id"], made)
        except Exception as exc:                                # noqa: BLE001
            logger.warning("no %s episode pages: %s", archive, exc)
    _EPISODE_PAGES = episode_pages.in_order(list(found.values()))
    logger.info("episode pages: %d", len(_EPISODE_PAGES))
    return _EPISODE_PAGES


# HEAD as well as GET, on both: something checking the sitemap's six
# hundred addresses with HEAD was told 405 for every one.
@app.api_route("/episodes", methods=["GET", "HEAD"], include_in_schema=False)
async def episodes_page() -> HTMLResponse:
    template = (_ROOT / "demo" / "episodes.html").read_text(encoding="utf-8")
    return HTMLResponse(episode_pages.render_index(template, _episode_catalog()),
                        headers={"Cache-Control": "no-cache"})


# The two templates are files under /demo, and opened there they are
# pages of braces. Each goes to what it is the template of.
@app.get("/demo/episodes.html", include_in_schema=False)
@app.get("/demo/episode.html", include_in_schema=False)
async def episode_templates() -> RedirectResponse:
    return RedirectResponse(url="/episodes", status_code=301)


@app.api_route("/episodes/{episode_id}", methods=["GET", "HEAD"], include_in_schema=False)
async def episode_page(episode_id: str) -> HTMLResponse:
    catalog = _episode_catalog()
    found = (next((e for e in catalog if e["id"] == episode_id), None)
             if episode_pages.is_id(episode_id) else None)
    if found is None:
        # Search cites a show by its YouTube upload as well, and the page is
        # under the broadcast the upload was cut from.
        live = broadcast_of(episode_id) if episode_pages.is_id(episode_id) else ""
        if live and any(e["id"] == live for e in catalog):
            return RedirectResponse(url=f"/episodes/{live}", status_code=302)
        # A 404 to anything that keeps score, and the way to the list for
        # a person who followed a link to an episode with no page.
        template = (_ROOT / "demo" / "episodes.html").read_text(encoding="utf-8")
        return HTMLResponse(episode_pages.render_missing(template, len(catalog)),
                            status_code=404, headers={"Cache-Control": "no-cache"})
    newer, older = episode_pages.neighbours(catalog, episode_id)
    template = (_ROOT / "demo" / "episode.html").read_text(encoding="utf-8")
    asked = _pm_file(_EPISODE_QUESTIONS).get(episode_id)
    return HTMLResponse(episode_pages.render_page(template, found, newer, older, asked),
                        headers={"Cache-Control": "no-cache"})


# ─── who said it first ───────────────────────────────────────────────
#
# Each show's earliest recording that names a subject, in one dated list
# (app/first_said.py). Written by scripts/build_first.py, shipped with the
# image, and read here once.

_FIRST_FILE = _ROOT / "data" / "first_said.json"
_FIRST_BOARD: tuple[list[dict], dict] | None = None
_FIRST_CARDS: dict[str, tuple[str, bytes]] = {}
# Prices still being asked for. The loop keeps no hold of a task of its
# own, and one nobody holds can be dropped before it answers.
_FIRST_ASKED: set[asyncio.Future] = set()


def _first_board() -> tuple[list[dict], dict]:
    """(the subjects with their links worked out, the shipped file). Empty
    when the file cannot be read: the pages say so and the front door
    answers as it did without it."""
    global _FIRST_BOARD
    if _FIRST_BOARD is None:
        shipped = _json_object(_FIRST_FILE)
        players = _json_object(x_posts.BROADCAST_LINKS)
        pairs = {archive: _json_object(path) for archive, path in (
            ("mcg", x_posts.MCG_PAIRS), ("threadguy", x_posts.THREADGUY_PAIRS),
            ("rasmr", x_posts.RASMR_PAIRS))}

        posts = {e["id"]: e["watch"] for e in _episode_catalog()}

        def place(show: str, ident: str, at: float):
            player = players.get(ident)
            pair = (pairs.get(show) or {}).get(ident)
            return (episode_pages.moment(ident, int(at), pair=pair,
                                         player=player if isinstance(player, str) else "")
                    or posts.get(ident, ""),
                    episode_pages.on_youtube(ident, int(at), youtube_moment))
        try:
            _FIRST_BOARD = first_said.board(shipped, place), shipped
        except Exception as exc:                                # noqa: BLE001
            logger.warning("no who-said-it-first pages: %s", exc)
            _FIRST_BOARD = [], {}
    return _FIRST_BOARD


def _first_subject(slug: str) -> dict | None:
    return next((s for s in _first_board()[0] if s["slug"] == slug), None)


async def _first_price(subject: dict) -> tuple[float | None, str | None]:
    """What it trades at now, or the price the file was built with when
    the source takes longer than a page should."""
    live, day = {}, None
    if subject["listing"]:
        asked = asyncio.ensure_future(_call_prices_now([subject["listing"]]))
        _FIRST_ASKED.add(asked)
        asked.add_done_callback(_FIRST_ASKED.discard)
        try:
            # Left running past the wait, so its answer is kept for the
            # next visitor instead of being asked for again.
            live, day = await asyncio.wait_for(asyncio.shield(asked), 2.5)
        except TimeoutError:
            pass
    return first_said.priced(subject, live.get(subject["listing"].upper()), day)


@app.api_route("/first", methods=["GET", "HEAD"], include_in_schema=False)
async def first_index_page() -> HTMLResponse:
    subjects, shipped = _first_board()
    if not subjects:
        raise HTTPException(status_code=503, detail="unavailable")
    template = (_ROOT / "demo" / "firsts.html").read_text(encoding="utf-8")
    return HTMLResponse(first_pages.render_index(template, subjects, shipped["recordings"],
                                                 shipped["through"]),
                        headers={"Cache-Control": "no-cache"})


@app.get("/demo/first.html", include_in_schema=False)
@app.get("/demo/firsts.html", include_in_schema=False)
async def first_templates() -> RedirectResponse:
    return RedirectResponse(url="/first", status_code=301)


@app.api_route("/first/{slug}", methods=["GET", "HEAD"], include_in_schema=False)
async def first_page(slug: str):
    subjects, shipped = _first_board()
    found = _first_subject(slug)
    if found is None:
        # The list, for a person; a 404, for anything that keeps score.
        return RedirectResponse(url="/first", status_code=302) if not subjects else HTMLResponse(
            '<!doctype html><title>Not found</title><meta name="robots" content="noindex">'
            '<p>There is no page for that yet. <a href="/first">See every subject</a>.</p>',
            status_code=404, headers={"Cache-Control": "no-cache"})
    price, on = await _first_price(found)
    pages = {e["id"] for e in _episode_catalog()}
    beside = [s for s in subjects if s["kind"] == found["kind"] and s is not found]
    # The ones either side of it in the list, so every page is linked from
    # several others and not the same dozen from all of them.
    at = sum(s["name"].lower() < found["name"].lower() for s in beside)
    beside.sort(key=lambda s: s["name"].lower())
    near = (beside[at:] + beside[:at])[:10]
    template = (_ROOT / "demo" / "first.html").read_text(encoding="utf-8")
    return HTMLResponse(first_pages.render_subject(
        template, found, shipped.get("begins") or {}, price=price, price_on=on,
        has_page=pages.__contains__, beside=near), headers={"Cache-Control": "no-cache"})


@app.api_route("/first/{slug}/feed.xml", methods=["GET", "HEAD"], include_in_schema=False)
async def first_feed(slug: str) -> Response:
    found = _first_subject(slug)
    if found is None:
        raise HTTPException(status_code=404, detail="Nothing by that name.")
    # An hour: it changes with a deploy, and feed readers ask all day.
    return Response(first_pages.feed(found), media_type="application/atom+xml",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/v1/first", dependencies=[Depends(public_rate_limit)])
async def first_list() -> JSONResponse:
    """Every subject, and which show named it first."""
    subjects, shipped = _first_board()
    if not subjects:
        raise HTTPException(status_code=503, detail="unavailable")
    return JSONResponse({"built_at": shipped["built_at"], "through": shipped["through"],
                         "recordings": shipped["recordings"],
                         "subjects": [{"slug": s["slug"], "name": s["name"], "symbol": s["symbol"],
                                       "kind": s["kind"], "first": first_said.headline(s),
                                       "date": s["shows"][0]["date"]} for s in subjects]},
                        headers={"Cache-Control": "public, max-age=300"})


@app.get("/v1/first/{slug}", dependencies=[Depends(public_rate_limit)])
async def first_subject(slug: str) -> JSONResponse:
    """One subject: each show's first mention, quoted, linked and priced."""
    found = _first_subject(slug)
    if found is None:
        raise HTTPException(status_code=404, detail="Nothing by that name.")
    return JSONResponse(first_said.public(found, *await _first_price(found)),
                        headers={"Cache-Control": "public, max-age=300"})


@app.get("/og/first/{slug}.png", include_in_schema=False)
async def first_card(request: Request, slug: str):
    """A subject's share card. Drawn once for each set of words and kept,
    the way the guests' are."""
    found = _first_subject(slug)
    if found is None:
        raise HTTPException(status_code=404, detail="Nothing by that name.")
    words = first_pages.card_words(found)
    tag = f'W/"{og_card.etag("first-1|" + "|".join(words))}"'
    headers = {"ETag": tag, "Cache-Control": "public, max-age=3600"}
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers=headers)
    kept = _FIRST_CARDS.get(slug)
    if kept is None or kept[0] != tag:
        try:
            kept = (tag, await asyncio.to_thread(og_card.render_first, *words))
        except Exception:                                       # noqa: BLE001
            logger.exception("first card render failed")
            return RedirectResponse("/demo/og-home.png", status_code=302)
        _FIRST_CARDS[slug] = kept
    return Response(kept[1], media_type="image/png", headers=headers)


def _first_answer(query: str) -> dict | None:
    """The front door's answer to "who first talked about X", from the
    file, or None when the question is not exactly that."""
    subjects, shipped = _first_board()
    try:
        asked = first_said.read_question(query, subjects)
        made = first_said.answer(asked[0], shipped.get("begins") or {}, asked[1]) if asked else None
    except Exception:                                           # noqa: BLE001
        # The ordinary search can still answer it.
        logger.exception("who said it first failed")
        return None
    if made is None:
        return None
    text, rows = made
    return {"archive": {"key": "first", "label": "every show we have",
                        "href": f"/first/{asked[0]['slug']}"},
            "considered": [], "hits": first_said.hits(rows), "answer": text}


# demo/seen.js, once a page has been used by somebody. Told the page's
# path and nothing else.
_seen_rate_limit = RateLimiter(rpm=30)


@app.post("/v1/seen", dependencies=[Depends(_seen_rate_limit)], include_in_schema=False)
async def seen(request: Request) -> Response:
    if request.headers.get("sec-fetch-site", "same-origin") == "same-origin":
        path = (await request.body())[:200].decode("utf-8", "replace").strip()
        TRAFFIC.seen(path, RateLimiter._client_ip(request),
                     request.headers.get("user-agent"))
    return Response(status_code=204)


@app.get("/llms.txt", include_in_schema=False)
async def llms_txt(request: Request) -> PlainTextResponse:
    text = (_ROOT / "demo" / "llms.txt").read_text(encoding="utf-8")
    return PlainTextResponse(render_llms(text, await _archive_sizes(request)))


# Asked for by every crawler before anything else, and a 404 until 20
# November 2026. An hour's cache: both change only with a deploy or a new
# recording, and a crawler asks for robots.txt on every visit.
_CRAWLER_CACHE = {"Cache-Control": "public, max-age=3600"}


# HEAD as well as GET: a checker that asks only whether the file is there
# was told 405, which reads as "no robots.txt".
@app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
async def robots_txt() -> PlainTextResponse:
    return PlainTextResponse(seo.robots_txt(), headers=_CRAWLER_CACHE)


async def _newest_recordings(request: Request) -> dict[str, str]:
    """archive -> the day of its newest recording, for the sitemap.

    Whatever cannot be read is left out, and its pages are then listed
    without a date: a sitemap is still a sitemap without one.
    """
    found: dict[str, str] = {}
    sizes = await _archive_sizes(request)
    for name, archive in ((sizes or {}).get("by") or {}).items():
        if archive.get("last"):
            found[name] = str(archive["last"])[:10]
    try:
        days = [str(e.get("published_at") or "")[:10]
                for e in _episodes_by_id().values()]
        found["podcast"] = max(d for d in days if d)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not date the Market Bubble pages: %s", exc)
    return found


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
async def sitemap_xml(request: Request) -> Response:
    catalog = _episode_catalog()
    more = [(episode_pages.address(e["id"]), e["date"]) for e in catalog]
    if catalog:
        more.insert(0, (f"{seo.SITE}/episodes", catalog[0]["date"]))
    subjects, shipped = _first_board()
    if subjects:
        more.append((f"{seo.SITE}/first", shipped.get("built_at") or ""))
        # Dated by its newest row: that is when the page last said more.
        more += [(first_pages.address(s["slug"]), s["shows"][-1]["date"]) for s in subjects]
    return Response(seo.sitemap_xml(await _newest_recordings(request), more),
                    media_type="application/xml", headers=_CRAWLER_CACHE)


# Google Search Console's proof that this site is ours, for the Chrome Web
# Store's "official URL" on the extension's listing. The file is public by
# design and holds only its own name; Google asks for it to stay up after
# verifying. Served at the root and under /home/, the two properties it
# can be checked as.
_GOOGLE_VERIFICATION = "google925ad965c5e0aab5.html"


@app.get(f"/{_GOOGLE_VERIFICATION}", include_in_schema=False)
@app.get(f"/home/{_GOOGLE_VERIFICATION}", include_in_schema=False)
async def google_verification() -> PlainTextResponse:
    return PlainTextResponse(f"google-site-verification: {_GOOGLE_VERIFICATION}",
                             media_type="text/html")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    """Browsers and crawlers ask the root for this whatever a page links,
    and every one of those requests was a 404."""
    return FileResponse(_ROOT / "demo" / "favicon.ico", media_type="image/x-icon")


app.mount("/widget", StaticFiles(directory=_ROOT / "widget"), name="widget")
app.mount("/demo", StaticFiles(directory=_ROOT / "demo", html=True), name="demo")

# Static files shipped with no Cache-Control at all, only an etag — which
# lets a browser serve a stale copy without ever asking. The practical cost
# is that a deploy is invisible: you change a page, load it, and see the old
# one, which is indistinguishable from the change not working. That cost an
# hour of chasing a streaming bug that had already been fixed.
#
# HTML revalidates every time. The etag makes that a 304 with no body, so it
# is close to free and a deploy shows up immediately. Images keep a real
# cache lifetime — they change rarely and are the only heavy thing here.
@app.middleware("http")
async def cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    # 2xx only: /home answers with a redirect to /demo/home.html, and
    # counting both made every visit to the front door two page views.
    if request.method == "GET" and 200 <= response.status_code < 300:
        TRAFFIC.page(path, RateLimiter._client_ip(request),
                     request.headers.get("user-agent"), request.headers.get("referer"))
    if path.endswith((".html", "/")) or path.startswith("/demo") and "." not in path.rsplit("/", 1)[-1]:
        response.headers.setdefault("Cache-Control", "no-cache")
    elif path.endswith((".png", ".jpg", ".jpeg", ".svg", ".webp", ".ico")):
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
    elif path.endswith((".js", ".css")):
        # Unhashed filenames, so they must revalidate too or a shipped fix
        # sits unused in a cache. CSS matched nothing here until ui.css
        # became shared: with no Cache-Control at all a browser is free to
        # invent one from Last-Modified, so a restyle could land and a
        # returning visitor keep the old stylesheet with the new markup —
        # the same invisible-deploy failure this block was written for,
        # only harder to spot because the page still renders.
        response.headers.setdefault("Cache-Control", "no-cache")
    elif path.endswith((".woff2", ".woff", ".ttf")):
        # Hashed by content in practice and never edited in place.
        response.headers.setdefault("Cache-Control", "public, max-age=604800")
    return response


# What a browser enforces on the visitor's side. None of these were sent
# until 30 Oct 2026, so any site could frame these pages under its own
# overlay, and a file served with the wrong type could be sniffed into
# running as script.
#
# Not a full Content-Security-Policy: every page's script is inline and
# each one plays YouTube and X embeds, so a strict policy is a rewrite of
# the pages, and a loose one would block nothing. This keeps the parts
# that cost nothing: only this site and lexthedev.com may frame it, no
# <base> tag can repoint relative links, and no plugins.
#
# Referrer-Policy is the browser default, written down. no-referrer would
# break the YouTube embeds, which refuse to play without an origin.
_SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Content-Security-Policy": ("frame-ancestors 'self' https://lexthedev.com "
                                "https://*.lexthedev.com; base-uri 'self'; "
                                "object-src 'none'"),
}


# The other names this service answers to. Every episode page was served in
# full on each of them, so a crawler had three copies of the site to read
# and Google three addresses to choose between.
_OTHER_HOSTS = frozenset({"concierge.lexthedev.com", "support.lexthedev.com",
                          "tokens.lexthedev.com", "marketbubble-search.onrender.com"})


@app.middleware("http")
async def one_address(request: Request, call_next):
    path = request.url.path
    if (path.startswith(("/episodes", "/first", "/posts", "/elon/posts"))
            and request.method in ("GET", "HEAD")
            and (request.headers.get("host") or "").split(":")[0].lower() in _OTHER_HOSTS):
        # Only a path a page could have. Anything else is a 404 here.
        if re.fullmatch(r"/(?:episodes|first|posts|elon/posts)(?:/[\w-]{1,40})?/?", path):
            return RedirectResponse(url=f"{seo.SITE}{path}", status_code=301)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    # Which addresses stay out of search: see app/seo.py. Here because it
    # is one more header decided by the path, on every reply.
    crawl = seo.robots_header(request.url.path)
    if crawl:
        response.headers.setdefault("X-Robots-Tag", crawl)
    return response


# How big a request body may be, by path, checked before anything reads it.
# FastAPI parses a whole JSON body before any limiter runs, so a 30 MB body
# that was going to be refused anyway still cost 160 MB of memory first, on
# a 2 GB instance with one process (found in review, 1 Nov 2026). The
# largest real bodies: an admin ingest of whole episodes, a few MB; a chat
# with its history, 60,000 characters; an extension question, 500.
_BODY_LIMITS = (("/v1/ingest", 20_000_000), ("/v1/podcast/ingest", 20_000_000),
                ("/v1/x/", 16_000))
_BODY_LIMIT = 256_000


def _body_limit(path: str) -> int:
    for prefix, limit in _BODY_LIMITS:
        if path == prefix or (prefix.endswith("/") and path.startswith(prefix)):
            return limit
    return _BODY_LIMIT


class _BodyLimit:
    """413 for a body over its path's limit, before the app reads a byte.

    A declared Content-Length is checked as is (the server holds the client
    to it). A body sent without one is read here, up to the limit, and
    handed on, so a chunked upload can't get round the check.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)
        limit = _body_limit(scope["path"])
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None:
            if not declared.isdigit() or int(declared) > limit:
                return await self._refuse(send)
            return await self.app(scope, receive, send)
        parts, size = [], 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            parts.append(message.get("body", b""))
            size += len(parts[-1])
            if size > limit:
                return await self._refuse(send)
            if not message.get("more_body"):
                break
        body, given = b"".join(parts), False

        async def replay():
            nonlocal given
            if given:
                return await receive()
            given = True
            return {"type": "http.request", "body": body, "more_body": False}
        await self.app(scope, replay, send)

    @staticmethod
    async def _refuse(send):
        payload = b'{"detail":"Request body too large."}'
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(payload)).encode())]})
        await send({"type": "http.response.body", "body": payload})


app.add_middleware(_BodyLimit)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
    """422 with what was wrong, but not the value that was wrong.

    FastAPI's own reply echoes each bad value back. A lone half of an emoji
    pair in a question can't be encoded, so that reply raised and became a
    500 with a traceback in the log (found in review, 1 Nov 2026). Written
    with ensure_ascii, so anything that does come back is escaped.
    """
    errors = [{"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
              for e in exc.errors()]
    return Response(json.dumps({"detail": errors}), status_code=422,
                    media_type="application/json")



def get_retriever(request: Request) -> Retriever:
    return request.app.state.retriever


def get_agent(request: Request) -> ConciergeAgent:
    return request.app.state.agent


def get_clawpump_agent(request: Request) -> ClawPumpAgent:
    return request.app.state.clawpump_agent


def get_answers(request: Request) -> AnswerCache:
    return request.app.state.answers


def get_usage(request: Request) -> UsageLedger:
    return request.app.state.usage


def get_pipeline(request: Request) -> IngestionPipeline:
    return request.app.state.pipeline


def get_podcast(request: Request) -> PodcastIndex:
    return request.app.state.podcast


def get_summaries(request: Request) -> SummaryStore:
    return request.app.state.summaries


@app.exception_handler(voyage_error.RateLimitError)
async def _voyage_rate_limit(request: Request, exc: voyage_error.RateLimitError):
    # Embedding quota exhausted (free-tier 3 RPM, or a spike). Fail soft.
    logger.warning("Voyage rate limit on %s", request.url.path)
    return JSONResponse(
        status_code=503,
        content={"detail": "Search is busy right now — try again in a moment."},
        headers={"Retry-After": "10"},
    )


@app.exception_handler(pinecone_error.RateLimitError)
async def _pinecone_rate_limit(request: Request, exc: pinecone_error.RateLimitError):
    # The vector store refusing to read. On 19 Oct 2026 that was the
    # project's monthly egress cap, hit by a week of reading whole
    # transcripts back out of the index, and every search on five archives
    # came back "Something went wrong" until the first of the month. A
    # paused store is not a bug in the question, so it says so and asks
    # for a retry later rather than at once.
    logger.error("Pinecone refused a read on %s: %s", request.url.path,
                 str(exc)[:160])
    return JSONResponse(
        status_code=503,
        content={"detail": "The archive is paused for the moment. Try again later."},
        headers={"Retry-After": "600"},
    )


@app.exception_handler(voyage_error.VoyageError)
async def _voyage_error(request: Request, exc: voyage_error.VoyageError):
    logger.error("Voyage error on %s: %s", request.url.path, exc)
    return JSONResponse(
        status_code=502, content={"detail": "Embedding provider error."}
    )


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    # Last-resort net: an unexpected error returns a clean JSON 500, never
    # a raw stack-trace page. Logged with the path for debugging.
    logger.exception("Unhandled error on %s", request.url.path)
    return JSONResponse(
        status_code=500, content={"detail": "Something went wrong. Please retry."}
    )


# Which page a bare domain lands on, by hostname. Search and the concierge
# are the same service, so without this every custom domain would land on the
# same page and one of the two tools would only be reachable as a path under
# the other. Matching on the leading label keeps it working for any domain
# pointed at this service rather than hardcoding one.
_HOST_LANDING = {
    "concierge": "/demo/concierge.html",
    "support": "/demo/concierge.html",
    "search": "/demo/home.html",
    "tokens": "/demo/assets.html",
    "assets": "/demo/assets.html",
}
_DEFAULT_LANDING = "/demo/home.html"


# Short paths for the two newer archives.
#
# They live at /demo/elon.html and /demo/mcg.html because that is where
# the static files are, and "demo" is a poor thing to have in a URL
# somebody is asked to click from a post -- it undersells the archive and
# reads as unfinished. A redirect costs nothing and the file stays put.
#
# One route per path rather than a "/{anything}" catch-all. The catch-all
# was tried and it swallowed /healthz, because FastAPI matches in
# registration order and every single-segment route declared after it
# became unreachable. A liveness probe returning 404 is how a deploy
# fails to come up at all.
#
# 301, because these are permanent and that is what lets X and anything
# else cache the canonical address.
# The query string rides along. It was dropped, which broke the one tool
# there is for a stale social card: X keys its card cache on the URL, so a
# fresh ?v= is how you force a re-scrape, and /finance?v=2 was arriving at
# the page as plain /demo/finance.html. The card stayed stale and there was
# no way to shift it.
def _shortcut(path: str, target: str) -> None:
    async def go(request: Request) -> RedirectResponse:
        query = request.url.query
        # A target that already carries a query (a streamer's page is
        # told whose it is that way) takes the visitor's after it.
        joined = f"{target}{'&' if '?' in target else '?'}{query}"
        return RedirectResponse(url=joined if query else target,
                                status_code=301)
    app.get(path, include_in_schema=False)(go)


# The bare domain opened Market Bubble's page until 22 Dec 2026: 114 of the
# 2,654 hours here. It opens the search over all of them now, and Market
# Bubble has a path of its own like every other archive.
for _path, _target in (("/home", "/demo/home.html"),
                       ("/marketbubble", "/demo/podcast.html"),
                       ("/elon", "/demo/elon.html"),
                       ("/musk", "/demo/elon.html"),
                       ("/mcg", "/demo/mcg.html"),
                       ("/mcg/assets", "/demo/mcg-assets.html"),
                       ("/finance", "/demo/finance.html"),
                       ("/threadguy", "/demo/threadguy.html"),
                       ("/threadguy/tokens", "/demo/threadguy-assets.html"),
                       ("/threadguy/assets", "/demo/threadguy-assets.html"),
                       ("/threadguy/calls", "/demo/threadguy-calls.html"),
                       ("/rasmr", "/demo/rasmr.html"),
                       ("/record", "/demo/finance.html"),
                       ("/mcg/tokens", "/demo/mcg-assets.html"),
                       ("/calls", "/demo/calls.html"),
                       ("/early", "/demo/early.html"),
                       ("/polymarket", "/demo/polymarket.html"),
                       ("/sponsors", "/demo/sponsors.html"),
                       ("/metrics", "/demo/metrics.html"),
                       ("/posts", "/demo/posts.html"),
                       ("/elon/posts", "/demo/elon-posts.html"),
                       ("/method", "/demo/how-it-works.html"),
                       ("/extension/privacy", "/demo/extension-privacy.html")):
    _shortcut(_path, _target)


# A show's own search, as a box to put on that show's site:
#   <iframe src="https://search.lexthedev.com/embed/mcg" ...>
# (name, page, what it asks, an example question, the image its link shows)
_EMBEDS = {
    "marketbubble": ("Market Bubble", "/marketbubble", "/v1/podcast/search/stream",
                     "what did ansem say about zcash", "og-broadcast.png?v=2"),
    "mcg": ("MCG Live", "/mcg", "/v1/mcg/search/stream", "what is clawpump and who built it",
            "og-mcg.png?v=2"),
    "threadguy": ("ThreadGuy", "/threadguy", "/v1/threadguy/search/stream",
                  "what does threadguy think of hyperliquid", "og-threadguy.png?v=6"),
    "rasmr": ("rasmr", "/rasmr", "/v1/rasmr/search/stream", "why did rasmr sell all his hype",
              "og-rasmr.png?v=2"),
}


@app.api_route("/embed/{show}", methods=["GET", "HEAD"], include_in_schema=False)
async def embed_page(show: str, theme: str = "dark") -> HTMLResponse:
    if show not in _EMBEDS:
        raise HTTPException(status_code=404, detail="No search by that name.")
    name, page, endpoint, example, image = _EMBEDS[show]
    template = (_ROOT / "demo" / "embed.html").read_text(encoding="utf-8")
    # The one page any site may frame. It takes no login and holds nothing
    # of the visitor's, so there is nothing to be tricked into clicking.
    return HTMLResponse(guest_pages.fill(template, {
        "name": name, "page": f"{seo.SITE}{page}", "endpoint": endpoint, "example": example,
        "self": f"{seo.SITE}/embed/{show}", "image": f"{seo.SITE}/demo/{image}",
        "theme": "light" if theme == "light" else "dark"}),
        headers={"Cache-Control": "public, max-age=3600",
                 "Content-Security-Policy": "frame-ancestors *; base-uri 'self'; "
                                            "object-src 'none'"})


@app.get("/", include_in_schema=False)
async def root(request: Request) -> RedirectResponse:
    # Bare domain -> the page that hostname is for; the search over every
    # archive is the default. A question in the address rides along.
    host = (request.headers.get("host") or "").split(":")[0].lower()
    label = host.split(".")[0] if "." in host else ""
    landing = _HOST_LANDING.get(label, _DEFAULT_LANDING)
    query = request.url.query
    return RedirectResponse(url=f"{landing}?{query}" if query else landing)


# Admin-gated. It reports what the service costs to run, how many calls each
# surface takes and which models answer them — operational detail about a
# business, sitting open to anyone who guessed the path. Nothing here is a
# credential, which is why it was public; that is not the same as it being
# nobody else's business.
@app.get("/v1/usage", dependencies=[Depends(require_admin)])
async def usage_report(usage: UsageLedger = Depends(get_usage)) -> dict:
    """Model spend per day and per surface, priced from published rates.

    An estimate, not a mirror of the Anthropic console — there is no API for
    an account balance. It is derived from the token counts on real
    responses rather than from request counts, so it is close.
    """
    return usage.report()


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


# ─── one door, four rooms ─────────────────────────────────────────────────
#
# Two people in two days said the same thing: there is no single page that
# holds the whole archive, so someone arriving has to already know which of
# the four to pick before they can ask anything. The four pages stay as they
# are; this is the front door that sends people to the right one.
#
# Retrieval runs against all four and only the best-scoring archive is asked
# to answer. That is the point rather than an optimisation: an answer blended
# from four corpora would quietly undo the rule the whole project rests on,
# which is that a citation about the broadcast can never come from a Tesla
# interview. One question, one archive, and the page says which.
#
# Retrieval is embedding plus rerank with no model call, so fanning out four
# ways costs four cheap reads and one expensive one, not four expensive ones.
_ROOMS = [("podcast", "Market Bubble", "/marketbubble"),
          ("mcg", "MCG Live", "/mcg"),
          ("elon", "Elon Musk", "/elon"),
          ("tradfi", "The Record", "/finance"),
          ("threadguy", "ThreadGuy", "/threadguy"),
          ("rasmr", "rasmr", "/rasmr")]


# Whose show is whose. A question that names a host is asking about that
# show, and the raw score should not overrule it on a near-tie: "what is
# ansem's price target for zcash" went to ThreadGuy, which talks about
# Zcash more, 0.535 to Market Bubble's 0.502, and came back with nothing,
# while Market Bubble had his own answer.
_HOSTS = {
    # Ansem the person, not $ANSEM the coin or AnsemHack the hackathon:
    # "what is the ansem hackathon prize pool, in the MCG archive" was
    # sent to Market Bubble by this rule, which refused, while MCG had the
    # answer on air at 6:48. That was the hackathon demo.
    "podcast": re.compile(r"(?<!\$)\b(?:ansem(?!\s*(?:hack|coin|token))|banks|faze banks)\b",
                          re.I),
    "threadguy": re.compile(r"\b(?:threadguy|thread guy)\b", re.I),
    # His name and his handle, spelled the way app/podcast.py already
    # matches him. The transcripts hear "rasmer" and "razzmer", but a
    # question is typed, and people type it off the handle.
    "rasmr": re.compile(r"\brasmr(?:_eth)?\b", re.I),
    "elon": re.compile(r"\b(?:elon|musk)\b", re.I),
}
# How far behind the leader the named show may be and still answer. A wide
# gap means the named show really does not have it.
HOST_MARGIN = 0.15
HOST_FLOOR = 0.30


# Saying which archive outranks everything else. The front door's own
# example of how to pick one is to name it.
_ARCHIVE_NAMES = {
    "podcast": re.compile(r"\bmarket bubble\b", re.I),
    "mcg": re.compile(r"\bmcg\b", re.I),
    "threadguy": re.compile(r"\bthread ?guy'?s? (?:archive|stream|show)", re.I),
    "rasmr": re.compile(r"\brasmr'?s? (?:archive|stream|show)", re.I),
    "tradfi": re.compile(r"\bthe record\b", re.I),
    "elon": re.compile(r"\belon (?:archive|interviews?)\b", re.I),
}


def _prefer_named(probes: list[dict], query: str) -> list[dict]:
    """The archive the question names first, if it has anything. Failing
    that, the named host's archive first, when it is close enough to the
    best. Unchanged when nothing is named, or two archives are."""
    asked = [k for k, rx in _ARCHIVE_NAMES.items() if rx.search(query or "")]
    if len(asked) == 1:
        pick = next((p for p in probes if p["key"] == asked[0] and p["hits"]), None)
        if pick is not None:
            return [pick] + [p for p in probes if p is not pick]
    named = [k for k, rx in _HOSTS.items() if rx.search(query or "")]
    if len(named) != 1 or not probes:
        return probes
    best = probes[0]["score"]
    pick = next((p for p in probes if p["key"] == named[0]), None)
    if (pick is None or pick is probes[0] or not pick["hits"]
            or pick["score"] < HOST_FLOOR or best - pick["score"] > HOST_MARGIN):
        return probes
    return [pick] + [p for p in probes if p is not pick]


async def _probe_rooms(live: list, query: str, top_k) -> list[dict]:
    """Every archive searched at once, best score first, the named host's
    show first on a near-tie."""
    async def probe(entry):
        name, label, href, idx = entry
        try:
            hits = await idx.retrieve(query, top_k=top_k, newer=False)
        except pinecone_error.RateLimitError:
            # The store itself is paused, so every room is, and "nothing
            # scored" would be a false answer: the handler above says
            # what is actually happening.
            raise
        except Exception:                                     # noqa: BLE001
            # One archive being unreachable must not take the door down.
            return {"key": name, "label": label, "href": href,
                    "score": 0.0, "hits": []}
        top = max((getattr(h, "score", 0.0) or 0.0) for h in hits) if hits else 0.0
        return {"key": name, "label": label, "href": href,
                "score": top, "hits": hits, "when": when_found()}

    probes = await asyncio.gather(*(probe(e) for e in live))
    return _prefer_named(sorted(probes, key=lambda p: -p["score"]), query)


def _considered(probes: list[dict]) -> list[dict]:
    return [{"key": p["key"], "label": p["label"], "href": p["href"],
             "score": round(p["score"], 4)} for p in probes]


@app.post("/v1/search",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def search_everything(
    body: PodcastSearchRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Ask every archive, answer from the one that knows."""
    _track("front_door_searches", q=body.query[:120])
    live = [(key, label, href, idx)
            for key, label, href in _ROOMS
            if (idx := getattr(request.app.state, key, None)) is not None]
    if not live:
        raise HTTPException(status_code=503, detail="No archive is loaded.")

    key = make_key(_timed(body.query), surface="front-door", top_k=body.top_k)
    cached = answers.get(key)
    if cached is not None:
        _refund_budgets(request)
        return cached
    # Every show at once, which no single archive below can answer for.
    first = _first_answer(body.query)
    if first is not None:
        _refund_budgets(request)
        return {"question": body.query, **first}

    probes = await _probe_rooms(live, body.query, body.top_k)
    best = probes[0]
    if not best["hits"]:
        return {"question": body.query, "archive": None,
                "answer": PODCAST_REFUSAL, "hits": [],
                "considered": _considered(probes)}

    index = dict((k, i) for k, _, _, i in live)[best["key"]]
    result = await index.search(body.query, top_k=body.top_k)
    note = (first_said.one_show_note(body.query, best["label"])
            if result.answer != PODCAST_REFUSAL else "")
    payload = {
        "question": body.query,
        "archive": {"key": best["key"], "label": best["label"],
                    "href": best["href"]},
        "answer": f"{result.answer}\n\n{note}" if note else result.answer,
        "hits": [h.model_dump() if hasattr(h, "model_dump") else dict(h)
                 for h in (result.hits or [])],
        # What the others scored, so the page can offer a second opinion
        # when the winner was close rather than pretending the routing
        # was obvious.
        "considered": _considered(probes),
    }
    answers.put(key, payload)
    return payload


def _frame(data, event: str | None = None) -> str:
    """One server-sent event: an optional name and a JSON payload."""
    return (f"event: {event}\n" if event else "") + f"data: {json.dumps(data)}\n\n"


@app.post("/v1/search/stream",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def search_everything_stream(
    body: PodcastSearchRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    """The front door, streamed: what every archive scored, then the
    winner's passages, then its answer as it is written.

    The page used to wait for the whole answer before showing a word, so
    a question sat on "searching" for five seconds. And the winner was
    searched twice, once to score it and again inside search(); its
    passages from the first search are what the answer is written from.
    """
    _track("front_door_searches", q=body.query[:120], stream=True)
    live = [(key, label, href, idx)
            for key, label, href in _ROOMS
            if (idx := getattr(request.app.state, key, None)) is not None]
    if not live:
        raise HTTPException(status_code=503, detail="No archive is loaded.")
    key = make_key(_timed(body.query), surface="front-door-stream", top_k=body.top_k)
    cached = answers.get(key) if answers.enabled else None

    # Every show at once, which no single archive below can answer for.
    first = None if cached else _first_answer(body.query)
    if first is not None:
        _refund_budgets(request)
        cached = first

    async def event_source():
        if cached:
            yield _frame({"archive": cached["archive"],
                        "considered": cached["considered"]}, "rooms")
            yield _frame(cached["hits"], "hits")
            yield _frame({"text": cached["answer"]})
            yield _frame({}, "done")
            return
        try:
            probes = await _probe_rooms(live, body.query, body.top_k)
        except asyncio.CancelledError:
            raise
        except Exception as exc:                              # noqa: BLE001
            logger.exception("front door probe failed: %s", exc)
            yield _frame({"detail": "stream failed"}, "error")
            return
        considered = _considered(probes)
        best = probes[0]
        if not best["hits"]:
            yield _frame({"archive": None, "considered": considered}, "rooms")
            yield _frame({"text": PODCAST_REFUSAL})
            yield _frame({}, "done")
            return
        archive = {"key": best["key"], "label": best["label"],
                   "href": best["href"]}
        yield _frame({"archive": archive, "considered": considered}, "rooms")
        index = dict((k, i) for k, _, _, i in live)[best["key"]]
        # The winner alone is asked what was said since.
        recall(best["when"])
        hits = await index.with_newer(body.query, best["hits"])
        enriched = [h.model_dump() if hasattr(h, "model_dump") else dict(h)
                    for h in hits]
        yield _frame(enriched, "hits")
        whole = []
        try:
            async for delta in index.answer_stream(body.query, hits):
                if delta == "\x00REFUSAL\x00":
                    yield _frame({"text": PODCAST_REFUSAL}, "refusal")
                    return
                whole.append(delta)
                yield _frame({"text": delta})
            note = first_said.one_show_note(body.query, best["label"])
            if whole and note:
                whole.append(f"\n\n{note}")
                yield _frame({"text": whole[-1]})
            # Complete answers only: a stream that died halfway would be
            # replayed instantly, forever, to everyone who asks it again.
            if whole and answers.enabled:
                answers.put(key, {"archive": archive, "considered": considered,
                                  "hits": enriched, "answer": "".join(whole)})
            yield _frame({}, "done")
        except asyncio.CancelledError:
            raise
        except Exception as exc:                              # noqa: BLE001
            logger.exception("front door stream failure: %s", exc)
            yield _frame({"detail": "stream failed"}, "error")

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# What a question gets when nothing in the recording is close to it.
EPISODE_REFUSAL = "Nothing in this episode is about that."


@app.post("/v1/episodes/{episode_id}/ask",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def ask_episode(
    episode_id: str,
    body: EpisodeAskRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    """A question about one recording, answered from that recording alone.

    Streamed as the front door is: `hits`, then the answer in pieces, then
    `done`. Only for an episode that has a page.
    """
    found = (next((e for e in _episode_catalog() if e["id"] == episode_id), None)
             if episode_pages.is_id(episode_id) else None)
    if found is None:
        _refund_budgets(request)
        raise HTTPException(status_code=404, detail="No episode at that address.")
    index = getattr(request.app.state, found["archive"], None)
    if index is None:
        _refund_budgets(request)
        raise HTTPException(status_code=503, detail="No archive is loaded.")
    _track("episode_searches", q=body.query[:120], episode=episode_id)
    key = make_key(body.query, surface=f"episode:{episode_id}")
    cached = answers.get(key) if answers.enabled else None
    if cached:
        _refund_budgets(request)

    async def event_source():
        if cached:
            yield _frame(cached["hits"], "hits")
            yield _frame({"text": cached["answer"]})
            yield _frame({}, "done")
            return
        try:
            hits = await index.retrieve(body.query, episode_id=episode_id)
            if not hits:
                yield _frame({"text": EPISODE_REFUSAL})
                yield _frame({}, "done")
                return
            rows = []
            for hit in hits:
                row = hit.model_dump() if hasattr(hit, "model_dump") else dict(hit)
                # Where the passage starts on YouTube, so it plays on the
                # page. A broadcast's own seconds are not its upload's.
                row["yt"] = episode_pages.on_youtube(
                    episode_id, row.get("start_seconds"), youtube_moment)
                rows.append(row)
            yield _frame(rows, "hits")
            whole = []
            async for delta in index.answer_stream(body.query, hits):
                if delta == "\x00REFUSAL\x00":
                    yield _frame({"text": PODCAST_REFUSAL}, "refusal")
                    return
                whole.append(delta)
                yield _frame({"text": delta})
            if whole and answers.enabled:
                answers.put(key, {"hits": rows, "answer": "".join(whole)})
            yield _frame({}, "done")
        except asyncio.CancelledError:
            raise
        except Exception as exc:                              # noqa: BLE001
            logger.exception("episode question failed: %s", exc)
            yield _frame({"detail": "stream failed"}, "error")

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# The mint, and the one number Jupiter's verification wants to be able to
# poll. Manual entry was the alternative and it is wrong the moment it is
# typed: 15% of the creator fee buys $MBS back and burns it on every claim,
# so supply falls continuously and a figure keyed in today misprices the
# token everywhere Jupiter's data is consumed.
#
# Circulating is the on-chain supply, unadjusted. Burned tokens are already
# gone from it, there is no vesting schedule and no treasury allocation to
# subtract: the dev wallet holds 0.16%. Anything more elaborate would be a
# judgement call presented as a fact.
_MBS_MINT = "8VjFid8BVGcTPpUzf4PAWsA5nHJ5h2GQNXPEjyr2mF7t"
_SOLANA_RPC = os.environ.get("SOLANA_RPC", "https://api.mainnet-beta.solana.com")
_SUPPLY_TTL = 300.0
_supply_cache: dict[str, float] = {}


@app.get("/v1/token/circulating-supply")
async def circulating_supply() -> dict:
    """Live circulating supply, in the shape Jupiter's verifier expects.

    Cached for five minutes: this is polled by other people's
    infrastructure, and a public RPC that gets hammered starts refusing.

    On an RPC failure the last good value is served rather than an error.
    A supply endpoint that 500s reads as a broken project to whatever is
    polling it, and a five-minute-old number is true to eight decimal
    places for a token that only burns.
    """
    import httpx

    now = time.time()
    cached = _supply_cache.get("value")
    if cached is not None and now - _supply_cache.get("at", 0.0) < _SUPPLY_TTL:
        return {"circulatingSupply": cached}

    body = {"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply",
            "params": [_MBS_MINT]}
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            response = await http.post(_SOLANA_RPC, json=body)
        response.raise_for_status()
        amount = response.json()["result"]["value"]["uiAmount"]
        if amount is None:
            raise ValueError("no uiAmount in the RPC response")
        _supply_cache.update(value=float(amount), at=now)
        return {"circulatingSupply": float(amount)}
    except Exception as exc:                                   # noqa: BLE001
        logger.warning("circulating supply read failed: %s", str(exc)[:120])
        if cached is not None:
            return {"circulatingSupply": cached}
        raise HTTPException(status_code=503,
                            detail="supply unavailable") from exc


@app.get("/x-bot/status")
async def x_bot_status(request: Request) -> dict:
    """Whether the mention bot is alive, and which build is running.

    Deliberately unauthenticated and free of anything sensitive: the point
    of this endpoint is that checking it is cheap enough to be automated,
    and a check nobody can run without a token is a check nobody runs. It
    carries no credentials, no user data and no file paths — counters, a
    commit hash, and how long since the loop last completed a cycle.
    """
    beat = getattr(request.app.state, "x_bot_heartbeat", None)
    if beat is None:
        return {"enabled": False, "healthy": True, "version": "unknown",
                "note": "no heartbeat — app started without one"}
    return beat.report()


@app.post("/v1/chat", response_model=ChatResponse,
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def chat(
    body: ChatRequest,
    request: Request,
    retriever: Retriever = Depends(get_retriever),
    agent: ConciergeAgent = Depends(get_agent),
    answers: AnswerCache = Depends(get_answers),
    usage: UsageLedger = Depends(get_usage),
) -> ChatResponse:
    _track("concierge_chats")
    key = make_key(body.message, surface="concierge", brief=body.brief) \
        if _cacheable(body) and not body.filters else None
    if key:
        cached = answers.get(key)
        if cached is not None:
            usage.record("concierge", cached.model, None, cached=True)
            _refund_budgets(request)
            return cached
    chunks = await retriever.search(body.message, filters=body.filters)
    try:
        response = await agent.answer(
            body.message, body.history, chunks, brief=body.brief
        )
        _classify_outcome(body.message, chunks, response.answer, response.refused)
        if key:
            answers.put(key, response)
        return response
    except anthropic.RateLimitError as exc:
        raise HTTPException(
            status_code=429, detail="Upstream rate limit; retry shortly."
        ) from exc
    except anthropic.APIStatusError as exc:
        logger.error("Anthropic API error %s: %s", exc.status_code, exc.message)
        raise HTTPException(status_code=502, detail="Model provider error.") from exc
    except anthropic.APIConnectionError as exc:
        raise HTTPException(
            status_code=503, detail="Model provider unreachable."
        ) from exc


@app.post("/v1/clawpump/chat", response_model=ChatResponse,
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def clawpump_chat(
    body: ChatRequest,
    request: Request,
    retriever: Retriever = Depends(get_retriever),
    agent: ClawPumpAgent = Depends(get_clawpump_agent),
    answers: AnswerCache = Depends(get_answers),
    usage: UsageLedger = Depends(get_usage),
) -> ChatResponse:
    """Support answers grounded ONLY in ClawPump's documentation.

    Shares the retriever with the Bullpen concierge — same index, same
    embedding model — and separates the two by namespace. `body.filters` is
    deliberately not forwarded: on this route the caller does not get to
    influence what is searched, because the one thing that must never happen
    here is answering from another product's docs.
    """
    _track("concierge_chats")
    key = make_key(body.message, surface=CLAWPUMP_NAMESPACE, brief=body.brief) \
        if _cacheable(body) else None
    if key:
        cached = answers.get(key)
        if cached is not None:
            usage.record("clawpump-support", cached.model, None, cached=True)
            _refund_budgets(request)
            return cached
    chunks = await retriever.search(body.message, namespace=CLAWPUMP_NAMESPACE)
    try:
        response = await agent.answer(
            body.message, body.history, chunks, brief=body.brief
        )
        _classify_outcome(body.message, chunks, response.answer, response.refused)
        if key:
            answers.put(key, response)
        return response
    except anthropic.RateLimitError as exc:
        raise HTTPException(
            status_code=429, detail="Upstream rate limit; retry shortly."
        ) from exc
    except anthropic.APIStatusError as exc:
        logger.error("Anthropic API error %s: %s", exc.status_code, exc.message)
        raise HTTPException(status_code=502, detail="Model provider error.") from exc
    except anthropic.APIConnectionError as exc:
        raise HTTPException(
            status_code=503, detail="Model provider unreachable."
        ) from exc


@app.post("/v1/chat/stream", dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def chat_stream(
    body: ChatRequest,
    retriever: Retriever = Depends(get_retriever),
    agent: ConciergeAgent = Depends(get_agent),
) -> StreamingResponse:
    _track("concierge_chats", stream=True)
    chunks = await retriever.search(body.message, filters=body.filters)
    return _sse(_chat_event_source(agent, body, chunks))


def _cacheable(body: ChatRequest) -> bool:
    """Only single-turn questions are cacheable.

    A follow-up ("what about for perps?") means nothing without the turns
    before it, so its text is not an identity. Keying those would serve one
    conversation's answer into another's.
    """
    return not body.history


def _sse(source) -> StreamingResponse:
    return StreamingResponse(
        source,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _chat_event_source(agent: ConciergeAgent, body: ChatRequest,
                       chunks: list[RetrievedChunk]):
    """The SSE body for a chat answer, shared by every support surface.

    Extracted rather than copied: the refusal handling, the disconnect case
    and the guarantee that a terminal event is always emitted are the parts
    that took the longest to get right here, and a second surface with its
    own near-copy is where they quietly drift apart.
    """

    async def event_source():
        # Sources first so the UI can render citations immediately.
        sources = [
            {"id": c.id, "source_type": c.source_type.value, "score": c.score,
             "metadata": c.metadata}
            for c in chunks
        ]
        yield f"event: sources\ndata: {json.dumps(sources)}\n\n"
        parts: list[str] = []
        try:
            async for delta in agent.stream(body.message, body.history, chunks):
                if delta == "\x00REFUSAL\x00":
                    # Whole fallback chain refused mid-stream: the partial
                    # text is invalid — tell the client to replace it.
                    _classify_outcome(body.message, chunks, "", refused=True)
                    payload = json.dumps({"text": REFUSAL_MESSAGE})
                    yield f"event: refusal\ndata: {payload}\n\n"
                    return
                parts.append(delta)
                yield f"data: {json.dumps({'text': delta})}\n\n"
            # Same feedback loop as /v1/chat, on the fully-streamed answer.
            _classify_outcome(body.message, chunks, "".join(parts), refused=False)
            yield "event: done\ndata: {}\n\n"
        except asyncio.CancelledError:
            raise  # client disconnected — let it propagate, don't swallow
        except Exception as exc:  # noqa: BLE001
            # Headers + earlier events are already flushed, so an uncaught
            # error here would leave the client hanging with no terminal
            # event. Always emit event:error so the UI can recover.
            logger.exception("Chat stream failure: %s", exc)
            yield f"event: error\ndata: {json.dumps({'detail': 'stream failed'})}\n\n"

    return event_source()


@app.post("/v1/clawpump/chat/stream",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def clawpump_chat_stream(
    body: ChatRequest,
    retriever: Retriever = Depends(get_retriever),
    agent: ClawPumpAgent = Depends(get_clawpump_agent),
) -> StreamingResponse:
    _track("concierge_chats", stream=True)
    chunks = await retriever.search(body.message, namespace=CLAWPUMP_NAMESPACE)
    return _sse(_chat_event_source(agent, body, chunks))


@app.post("/v1/ingest", dependencies=[Depends(require_admin)])
async def ingest(
    docs: list[IngestDocument],
    pipeline: IngestionPipeline = Depends(get_pipeline),
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Admin endpoint — requires X-Admin-Token when ADMIN_TOKEN is set."""
    count = await pipeline.ingest(docs)
    # New documentation makes every cached answer potentially wrong, and the
    # whole reason to fix a doc is that something was wrong. Waiting out a
    # 24h TTL would mean the correction is invisible for a day to exactly
    # the popular questions the cache holds.
    dropped = answers.clear()
    return {"chunks_upserted": count, "cached_answers_dropped": dropped}


@app.post("/v1/podcast/search", response_model=PodcastSearchResponse,
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def podcast_search(
    body: PodcastSearchRequest,
    request: Request,
    podcast: PodcastIndex = Depends(get_podcast),
    answers: AnswerCache = Depends(get_answers),
    usage: UsageLedger = Depends(get_usage),
) -> PodcastSearchResponse:
    _track("podcast_searches", q=body.query[:120])
    # The highest-traffic surface, and the most repetitive: the page ships
    # example chips, and a link that gets shared sends everyone who clicks
    # it to the same query.
    key = make_key(_timed(body.query), surface="podcast", top_k=body.top_k)
    cached = answers.get(key)
    if cached is not None:
        usage.record("market-bubble-search", cached.model, None, cached=True)
        # A cache hit costs nothing, so it must not spend the caller's
        # daily allowance. See RateLimiter.refund.
        _refund_budgets(request)
        return cached
    try:
        result = await podcast.search(body.query, top_k=body.top_k)
        # The same guard the X bot has had since before this endpoint did.
        # attribution.correct demotes a named host to "one of the hosts"
        # when the transcript labels the quoted line as the other one --
        # the failure rule 5b describes and seven prompt rules did not
        # close. The bot was protected and the website was not, so the
        # page could serve a misattribution the bot would have caught.
        #
        # Before answers.put, not after: a cache hit returns early above,
        # so correcting afterwards would store the uncorrected answer and
        # re-serve it to everyone who follows a shared link.
        #
        # Only this endpoint. The Elon and MCG surfaces have their own
        # indexes and their own speakers, and this check knows about two
        # Market Bubble hosts -- on a Musk answer it would strip "Elon
        # said" off a line Elon really said.
        fixed, demoted = attribution.correct(result.answer, result.hits)
        if demoted:
            logger.warning("attribution corrected on the page — %s",
                           "; ".join(demoted))
            result = result.model_copy(update={"answer": fixed})
        answers.put(key, result)
        return result
    except anthropic.RateLimitError as exc:
        raise HTTPException(
            status_code=429, detail="Rate limited; retry shortly."
        ) from exc
    except anthropic.APIError as exc:
        status = getattr(exc, "status_code", None)
        logger.error("Anthropic error on search: %s (%s)", type(exc).__name__, status)
        raise HTTPException(status_code=502, detail="Model provider error.") from exc


@app.post("/v1/podcast/search/stream",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def podcast_search_stream(
    body: PodcastSearchRequest,
    podcast: PodcastIndex = Depends(get_podcast),
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    """SSE variant: hits render immediately, the answer streams in.

    Cached, which the non-streaming endpoint has always been and this
    never was — so the surface people are actually sent to paid full
    price and full latency for every repeat, including the example chips
    on the page and any link someone shares.

    A hit replays the stored answer as one frame instead of many. That is
    deliberate: the typing effect is a side effect of generation, not the
    point, and an answer that arrives instantly is better than one that
    pretends to be thinking.
    """
    _track("podcast_searches", q=body.query[:120], stream=True)
    key = make_key(_timed(body.query), surface="podcast-stream", top_k=body.top_k)
    cached = answers.get(key) if answers.enabled else None
    hits = ([PodcastHit(**h) for h in cached["hits"]] if cached
            else await podcast.retrieve(body.query, body.top_k))

    async def event_source():
        # A moment that is in the YouTube cut plays there, inside the
        # page, instead of sending the reader to X. Only here, for the
        # page: the bot relinks to the answer's broadcast-clock second, so
        # it keeps the X link, which is correct for that clock.
        payload = json.dumps([x_videos.attach(youtube_first(h.model_dump()))
                              for h in hits])
        yield f"event: hits\ndata: {payload}\n\n"
        if cached:
            yield f"data: {json.dumps({'text': cached['answer']})}\n\n"
            yield "event: done\ndata: {}\n\n"
            return
        whole = []
        try:
            async for delta in podcast.answer_stream(body.query, hits):
                if delta == "\x00REFUSAL\x00":
                    refusal = json.dumps({"text": PODCAST_REFUSAL})
                    yield f"event: refusal\ndata: {refusal}\n\n"
                    return
                whole.append(delta)
                yield f"data: {json.dumps({'text': delta})}\n\n"
            # Only a complete answer is stored. A stream that died halfway
            # would otherwise be served instantly, forever, to everyone.
            if whole and answers.enabled:
                # The text has already gone to this viewer -- a stream
                # cannot be recalled, and holding every sentence back to
                # check it would cost the streaming this endpoint exists
                # for. What CAN be stopped is the replay: a cache hit
                # above serves the stored answer as one frame, so an
                # uncorrected misattribution would be handed to everyone
                # who follows a shared link, forever. Correct it on the
                # way into the cache.
                #
                # The live stream therefore remains the one podcast
                # surface where a misattribution can reach a reader once.
                # Closing that needs sentence-level buffering in
                # answer_stream, which is a separate change.
                answer = "".join(whole)
                fixed, demoted = attribution.correct(answer, hits)
                if demoted:
                    logger.warning("attribution corrected before caching "
                                   "a streamed answer — %s",
                                   "; ".join(demoted))
                    answer = fixed
                answers.put(key, {"answer": answer,
                                  "hits": [h.model_dump() for h in hits]})
            yield "event: done\ndata: {}\n\n"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Podcast stream failure: %s", exc)
            yield f"event: error\ndata: {json.dumps({'detail': 'stream failed'})}\n\n"

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/v1/whoami", dependencies=[Depends(require_admin)])
async def whoami(request: Request) -> dict:
    """What this app believes about who is calling. Admin-only.

    Exists because rate limiting behind a proxy cannot be reasoned about from
    documentation — it has to be measured. Which X-Forwarded-For entry is
    trustworthy depends on how many proxies the host actually runs and what
    each one writes, and getting it wrong fails in both directions: read too
    far left and callers pick their own bucket, too far right and everyone
    lands in a bucket keyed on a value that rotates, which quietly switches
    per-IP limiting off entirely.

    Returns the raw header, the resolved key, and the peer address, so the
    chain can be read off a single request instead of inferred.

    Re-gated behind the admin token now that the chain has been read. It is
    caller-scoped so it was never a data leak, but the proxy layout is
    operational detail with no reason to be public.

    The reading it produced, for the record:
        49.36.72.251, 172.69.179.154, 10.192.63.131
        client         Cloudflare       Render
    """
    xff = request.headers.get("x-forwarded-for", "")
    return {
        "x_forwarded_for_raw": xff,
        "hops": [h.strip() for h in xff.split(",") if h.strip()],
        "peer": request.client.host if request.client else None,
        "resolved_rate_limit_key": RateLimiter._client_ip(request),
        "trusted_proxy_hops": get_settings().trusted_proxy_hops,
        "other_ip_headers": {
            k: v for k, v in request.headers.items()
            if k.lower() in ("x-real-ip", "cf-connecting-ip", "true-client-ip",
                             "render-proxy-ip", "fly-client-ip", "forwarded")
        },
    }


@app.get("/v1/stats")
async def stats() -> dict:
    """Usage counters since last restart (durable record: ANALYTICS log lines).

    Includes the daily budget so how close the service is to its ceiling is
    visible without reading logs — a cap you can't see is one you only find
    out about when it starts refusing people.
    """
    return {**STATS,
            # Per day, kept across deploys. STATS above restarts at zero on
            # every push; these do not.
            "totals": TRAFFIC.totals(),
            "history": TRAFFIC.history(days=14),
            "daily_budget": daily_budget.state(),
            "per_client": per_client_daily.state(),
            "answer_cache": app.state.answers.state(),
            # Which endpoint served the answers, so "this runs on usepod"
            # is checkable rather than asserted.
            "inference": inference_routes(),
            # What this process has read out of Pinecone. The project's
            # monthly cap is the sum of this and the laptop's morning job.
            "pinecone_reads": egress.snapshot()}


@app.get("/v1/metrics", dependencies=[Depends(public_rate_limit)])
async def metrics(request: Request) -> dict:
    """What the metrics page draws: traffic for each of the last 30 days,
    the totals over them, and the size of every archive.

    From memory and the shipped shelves only. The daily records are read
    from Pinecone once at boot (app/traffic.py), so loading this page costs
    no index reads however often it is opened.
    """
    keep = ("day", "visitors", "page_views", "searches", "from_x")
    days = [{k: r[k] for k in keep} for r in TRAFFIC.history(days=30)]
    days.sort(key=lambda r: r["day"])
    return {"days": days, "totals": TRAFFIC.totals(),
            "archives": await _archive_sizes(request)}


@app.get("/v1/gaps", dependencies=[Depends(require_admin)])
async def gaps() -> dict:
    """Admin-only feedback loop: the questions the concierge couldn't answer,
    so you know which knowledge-base docs to write next. Requires
    X-Admin-Token when ADMIN_TOKEN is set."""
    top = Counter(g["query"].strip().lower() for g in GAPS).most_common(25)
    return {
        "total_unanswered": STATS["unanswered_chats"],
        "refusals": STATS["refusals"],
        "top_unanswered": [{"query": q, "count": n} for q, n in top],
        "recent": list(GAPS)[-50:],
    }


@app.post("/v1/podcast/ingest", dependencies=[Depends(require_admin)])
async def podcast_ingest(
    episodes: list[Episode],
    podcast: PodcastIndex = Depends(get_podcast),
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Admin endpoint — requires X-Admin-Token when ADMIN_TOKEN is set."""
    count = await podcast.ingest(episodes)
    # A new episode changes what the right answer is — most obviously for
    # "what did they say most recently about X".
    dropped = answers.clear()
    return {"windows_indexed": count, "cached_answers_dropped": dropped}


_SHOW_OF: dict[str, str] | None = None


def _show_of() -> dict[str, str]:
    """episode file id -> the show it belongs to.

    The index holds a file per upload and one evening reaches it up to four
    times: the X broadcast, the YouTube cut, and clips of both. Counting
    ids therefore counts uploads, which is how the asset dashboard came to
    claim "49 episodes covered" for an archive of twenty shows, with rows
    like "Mizkif gave his chat $400,000 to trade" padding the total.

    MCG ids are absent from this map and fall through to themselves, which
    is correct: that archive really is one file per episode.
    """
    global _SHOW_OF
    if _SHOW_OF is not None:
        return _SHOW_OF
    try:
        episodes = list(_episodes_by_id().values())
        mapped: dict[str, str] = {}
        for group in group_by_show(episodes):
            show = min(e["episode_id"] for e in group)
            for episode in group:
                mapped[episode["episode_id"]] = show
        _SHOW_OF = mapped
    except Exception as exc:  # noqa: BLE001 — a count must not take the page
        logger.warning("could not group files into shows (%s); counting "
                       "files", exc)
        _SHOW_OF = {}
    return _SHOW_OF


# How long a built report is considered current. Thirty minutes rather
# than five, because these only change when an extraction runs -- which is
# a deliberate, occasional job, not something traffic causes. A short TTL
# on near-static data buys nothing and costs a visitor the rebuild.
_REPORT_TTL = 1800

# Slots with a refresh already in flight, so a burst of traffic against a
# stale cache starts one rebuild rather than one per request.
_refreshing: set[str] = set()


def _committed_report(fallback: Path) -> dict | None:
    """The report file the morning job committed, or None."""
    try:
        return json.loads(fallback.read_text()) if fallback.exists() else None
    except (OSError, ValueError) as exc:
        logger.warning("could not read %s: %s", fallback.name, exc)
        return None


async def _build_report(store, fallback: Path, slot: str,
                        archive: str | None = None) -> dict:
    """Fetch, aggregate and cache one archive's report. Slow by nature.

    The archive name matters: it is what applies that archive's own alias
    fixes. Without it the live MCG dashboard listed GTO beside JTVO, CLUTE
    beside CLUDE and DRIVE beside DERIVE, one project split in two, because
    only the committed fallback file had ever been aggregated with them.
    """
    # The committed report first, when it covers every episode the store
    # holds. Reading the store is 15 to 30 MB a time (every hit of every
    # episode, with a vector apiece), and it ran at every boot and every
    # half hour: most of a month's Pinecone read cap, gone in nineteen
    # days, for dashboards that change once a morning. The morning job
    # aggregates the same hits on the laptop and commits the file; asking
    # the store which episodes it has is a list of ids, a few KB.
    report = _committed_report(fallback)
    if report and store is not None and hasattr(store, "episode_ids"):
        try:
            stored = await store.episode_ids()
        except Exception as exc:  # noqa: BLE001
            logger.warning("asset store unavailable (%s); serving the file", exc)
            stored = set()
        missing = stored - set(report.get("episode_ids") or ())
        if not missing:
            setattr(app.state, slot, (asyncio.get_event_loop().time(), report))
            return report
        logger.info("%s: the store holds %d episodes the committed report "
                    "lacks; reading it", slot, len(missing))
    hits = []
    if store is not None:
        try:
            hits = await store.all_hits()
        except Exception as exc:  # noqa: BLE001 — dashboard must not 500
            logger.warning("asset store unavailable (%s); using local file", exc)
            hits = []

    if hits:
        report = aggregate_assets(hits, archive=archive)
        shows = _show_of()
        report["episodes_processed"] = len(
            {shows.get(h.get("episode_id"), h.get("episode_id")) for h in hits})
    elif not report:
        return {"assets": [], "total_hits": 0, "episodes_processed": 0}

    setattr(app.state, slot, (asyncio.get_event_loop().time(), report))
    return report


async def _refresh_report(store, fallback: Path, slot: str,
                          archive: str | None = None) -> None:
    """Rebuild behind a served response. Never raises into a request."""
    try:
        await _build_report(store, fallback, slot, archive)
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not refresh %s (%s); keeping the old one",
                       slot, exc)
    finally:
        _refreshing.discard(slot)


async def _report_for(store, fallback: Path, slot: str,
                      archive: str | None = None) -> dict:
    """One archive's aggregated asset report, served from cache.

    Takes the store and its committed fallback rather than reading either
    from app.state, because there are two archives now and they must not
    share a cache slot: one report served under the other's name would put
    Market Bubble timestamps on an MCG row, and every link would land in
    the wrong video.

    Nobody waits on a rebuild. A warm cache answers immediately even when
    it is stale, and the refresh happens behind the response -- measured on
    the finished MCG archive, building one takes eight seconds, of which
    0.05 is the actual aggregation and the rest is Pinecone round trips.
    Twelve seconds of "Loading..." was what a visitor saw before this, and
    the page is the pitch.

    The only caller that can still wait is the first one after a cold
    start, and the lifespan warms both archives so that caller is usually
    the server itself.
    """
    cached = getattr(app.state, slot, None)
    if cached:
        age = asyncio.get_event_loop().time() - cached[0]
        if age >= _REPORT_TTL and slot not in _refreshing:
            _refreshing.add(slot)
            asyncio.create_task(_refresh_report(store, fallback, slot, archive))
        return cached[1]
    return await _build_report(store, fallback, slot, archive)


async def _assets_report(request: Request) -> dict:
    """The Market Bubble asset report. Shared by the list and detail views."""
    return await _report_for(request.app.state.assets,
                             _ROOT / "data" / "assets.json", "_assets_cache",
                             "podcast")


async def _mcg_assets_report(request: Request) -> dict:
    """The same, for the MCG archive."""
    return await _report_for(getattr(request.app.state, "mcg_assets", None),
                             _ROOT / "data" / "mcg_assets.json",
                             "_mcg_assets_cache", "mcg")


async def _threadguy_assets_report(request: Request) -> dict:
    """And for ThreadGuy, whose assets sit beside its passages in the
    default index, under a namespace of their own."""
    return await _report_for(
        getattr(request.app.state, "threadguy_assets", None),
        _ROOT / "data" / "threadguy_assets.json",
        "_threadguy_assets_cache", "threadguy")


@app.get("/v1/assets", dependencies=[Depends(public_rate_limit)])
async def assets(request: Request) -> dict:
    """Assets discussed across the episodes.

    Reads the per-episode hits stored in Pinecone by the weekly sync and
    aggregates them here, so a new episode shows up without a redeploy.
    Falls back to the committed data/assets.json when nothing is stored yet
    (fresh install, or the store hasn't been populated).
    """
    _track("asset_dashboard_views")
    return await _assets_report(request)


@app.get("/v1/assets/{symbol}", dependencies=[Depends(public_rate_limit)])
async def asset_detail(symbol: str, request: Request) -> dict:
    """One asset: what the hosts said about it, plus live Solana market data.

    This is the surface an agent calls to answer "what has Market Bubble said
    about $X?". It reports and cites; it never advises, and the market block
    is present only when the ticker resolves to a Jupiter-verified mint with
    real liquidity. An unresolved ticker yields `market: null`, never a guess.
    """
    ticker = market.clean_symbol(symbol)
    if ticker is None:
        raise HTTPException(status_code=404, detail="Unknown asset.")

    report = await _assets_report(request)
    row = next((a for a in report.get("assets", [])
                if str(a.get("symbol", "")).upper() == ticker), None)
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown asset.")

    _track("asset_detail_views")
    return {
        "symbol": row.get("symbol"),
        "name": row.get("name"),
        "asset_class": row.get("asset_class"),
        "mentions": row.get("mentions"),
        "analysis": row.get("analysis"),
        "moments": row.get("moments", []),
        "market": await _market_for(ticker, row.get("asset_class")),
        "disclaimer": "What was said on the podcast, with timestamps. "
                      "Not advice, not a recommendation, not a price forecast.",
    }


@app.get("/v1/mcg/assets", dependencies=[Depends(public_rate_limit)])
async def mcg_assets(request: Request) -> dict:
    """Assets discussed across the MCG Live archive.

    A separate report from /v1/assets rather than a filter over it. MCG runs
    one project per episode across 645 shows; merging the two would double
    the rows under a page named after one of them, and a row's moments would
    link into whichever archive happened to mention the ticker.
    """
    _track("mcg_asset_dashboard_views")
    return await _mcg_assets_report(request)


@app.get("/v1/mcg/assets/{symbol}", dependencies=[Depends(public_rate_limit)])
async def mcg_asset_detail(symbol: str, request: Request) -> dict:
    """One asset, as MCG discussed it, with the same market block."""
    ticker = market.clean_symbol(symbol)
    if ticker is None:
        raise HTTPException(status_code=404, detail="Unknown asset.")

    report = await _mcg_assets_report(request)
    row = next((a for a in report.get("assets", [])
                if str(a.get("symbol", "")).upper() == ticker), None)
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown asset.")

    _track("mcg_asset_detail_views")
    return {
        "symbol": row.get("symbol"),
        "name": row.get("name"),
        "asset_class": row.get("asset_class"),
        "mentions": row.get("mentions"),
        "analysis": row.get("analysis"),
        "moments": row.get("moments", []),
        "market": await _market_for(ticker, row.get("asset_class")),
        "disclaimer": "What was said on MCG Live, with timestamps. "
                      "Not advice, not a recommendation, not a price forecast.",
    }


@app.get("/v1/threadguy/assets", dependencies=[Depends(public_rate_limit)])
async def threadguy_assets(request: Request) -> dict:
    """Assets discussed across the ThreadGuy archive, its own report for
    the same reason MCG has one: a row's moments link into one show."""
    _track("threadguy_asset_dashboard_views")
    return await _threadguy_assets_report(request)


@app.get("/v1/threadguy/assets/{symbol}",
         dependencies=[Depends(public_rate_limit)])
async def threadguy_asset_detail(symbol: str, request: Request) -> dict:
    """One asset, as ThreadGuy's streams discussed it."""
    ticker = market.clean_symbol(symbol)
    if ticker is None:
        raise HTTPException(status_code=404, detail="Unknown asset.")

    report = await _threadguy_assets_report(request)
    row = next((a for a in report.get("assets", [])
                if str(a.get("symbol", "")).upper() == ticker), None)
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown asset.")

    _track("threadguy_asset_detail_views")
    return {
        "symbol": row.get("symbol"),
        "name": row.get("name"),
        "asset_class": row.get("asset_class"),
        "mentions": row.get("mentions"),
        "analysis": row.get("analysis"),
        "moments": row.get("moments", []),
        "market": await _market_for(ticker, row.get("asset_class")),
        "disclaimer": "What was said on ThreadGuy's streams, with timestamps. "
                      "Not advice, not a recommendation, not a price forecast.",
    }


# Symbols CoinGecko cannot price and Jupiter will never list. Skipping them
# saves two upstream round trips per row that can only ever return nothing.
#
# Stocks and indices used to sit here too, and for a year that was right:
# AAPL is not a Solana mint, so the only lookup available would have been
# CoinGecko, where "AAPL" is whichever memecoin claimed the ticker. They
# come out now because market.lookup_stock resolves them through the
# tokenized share instead -- AAPL to AAPLx -- which is a real identity with
# a real liquidity check behind it. A stock that has no verified share still
# returns None; it just returns None for a better reason.
_UNPRICEABLE_CLASSES = {"commodity", "other"}

_CG_TTL_SECONDS = 600
_MARKET_TTL_SECONDS = 60


async def _coingecko_table() -> dict:
    """The symbol table, refreshed on a TTL. Stale beats empty; never raises."""
    now = asyncio.get_event_loop().time()
    cached = getattr(app.state, "_cg_table", None)
    if cached and now - cached[0] < _CG_TTL_SECONDS:
        return cached[1]
    try:
        table = await market.fetch_coingecko_table()
    except Exception as exc:  # noqa: BLE001
        logger.warning("coingecko table refresh failed: %s", exc)
        return cached[1] if cached else {}
    if not table and cached:
        return cached[1]                 # a failed refresh must not erase data
    app.state._cg_table = (now, table)
    return table


async def _market_for(ticker: str, asset_class: str | None) -> dict | None:
    """Price, and a trade route only where one is earned. Never raises.

    Market data is decoration; the citations are the product. A third party
    being down, slow or wrong must never take out the page that quotes the
    podcast, so every failure path here resolves to None.
    """
    if asset_class in _UNPRICEABLE_CLASSES:
        return None
    cache: dict = app.state._market_cache
    now = asyncio.get_event_loop().time()
    # Keyed on the class as well as the ticker. The two roads answer
    # differently for the same string -- COIN is a stock here and a memecoin
    # on CoinGecko -- so a cache keyed on the ticker alone would serve one
    # row's answer to the other.
    key = (ticker, asset_class)
    hit = cache.get(key)
    if hit and now - hit[0] < _MARKET_TTL_SECONDS:
        return hit[1]
    try:
        if asset_class in market.TOKENIZED_CLASSES:
            # No CoinGecko table on this path, and not as an optimisation:
            # reaching it at all is the bug it is there to prevent.
            data = await market.quote(ticker, asset_class=asset_class)
        else:
            table = await _coingecko_table()
            data = await market.quote(ticker, coingecko_table=table)
    except Exception as exc:  # noqa: BLE001
        logger.warning("market lookup failed for %s: %s", ticker, exc)
        data = None
    if len(cache) >= 256:                # bounded: the ticker space is not
        cache.clear()
    cache[key] = (now, data)
    return data


_CANONICAL_CACHE: set[str] | None = None


def _canonical_ids() -> set[str]:
    """One episode id per show, computed once.

    The index holds a file per upload, and one broadcast reaches it up to
    four times: the live X post, the YouTube cut, and shorter clips of
    both. Retrieval wants all of them -- the cut drops guest interviews
    and some segments only aired live -- but a list of episodes wants one
    row per evening. The page was rendering 38 cards under a header that
    said 18, with 20 August appearing three times.

    Empty on any failure, which the caller reads as "list everything".
    Showing a duplicate row is a blemish; hiding real episodes because a
    file would not parse is a broken page.
    """
    global _CANONICAL_CACHE
    if _CANONICAL_CACHE is not None:
        return _CANONICAL_CACHE
    try:
        episodes = list(_episodes_by_id().values())
        _CANONICAL_CACHE = canonical_episode_ids(episodes) if episodes else set()
        if _CANONICAL_CACHE:
            logger.info("%d files group into %d shows for the episode list",
                        len(episodes), len(_CANONICAL_CACHE))
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not group episodes into shows (%s) — listing "
                       "every file", exc)
        _CANONICAL_CACHE = set()
    return _CANONICAL_CACHE


def _listed(rows: list[dict]) -> list[dict]:
    """The rows the episode list shows: one per broadcast.

    Only a KNOWN duplicate is hidden. An episode that episodes.json has
    never heard of cannot be judged a duplicate of anything, so it shows.

    That distinction is the whole guard. Filtering to `canonical` alone
    hid the newest episode the moment one was ingested: summaries live in
    Pinecone and are written by the ingest, episodes.json ships with the
    image, so between an ingest and the next deploy the newest show is in
    the index, searchable and answering questions, and absent from the
    list of episodes. It happened within hours of that filter shipping.
    """
    canonical = _canonical_ids()
    if not canonical:
        return rows
    known = set(_episodes_by_id())
    shown = [r for r in rows
             if r.get("episode_id") not in known
             or r.get("episode_id") in canonical]

    # The transcript matcher cannot see an episode that is not in
    # episodes.json, and a show ingested since the last deploy is exactly
    # that: its summary is written to Pinecone by the ingest, the data file
    # ships with the image, and until they meet the newest show is listed
    # twice. Ep 18 did that on the night it aired -- the X broadcast and
    # the next day's YouTube cut, one above the other.
    #
    # The show numbers its own episodes and both copies carry the number,
    # so where two rows claim the same one, the copy whose transcript we
    # actually hold wins. That is the full broadcast; the other is a cut of
    # it that the matcher would have collapsed if it could see it.
    deduped: list[dict] = []
    seen_numbers: dict[int, int] = {}
    for row in shown:
        number = episode_number(row.get("title") or "")
        if number is None:
            deduped.append(row)
            continue
        at = seen_numbers.get(number)
        if at is None:
            seen_numbers[number] = len(deduped)
            deduped.append(row)
        elif (row.get("episode_id") in known
              and deduped[at].get("episode_id") not in known):
            deduped[at] = row              # prefer the one we can quote
    return deduped or rows


@app.get("/v1/podcast/archive", dependencies=[Depends(public_rate_limit)])
async def podcast_archive(
    summaries: SummaryStore = Depends(get_summaries),
) -> dict:
    """How big the archive is, for the line the page opens with.

    Derived from the same rows the episode list renders, so the headline
    figure and the list below it cannot disagree. They did: the header
    said 18 while the list showed 38, because one was counting shows and
    the other was counting files.

    Hours come from episodes.json, which ships with the image, so a show
    ingested since the last deploy is counted in `shows` and contributes
    nothing to `hours` until it redeploys. Undercounting the hours for a
    few hours is the right way round -- the alternative is a figure that
    claims audio the answer engine cannot quote.
    """
    try:
        rows = _listed(await summaries.list_all())
        episodes = _episodes_by_id()
        seconds = 0.0
        for row in rows:
            episode = episodes.get(row.get("episode_id"))
            if episode:
                seconds += max((s.get("t", 0)
                                for s in episode.get("segments") or []),
                               default=0)
        # Ansem's appearances on other shows are in this archive but are
        # not Market Bubble episodes, so they are counted on their own.
        # The hours are everything the answers can quote.
        guest = sum(1 for r in rows if r.get("show"))
        return {"shows": len(rows) - guest, "appearances": guest,
                "hours": round(seconds / 3600)}
    except Exception as exc:                                    # noqa: BLE001
        # The page keeps the figures already written into the markup.
        logger.warning("could not size the archive: %s", exc)
        raise HTTPException(status_code=503, detail="unavailable") from exc


@app.get("/v1/podcast/episodes", dependencies=[Depends(public_rate_limit)])
async def podcast_episodes(
    summaries: SummaryStore = Depends(get_summaries),
) -> list[dict]:
    """Pre-computed episode summaries — a Pinecone fetch, no model call.

    One row per show. The duplicates stay in the index and stay
    searchable; they simply do not each get a card.
    """
    _track("episode_summary_views")
    rows = _listed(await summaries.list_all())
    players = _json_object(x_posts.BROADCAST_LINKS)
    lengths = _episodes_by_id()
    out = []
    for row in rows:
        try:
            out.append(_episode_row(row, players, lengths))
        except Exception as exc:                                # noqa: BLE001
            # One row that cannot be read is one episode missing from the
            # list, not an empty list.
            logger.warning("could not list %s: %s", row.get("episode_id"), exc)
    return out


def _episode_row(row: dict, players: dict, lengths: dict) -> dict:
    """One episode as the page draws it: what it is, how long it runs,
    what plays in the page, and its summary already read.

    The summary was written from the live broadcast, so its times are
    the broadcast's. Each one carries the second it plays at on YouTube
    where the upload kept that moment (`yt`), and the link that opens the
    broadcast on X at that second (`link`). The page plays the first and
    falls back to the second; a time with neither is printed as text.
    """
    ident = str(row.get("episode_id") or "")
    player = players.get(ident)
    made = episode_pages.from_summary(
        row, player=player if isinstance(player, str) else "",
        youtube=youtube_moment) or {}
    own = his_own(row.get("show"))
    if own:
        video = ""                          # a post on X, never uploaded
    elif ident.startswith("x-"):
        video = upload_of(ident)
    else:
        video = ident if episode_pages.is_youtube(ident) else ""
    segments = (lengths.get(ident) or {}).get("segments") or []
    # A video he posted has no link that opens at a second, so the page
    # plays its file (app/x_videos.py). Only his own: a broadcast has a
    # player on X that does open at one.
    file = x_videos.for_episode(ident) if own else None
    return {**({"file": file} if file else {}),
            "episode_id": ident, "title": row.get("title") or "",
            "url": episode_pages.recording(row.get("url")),
            "published_at": str(row.get("published_at") or "")[:10],
            "show": row.get("show") or "", "own": own,
            "seconds": int(max((float(s.get("t") or 0) for s in segments), default=0)),
            "youtube": video,
            "tldr": made.get("tldr") or "",
            "blocks": [_block(b) for b in made.get("blocks") or []]}


def _block(block: dict) -> dict:
    """A line of a summary, with only the keys it has: there are about
    900 of them in the list, and most have no time on YouTube or on X."""
    out = {"kind": block.get("kind"), "text": block.get("text") or ""}
    if block.get("t") is not None:
        out["t"] = block["t"]
    if block.get("link"):
        out["link"] = block["link"]
    if block.get("yt"):
        out["yt"] = list(block["yt"])
    return out



# ─── the Musk archive ─────────────────────────────────────────────────────
#
# A second corpus on the same engine, in its own Pinecone namespace and
# behind its own routes. Nothing is shared with the broadcast except the
# code: @mbubbleSearch answers from Market Bubble and only from Market
# Bubble, and one reply about that show sourced from a Tesla interview
# would prove it cannot tell them apart.
#
# Interviews only, and that is a finding rather than a preference. Voice
# attribution fails on the Tesla earnings calls -- 66% of a call collapsed
# into one cluster that would not split, and the transcript's own hand-offs
# disagreed with the clusters about who was speaking -- so a quarter's
# guidance from the CFO could be served as Elon's words. The same test on a
# two-person interview split 48/44 with the clusters matching by content.

ELON_NAMESPACE = "elon"
MCG_INDEX = _ROOT / "data" / "mcg_index.json"
THREADGUY_INDEX = _ROOT / "data" / "threadguy_index.json"
MCG_SUMMARIES = _ROOT / "data" / "mcg_summaries.json.gz"
_MCG_SUMMARIES_CACHE: dict | None = None


def _mcg_summaries() -> dict:
    """A TL;DR and a list of timestamped topics per episode.

    404 of them, written when the MCG archive was its own service and
    never surfaced here. Gzipped in the image: 873KB of JSON is 291KB
    compressed, and it is read once on first use rather than at boot,
    since a deploy that never serves the page should not pay for it.
    """
    global _MCG_SUMMARIES_CACHE
    if _MCG_SUMMARIES_CACHE is not None:
        return _MCG_SUMMARIES_CACHE
    try:
        with gzip.open(MCG_SUMMARIES, "rt", encoding="utf-8") as fh:
            _MCG_SUMMARIES_CACHE = json.load(fh)
        logger.info("loaded %d MCG summaries", len(_MCG_SUMMARIES_CACHE))
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not load the MCG summaries: %s", exc)
        _MCG_SUMMARIES_CACHE = {}
    return _MCG_SUMMARIES_CACHE
THREADGUY_SUMMARIES = _ROOT / "data" / "threadguy_summaries.json.gz"
_THREADGUY_SUMMARIES_CACHE: dict | None = None


def _threadguy_summaries() -> dict:
    """The same TL;DR and timed topics, for the newest ThreadGuy episodes.

    Written by scripts/summarize_threadguy.py and read once, like MCG's. A
    missing file is an empty shelf of notes, not a failed page: the
    episodes still play without them.
    """
    global _THREADGUY_SUMMARIES_CACHE
    if _THREADGUY_SUMMARIES_CACHE is not None:
        return _THREADGUY_SUMMARIES_CACHE
    try:
        with gzip.open(THREADGUY_SUMMARIES, "rt", encoding="utf-8") as fh:
            _THREADGUY_SUMMARIES_CACHE = json.load(fh)
    except FileNotFoundError:
        _THREADGUY_SUMMARIES_CACHE = {}
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not load the ThreadGuy summaries: %s", exc)
        _THREADGUY_SUMMARIES_CACHE = {}
    return _THREADGUY_SUMMARIES_CACHE


_MCG_CACHE: list[dict] | None = None


_THREADGUY_CACHE: list[dict] | None = None


def _threadguy_episodes() -> list[dict]:
    """The ThreadGuy episode list: titles, dates, runtimes, not transcripts.

    Same shape and same reasoning as the MCG listing above. The passages
    come back from Pinecone with their text attached, so the only thing
    read from disk is what the page lists.
    """
    global _THREADGUY_CACHE
    if _THREADGUY_CACHE is not None:
        return _THREADGUY_CACHE
    try:
        rows = json.loads(THREADGUY_INDEX.read_text())
        _THREADGUY_CACHE = rows if isinstance(rows, list) else list(rows.values())
        logger.info("loaded %d ThreadGuy episodes", len(_THREADGUY_CACHE))
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not load the ThreadGuy index: %s", exc)
        _THREADGUY_CACHE = []
    return _THREADGUY_CACHE


def _mcg_episodes() -> list[dict]:
    """The MCG episode list: titles, dates, runtimes. Not the transcripts.

    458 episodes of transcript is 31MB, and nothing here needs it — the
    passages come back from Pinecone with their text attached, and the
    only thing the API serves from disk is the listing. So the listing is
    what ships: 97KB rather than ten megabytes of gzip in the image.
    """
    global _MCG_CACHE
    if _MCG_CACHE is not None:
        return _MCG_CACHE
    try:
        rows = json.loads(MCG_INDEX.read_text())
        _MCG_CACHE = rows if isinstance(rows, list) else list(rows.values())
        logger.info("loaded %d MCG episodes", len(_MCG_CACHE))
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not load the MCG index: %s", exc)
        _MCG_CACHE = []
    return _MCG_CACHE
_ELON_FILE = _ROOT / "data" / "elon_episodes.json"
_ELON_CACHE: list[dict] | None = None


def _elon_episodes() -> list[dict]:
    """The Musk transcripts, parsed once, on first use.

    Lazily, like the clip cache and for the same reason: a deploy that
    never serves this page should never pay for it.
    """
    global _ELON_CACHE
    if _ELON_CACHE is not None:
        return _ELON_CACHE
    try:
        # The plain file locally, the gzipped one in the image, exactly as
        # episodes.json does it. .dockerignore excludes data/ and lets a
        # named few back in, so a transcript that is merely committed does
        # not reach the server: /v1/elon/episodes served [] from a build
        # that had every route and none of the words.
        packed = _ELON_FILE.with_suffix(".json.gz")
        if _ELON_FILE.exists():
            _ELON_CACHE = json.loads(_ELON_FILE.read_text())
        elif packed.exists():
            with gzip.open(packed, "rt", encoding="utf-8") as fh:
                _ELON_CACHE = json.load(fh)
        else:
            raise FileNotFoundError(f"neither {_ELON_FILE} nor {packed}")
        logger.info("loaded %d Musk recordings", len(_ELON_CACHE))
    except Exception as exc:                                    # noqa: BLE001
        # The page degrades to empty panels rather than a 500. Nothing else
        # in the service reads this file.
        logger.warning("could not load the Musk archive: %s", exc)
        _ELON_CACHE = []
    return _ELON_CACHE


_TRADFI_FILE = _ROOT / "data" / "tradfi_episodes.json"
_TRADFI_CACHE: list[dict] | None = None


def _tradfi_episodes() -> list[dict]:
    """The finance transcripts, parsed once, on first use.

    Same shape and same laziness as the Musk archive, including the
    gzipped fallback: .dockerignore excludes data/ and lets a named few
    back in, so a transcript that is merely committed does not reach the
    server.
    """
    global _TRADFI_CACHE
    if _TRADFI_CACHE is not None:
        return _TRADFI_CACHE
    try:
        packed = _TRADFI_FILE.with_suffix(".json.gz")
        if _TRADFI_FILE.exists():
            _TRADFI_CACHE = json.loads(_TRADFI_FILE.read_text())
        elif packed.exists():
            with gzip.open(packed, "rt", encoding="utf-8") as fh:
                _TRADFI_CACHE = json.load(fh)
        else:
            _TRADFI_CACHE = []
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not load the finance archive: %s", exc)
        _TRADFI_CACHE = []
    return _TRADFI_CACHE


def _runtime(episode: dict) -> float:
    return max((s.get("t", 0) for s in episode.get("segments") or []), default=0)


@app.get("/v1/elon/archive", dependencies=[Depends(public_rate_limit)])
async def elon_archive() -> dict:
    """What the archive holds, for the readout the page opens with."""
    episodes = _elon_episodes()
    if not episodes:
        raise HTTPException(status_code=503, detail="unavailable")
    dates = sorted(e.get("published_at", "") for e in episodes if e.get("published_at"))
    return {
        "episodes": len(episodes),
        "hours": round(sum(_runtime(e) for e in episodes) / 3600, 1),
        "lines": sum(len(e.get("segments") or []) for e in episodes),
        "first": dates[0] if dates else "",
        "last": dates[-1] if dates else "",
    }


@app.get("/v1/elon/episodes", dependencies=[Depends(public_rate_limit)])
async def elon_episodes() -> list[dict]:
    """What is in the archive, newest last, for the shelf."""
    return sorted(
        ({"episode_id": e["episode_id"], "title": e.get("title", ""),
          "url": e.get("url", ""), "channel": e.get("channel", ""),
          "published_at": e.get("published_at", ""),
          "seconds": int(_runtime(e))} for e in _elon_episodes()),
        key=lambda e: e["published_at"])


@app.post("/v1/elon/search",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def elon_search(
    body: PodcastSearchRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Ask the Musk archive. Same engine, different corpus."""
    _track("elon_searches", q=body.query[:120])
    index = getattr(request.app.state, "elon", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")

    # Keyed by surface as well as query, so the two archives cannot serve
    # each other's cached answers -- which would be the same failure as
    # sharing a namespace, arriving by a different road.
    # v2: lines now carry whose voice they are in, and the rules for
    # reading them changed with it. An answer written before that could
    # hold an interviewer's sentence under his name.
    key = make_key(_timed(body.query), surface="elon-v2", top_k=body.top_k)
    cached = answers.get(key)
    if cached is not None:
        _refund_budgets(request)
        return _elon_payload(body.query, cached)

    try:
        result = await index.search(body.query, top_k=body.top_k)
    except anthropic.RateLimitError as exc:
        raise HTTPException(status_code=429,
                            detail="Rate limited; retry shortly.") from exc
    except anthropic.APIError as exc:
        logger.error("Anthropic error on the Musk archive: %s",
                     type(exc).__name__)
        raise HTTPException(status_code=502,
                            detail="Model provider error.") from exc
    # The mirror of the attribution guard on the podcast endpoint, for
    # the archive that fails the other way round. This is the corpus the
    # model has heard before, so it names a plausible recording from
    # memory: shown only 2024 Lex Fridman #438, it cited "the 2021 Joe
    # Rogan episode". Corrected before caching, so a shared link cannot
    # serve the invented source to everyone who follows it.
    fixed, relabelled = sources.correct(result.answer, result.hits)
    if relabelled:
        logger.warning("source corrected on the Musk archive — %s",
                       "; ".join(relabelled))
        result = result.model_copy(update={"answer": fixed})
    answers.put(key, result)
    return _elon_payload(body.query, result)


def _elon_payload(question: str, result) -> dict:
    """The shape the page renders, including how far into each recording a
    moment sits -- a timestamp alone says nothing about a conversation that
    runs eight and a half hours."""
    lengths = {e["episode_id"]: int(_runtime(e)) for e in _elon_episodes()}
    hits = []
    # Every passage the answer was written from, not the first six. The
    # model reads all of them (retrieval adds exact-name matches on top
    # of the top six), so a trimmed list let an answer cite a moment the
    # page never showed: 12 of 37 MCG answers did. Market Bubble never
    # trimmed; these two now match it.
    for hit in (result.hits or []):
        data = hit.model_dump() if hasattr(hit, "model_dump") else dict(hit)
        data["episode_seconds"] = lengths.get(data.get("episode_id"), 0)
        hits.append(data)
    return {"question": question, "answer": result.answer, "hits": hits}


# --- his posts -----------------------------------------------------------------
#
# Search over what somebody wrote on X: Ansem, and Elon Musk. Each a source
# of its own with a page of its own. The front door does not ask them, and
# the bot only when it is asked what he posted, because "he said it on the
# show" and "he posted it" are different claims.

# Where each one's index sits on app.state.
_POSTS_STATE = {"ansem": "posts", "elon": "elon_posts"}


def _posts_index(request: Request, who: posts_page.Account):
    return getattr(request.app.state, _POSTS_STATE[who.slug], None)


def _posts_coverage(who: posts_page.Account) -> dict:
    found = posts_page.coverage(who)
    return {key: found.get(key) for key in
            ("author", "handle", "count", "first", "last", "kinds")}


def _posts_payload(who: posts_page.Account, question: str, result) -> dict:
    """What the page renders: the answer, and every post it was written
    from with its date, its kind and where it lives."""
    return {"question": question, "answer": result.answer,
            "posts": [posts_page.as_post(hit) for hit in (result.hits or [])],
            "coverage": _posts_coverage(who)}


def _starred(text: str) -> str:
    """A swear word as this account writes one, on a card or in a preview.
    The page itself shows his post as he wrote it."""
    from app.x_bot import soften
    return soften(text)


# Looser than a search's: no model runs, a post is read once and kept, and
# X's own crawler asks for the page and its picture from a few addresses
# for everybody. At a search's twelve a minute it would be turned away and
# the link would carry no picture.
_post_reads = RateLimiter(rpm=240, burst=80)

_POST_CARDS: dict[tuple[str, str], bytes] = {}


async def _one_post(request: Request, who: posts_page.Account, post_id: str):
    """One of his posts by its number, or None. A failed lookup is a 503:
    "not there" and "could not look" are different answers."""
    index = _posts_index(request, who)
    if index is None or not re.fullmatch(r"\d{5,25}", post_id):
        return None
    try:
        return await index.one(post_id)
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not read one post: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Try again in a minute.") from exc


def _posts_routes(who: posts_page.Account, api: str, picture: str) -> None:
    """The search, the page for one post and its card, for one person."""
    slug = "posts" if who is posts_page.ANSEM else f"{who.slug}-posts"

    @app.get(f"{api}/archive", dependencies=[Depends(public_rate_limit)],
             name=f"{slug}-archive")
    async def archive(request: Request) -> dict:
        """Whose posts are searchable, how many, and between which days."""
        found = _posts_coverage(who)
        if not found.get("count") or _posts_index(request, who) is None:
            raise HTTPException(status_code=503, detail="unavailable")
        return found

    @app.get(f"{api}/shown", dependencies=[Depends(_post_reads)], name=f"{slug}-shown")
    async def shown(request: Request) -> dict:
        """The few posts beside the question. No model, and read once."""
        index = _posts_index(request, who)
        if index is None:
            raise HTTPException(status_code=503, detail="unavailable")
        return {"posts": [posts_page.as_post(hit) for hit in await index.shown()]}

    @app.post(f"{api}/search", name=f"{slug}-search",
              dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                            Depends(per_client_daily), Depends(daily_budget)])
    async def search(
        body: PodcastSearchRequest,
        request: Request,
        answers: AnswerCache = Depends(get_answers),
    ) -> dict:
        """Ask what he wrote. Same engine as the archives, different rules."""
        _track(f"{slug.replace('-', '_')}_searches", q=body.query[:120])
        index = _posts_index(request, who)
        if index is None:
            raise HTTPException(status_code=503, detail="The posts are not loaded.")

        # Its own surface, so an answer about a post can never be served to
        # somebody who asked an archive the same words, or the other way round.
        key = make_key(_timed(body.query), surface=slug, top_k=body.top_k)
        cached = answers.get(key)
        if cached is not None:
            _refund_budgets(request)
            return _posts_payload(who, body.query, cached)

        try:
            result = await posts_page.for_the_page(index, body.query, body.top_k, _starred)
        except anthropic.RateLimitError as exc:
            raise HTTPException(status_code=429,
                                detail="Rate limited; retry shortly.") from exc
        except anthropic.APIError as exc:
            logger.error("Anthropic error on the posts index: %s",
                         type(exc).__name__)
            raise HTTPException(status_code=502,
                                detail="Model provider error.") from exc
        answers.put(key, result)
        return _posts_payload(who, body.query, result)

    @app.get(f"{api}/{{post_id}}", dependencies=[Depends(_post_reads)], name=f"{slug}-one")
    async def one_post(post_id: str, request: Request) -> dict:
        """One post, as the page shows it."""
        hit = await _one_post(request, who, post_id)
        if hit is None:
            raise HTTPException(status_code=404, detail="No post by that number here.")
        return posts_page.as_post(hit)

    @app.api_route(f"{who.path}/{{post_id}}", methods=["GET", "HEAD"], include_in_schema=False,
                   dependencies=[Depends(_post_reads)], name=f"{slug}-page")
    async def one_post_page(post_id: str, request: Request):
        """Where the bot sends somebody for a post it quoted: through here,
        for the preview, to the post itself on X."""
        hit = await _one_post(request, who, post_id)
        if hit is None:
            return RedirectResponse(url=who.path, status_code=302)
        template = (_ROOT / "demo" / who.page).read_text(encoding="utf-8")
        return HTMLResponse(posts_page.render_page(template, hit, seo.SITE, _starred, who),
                            headers={"Cache-Control": "no-cache"})

    @app.get(f"{picture}/{{post_id}}.png", include_in_schema=False,
             dependencies=[Depends(_post_reads)], name=f"{slug}-card")
    async def post_card(post_id: str, request: Request):
        """The picture a link to one post gets: his words and the day."""
        hit = await _one_post(request, who, post_id)
        if hit is None:
            return RedirectResponse(f"/demo/{who.card}", status_code=302)
        key = (who.slug, post_id)
        if key not in _POST_CARDS:
            try:
                png = await asyncio.to_thread(
                    og_card.render_post, *posts_page.card_words(hit, _starred, who),
                    by=who.base, accent=who.accent,
                    site=f"{seo.SITE.removeprefix('https://')}{who.path}")
            except Exception:                                   # noqa: BLE001
                logger.exception("post card render failed")
                return RedirectResponse(f"/demo/{who.card}", status_code=302)
            if len(_POST_CARDS) >= 100:
                _POST_CARDS.pop(next(iter(_POST_CARDS)))
            _POST_CARDS[key] = png
        return Response(_POST_CARDS[key], media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


_posts_routes(posts_page.ANSEM, "/v1/posts", "/og/post")
_posts_routes(posts_page.ELON, "/v1/elon/posts", "/og/post/elon")


@app.get("/v1/finance/archive", dependencies=[Depends(public_rate_limit)])
async def finance_archive() -> dict:
    """What the finance archive holds, including who is in it.

    `subjects` is the part the other archives have no equivalent of: this
    one is not a show, it is a set of people, and it grows by adding
    another rather than another episode of the same thing.
    """
    episodes = _tradfi_episodes()
    if not episodes:
        raise HTTPException(status_code=503, detail="unavailable")
    dates = sorted(e.get("published_at") or "" for e in episodes
                   if e.get("published_at"))
    subjects: dict[str, dict] = {}
    for episode in episodes:
        who = episode.get("subject") or "unknown"
        row = subjects.setdefault(who, {"subject": who, "recordings": 0,
                                        "seconds": 0})
        row["recordings"] += 1
        row["seconds"] += int(_runtime(episode))
    return {
        "recordings": len(episodes),
        "hours": round(sum(_runtime(e) for e in episodes) / 3600, 1),
        "lines": sum(len(e.get("segments") or []) for e in episodes),
        "first": dates[0] if dates else "",
        "last": dates[-1] if dates else "",
        "subjects": sorted(subjects.values(),
                           key=lambda s: -s["seconds"]),
    }


@app.get("/v1/finance/episodes", dependencies=[Depends(public_rate_limit)])
async def finance_episodes() -> list[dict]:
    """The shelf, oldest first, carrying the subject on every row."""
    return sorted(
        ({"episode_id": e["episode_id"], "title": e.get("title", ""),
          "url": e.get("url", ""), "subject": e.get("subject", "unknown"),
          "published_at": e.get("published_at") or "",
          "seconds": int(_runtime(e))} for e in _tradfi_episodes()),
        key=lambda e: e["published_at"])


@app.post("/v1/finance/search",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def finance_search(
    body: PodcastSearchRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Ask the finance archive. Same engine, fourth corpus."""
    _track("finance_searches", q=body.query[:120])
    index = getattr(request.app.state, "tradfi", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")

    # Surface-keyed like the others, so no two archives can serve each
    # other's cached answers.
    key = make_key(_timed(body.query), surface="finance", top_k=body.top_k)
    cached = answers.get(key)
    if cached is not None:
        _refund_budgets(request)
        return _finance_payload(body.query, cached)

    try:
        result = await index.search(body.query, top_k=body.top_k)
    except anthropic.RateLimitError as exc:
        raise HTTPException(status_code=429,
                            detail="Rate limited; retry shortly.") from exc
    except anthropic.APIError as exc:
        logger.error("Anthropic error on the finance archive: %s",
                     type(exc).__name__)
        raise HTTPException(status_code=502,
                            detail="Model provider error.") from exc
    # Same guard as the Musk archive, and for the same reason: these are
    # public figures the model has heard talk before, so it can name a
    # plausible interview it was never shown.
    fixed, relabelled = sources.correct(result.answer, result.hits)
    if relabelled:
        logger.warning("source corrected on the finance archive: %s",
                       "; ".join(relabelled))
        result = result.model_copy(update={"answer": fixed})
    answers.put(key, result)
    return _finance_payload(body.query, result)


def _finance_payload(question: str, result) -> dict:
    """The page's shape, with the subject on every hit.

    Without it a citation says "Legends Live @Citi" and the reader has to
    know that is a Fink conversation. The archive is organised by person,
    so the person travels with the passage.
    """
    shelf = {e["episode_id"]: e for e in _tradfi_episodes()}
    hits = []
    for hit in (result.hits or []):
        data = hit.model_dump() if hasattr(hit, "model_dump") else dict(hit)
        row = shelf.get(data.get("episode_id")) or {}
        data["episode_seconds"] = int(_runtime(row)) if row else 0
        data["subject"] = row.get("subject", "")
        # The recording's own URL. PodcastHit carries deep_link, which
        # points at the passage start, and the page needs to build a link
        # to the second the answer actually names -- about forty seconds
        # later in the Fink case, which is the difference between "cited
        # to the second" being true and being a slogan.
        data["url"] = row.get("url", "")
        hits.append(data)
    return {"question": question, "answer": result.answer, "hits": hits}


@app.get("/v1/threadguy/archive", dependencies=[Depends(public_rate_limit)])
async def threadguy_archive() -> dict:
    """What the ThreadGuy archive holds, for the readout the page opens
    with. Same shape as the MCG one, because it is the same kind of
    archive: a channel, ingested one episode at a time."""
    episodes = _threadguy_episodes()
    if not episodes:
        raise HTTPException(status_code=503, detail="unavailable")
    dates = sorted(e.get("published_at", "") for e in episodes
                   if e.get("published_at"))
    return {
        "episodes": len(episodes),
        "hours": round(sum(float(e.get("seconds") or 0)
                           for e in episodes) / 3600, 1),
        "first": dates[0] if dates else "",
        "last": dates[-1] if dates else "",
    }


@app.get("/v1/threadguy/episodes", dependencies=[Depends(public_rate_limit)])
async def threadguy_episodes() -> list[dict]:
    """The shelf, newest first. Six hundred streams is a list nobody reads
    to the end of, so the useful end is the top."""
    return sorted(
        ({"episode_id": e.get("id", ""), "title": e.get("title", ""),
          "url": e.get("url", ""),
          "published_at": e.get("published_at", ""),
          "seconds": int(float(e.get("seconds") or 0)),
          "format": e.get("format", ""),
          # Clips are cut from the X replay (_cut_from_x).
          "on_x": mcg_on_x.has_twin(e.get("id", ""))}
         for e in _threadguy_episodes()),
        key=lambda e: e["published_at"], reverse=True)


@app.get("/v1/threadguy/summaries", dependencies=[Depends(public_rate_limit)])
async def threadguy_summaries() -> dict:
    """The newest episodes condensed, with the second each topic starts."""
    notes = _threadguy_summaries()
    # Only what the page draws. The store also keeps the model and title it
    # was written with, which are for whoever reruns the script.
    return {"count": len(notes),
            "summaries": {vid: {"tldr": n.get("tldr", ""),
                                "topics": n.get("topics", [])}
                          for vid, n in notes.items()}}


@app.post("/v1/threadguy/search",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def threadguy_search(
    body: PodcastSearchRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Ask the ThreadGuy archive. Same engine, fifth corpus."""
    _track("threadguy_searches", q=body.query[:120])
    index = getattr(request.app.state, "threadguy", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")

    # Surface-keyed like the others, so no two archives can serve each
    # other's cached answers. Versioned because the answers changed: the
    # first ones were written under the Market Bubble prompt, and a key
    # that only moves with the question would go on serving them.
    key = make_key(_timed(body.query), surface="threadguy-v3", top_k=body.top_k)
    cached = answers.get(key)
    if cached is not None:
        _refund_budgets(request)
        return _threadguy_payload(body.query, cached)

    try:
        result = await index.search(body.query, top_k=body.top_k)
    except anthropic.RateLimitError as exc:
        raise HTTPException(status_code=429,
                            detail="Rate limited; retry shortly.") from exc
    except anthropic.APIError as exc:
        logger.error("Anthropic error on the ThreadGuy archive: %s",
                     type(exc).__name__)
        raise HTTPException(status_code=502,
                            detail="Model provider error.") from exc
    answers.put(key, result)
    return _threadguy_payload(body.query, result)


@app.post("/v1/threadguy/search/stream",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def threadguy_search_stream(
    body: PodcastSearchRequest, request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    """SSE variant of the ThreadGuy search: passages first, answer after."""
    _track("threadguy_searches", q=body.query[:120], stream=True)
    index = getattr(request.app.state, "threadguy", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")
    shelf = _threadguy_episodes()
    lengths = {e.get("id"): int(float(e.get("seconds") or 0)) for e in shelf}
    urls = {e.get("id"): e.get("url", "") for e in shelf}
    return _archive_stream(index, body.query, body.top_k, lengths, answers,
                           surface="threadguy-stream-v2", urls=urls)


def _threadguy_payload(question: str, result) -> dict:
    """The page's shape. The recording's own URL travels with each hit so
    the page can build a link to the second the answer names rather than
    to where the passage happened to start."""
    shelf = {e.get("id", ""): e for e in _threadguy_episodes()}
    hits = []
    for hit in (result.hits or []):
        data = hit.model_dump() if hasattr(hit, "model_dump") else dict(hit)
        row = shelf.get(data.get("episode_id")) or {}
        data["episode_seconds"] = int(float(row.get("seconds") or 0))
        data["url"] = row.get("url", "")
        hits.append(data)
    return {"question": question, "answer": result.answer, "hits": hits}


# --- rasmr ---------------------------------------------------------------------
#
# His YouTube channel, streams and interviews, plus the broadcasts he ran
# only on X. The shelf is written by scripts/ingest_mcg.py --archive rasmr
# and scripts/index_rasmr_x_broadcasts.py. Most of his streams go out on X
# and YouTube at once; data/rasmr_broadcast_links.json pairs the two, each
# pair measured by ear (scripts/pair_rasmr_broadcasts.py), so a moment can
# open on X at the same second: X second = YouTube second + offset.
RASMR_INDEX = _ROOT / "data" / "rasmr_index.json"
RASMR_LINKS = _ROOT / "data" / "rasmr_broadcast_links.json"
_RASMR_CACHE: list[dict] | None = None
_RASMR_LINKS_CACHE: dict | None = None


def _rasmr_episodes() -> list[dict]:
    """rasmr's shelf: titles, dates, runtimes. The passages are in the index."""
    global _RASMR_CACHE
    if _RASMR_CACHE is not None:
        return _RASMR_CACHE
    try:
        rows = json.loads(RASMR_INDEX.read_text())
        _RASMR_CACHE = rows if isinstance(rows, list) else list(rows.values())
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not load the rasmr index: %s", exc)
        _RASMR_CACHE = []
    return _RASMR_CACHE


def _rasmr_links() -> dict:
    """YouTube id -> the same stream on X, and how far apart the two run."""
    global _RASMR_LINKS_CACHE
    if _RASMR_LINKS_CACHE is not None:
        return _RASMR_LINKS_CACHE
    try:
        _RASMR_LINKS_CACHE = json.loads(RASMR_LINKS.read_text())
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not load the rasmr X pairs: %s", exc)
        _RASMR_LINKS_CACHE = {}
    return _RASMR_LINKS_CACHE


def _rasmr_on_x(episode_id: str) -> dict:
    """The X broadcast a YouTube stream is the same as, if it has one."""
    pair = _rasmr_links().get(episode_id) or {}
    broadcast = str(pair.get("broadcast") or "")
    if not re.fullmatch(r"https://x\.com/i/broadcasts/[A-Za-z0-9]+", broadcast):
        return {}
    # The page moves every second by one offset. A stream whose clocks
    # moved partway is stored as "sections" with no offset, and reading
    # that as 0 would open X at the wrong second; it keeps YouTube here
    # (replies still reach X through app.mcg_on_x, which reads sections).
    if "offset" not in pair:
        return {}
    try:
        offset = int(pair["offset"])
    except (TypeError, ValueError):
        return {}
    return {"x_broadcast": broadcast, "x_offset": offset}


@app.get("/v1/rasmr/archive", dependencies=[Depends(public_rate_limit)])
async def rasmr_archive() -> dict:
    """What rasmr's archive holds, for the readout the page opens with."""
    episodes = _rasmr_episodes()
    if not episodes:
        raise HTTPException(status_code=503, detail="unavailable")
    dates = sorted(e.get("published_at", "") for e in episodes
                   if e.get("published_at"))
    return {
        "episodes": len(episodes),
        "hours": round(sum(float(e.get("seconds") or 0)
                           for e in episodes) / 3600, 1),
        "first": dates[0] if dates else "",
        "last": dates[-1] if dates else "",
        "on_x": sum(1 for e in episodes
                    if e.get("source") == "x" or _rasmr_on_x(e.get("id", ""))),
    }


@app.get("/v1/rasmr/episodes", dependencies=[Depends(public_rate_limit)])
async def rasmr_episodes() -> list[dict]:
    """The shelf, newest first, each stream with its X twin when it has one."""
    return sorted(
        ({"episode_id": e.get("id", ""), "title": e.get("title", ""),
          "url": e.get("url", ""),
          "published_at": e.get("published_at", ""),
          "seconds": int(float(e.get("seconds") or 0)),
          "format": e.get("format", ""),
          **_rasmr_on_x(e.get("id", ""))}
         for e in _rasmr_episodes()),
        key=lambda e: e["published_at"], reverse=True)


@app.get("/v1/rasmr/summaries", dependencies=[Depends(public_rate_limit)])
async def rasmr_summaries() -> dict:
    """None written yet. The page asks, and draws its shelf either way."""
    return {"count": 0, "summaries": {}}


@app.post("/v1/rasmr/search",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def rasmr_search(
    body: PodcastSearchRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Ask rasmr's archive."""
    _track("rasmr_searches", q=body.query[:120])
    index = getattr(request.app.state, "rasmr", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")
    key = make_key(_timed(body.query), surface="rasmr-v1", top_k=body.top_k)
    cached = answers.get(key)
    if cached is not None:
        _refund_budgets(request)
        return _rasmr_payload(body.query, cached)
    try:
        result = await index.search(body.query, top_k=body.top_k)
    except anthropic.RateLimitError as exc:
        raise HTTPException(status_code=429,
                            detail="Rate limited; retry shortly.") from exc
    except anthropic.APIError as exc:
        logger.error("Anthropic error on the rasmr archive: %s",
                     type(exc).__name__)
        raise HTTPException(status_code=502,
                            detail="Model provider error.") from exc
    answers.put(key, result)
    return _rasmr_payload(body.query, result)


@app.post("/v1/rasmr/search/stream",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def rasmr_search_stream(
    body: PodcastSearchRequest, request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    """Passages first, answer after, like the other archives."""
    _track("rasmr_searches", q=body.query[:120], stream=True)
    index = getattr(request.app.state, "rasmr", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")
    shelf = _rasmr_episodes()
    lengths = {e.get("id"): int(float(e.get("seconds") or 0)) for e in shelf}
    urls = {e.get("id"): e.get("url", "") for e in shelf}
    return _archive_stream(index, body.query, body.top_k, lengths, answers,
                           surface="rasmr-stream-v1", urls=urls)


def _rasmr_payload(question: str, result) -> dict:
    """The page's shape, with the X twin of each stream that has one."""
    shelf = {e.get("id", ""): e for e in _rasmr_episodes()}
    hits = []
    for hit in (result.hits or []):
        data = hit.model_dump() if hasattr(hit, "model_dump") else dict(hit)
        row = shelf.get(data.get("episode_id")) or {}
        data["episode_seconds"] = int(float(row.get("seconds") or 0))
        data["url"] = row.get("url", "")
        data.update(_rasmr_on_x(data.get("episode_id", "")))
        hits.append(data)
    return {"question": question, "answer": result.answer, "hits": hits}


# --- streamers' own archives ---------------------------------------------------
#
# One streamer's streams, searchable by the streamer: "when did I call 48k"
# and the second it was said. The first is CryptoZachLA's, who asked for it
# on stream on 8 December 2026. Adding one is an entry here and one in
# scripts/ingest_mcg.py ARCHIVES, which writes the shelf and the passages.
# After every ingest, two files are rebuilt from what it kept on the Mac:
#
#     scripts/build_term_index.py --archive <name>    exact words
#     scripts/build_streamer_lines.py <name>          every line, timed
#
# and all three are named in the Dockerfile and .dockerignore.
#
# One page serves all of them (demo/streamer.html), told whose it is by the
# address. They are not rooms on the front door and the bot does not answer
# from them: each is made for its streamer and stays unlinked and out of
# search until they want it shown.
STREAMERS: dict[str, dict] = {
    "zach": {
        "name": "CryptoZachLA",
        "shelf": _ROOT / "data" / "zach_index.json",
        "namespace": "zach",
        # His YouTube streams that also went out on X (from 6 Oct 2026), and
        # how far apart the two run: X second = YouTube second + offset.
        "links": _ROOT / "data" / "zach_broadcast_links.json",
        # The bot answers from this archive when he asks about himself, when
        # a mention names him, or in his threads (app/x_bot.streamer_for).
        # The id from his own tweet's metadata: a handle can change hands.
        "x_id": "1531327171",
        "x_handle": "CryptoZachLA",
        "called": r"(?i)\b(?:crypto\s?zach(?:la)?|zach)\b",
        # Each asked of the archive before it went here, and each answered.
        "tries": [
            "when did i mention bitcoin at 48k",
            "what is my playbook for buying solana",
            "when did i talk about the golden pocket",
        ],
    },
}
_STREAMER_SHELVES: dict[str, list[dict]] = {}
_STREAMER_LINKS: dict[str, dict] = {}
# The page's own reads: the readout, the shelf and the exact scan. None of
# them calls a model. They are kept off the limiter the questions use (five
# at once, then one every five seconds), because a link that carries a
# question makes all of them and the question in the same moment, and the
# second question would have been refused.
_streamer_reads = RateLimiter(rpm=60)


def _streamer(who: str) -> dict:
    """The streamer an address names, or a 404 for one that is not here."""
    spec = STREAMERS.get(who)
    if spec is None:
        raise HTTPException(status_code=404, detail="No such archive.")
    return spec


def _streamer_episodes(who: str) -> list[dict]:
    """One streamer's shelf: titles, dates, runtimes."""
    if who in _STREAMER_SHELVES:
        return _STREAMER_SHELVES[who]
    try:
        rows = json.loads(STREAMERS[who]["shelf"].read_text())
        rows = rows if isinstance(rows, list) else list(rows.values())
    except Exception as exc:                                    # noqa: BLE001
        logger.warning("could not load the %s shelf: %s", who, exc)
        rows = []
    _STREAMER_SHELVES[who] = rows
    return rows


def _streamer_on_x(who: str, episode_id: str) -> dict:
    """The X broadcast a streamer's YouTube stream is the same as, and the
    offset between them, or nothing. Read the way rasmr's pairs are: a pair
    without a whole-number offset is not used, because reading it as 0
    would open X at the wrong second."""
    if who not in _STREAMER_LINKS:
        path = STREAMERS[who].get("links")
        try:
            _STREAMER_LINKS[who] = json.loads(path.read_text()) if path else {}
        except Exception as exc:                                # noqa: BLE001
            logger.warning("could not load the %s X pairs: %s", who, exc)
            _STREAMER_LINKS[who] = {}
    pair = _STREAMER_LINKS[who].get(episode_id) or {}
    broadcast = str(pair.get("broadcast") or "")
    if not re.fullmatch(r"https://x\.com/i/broadcasts/[A-Za-z0-9]+", broadcast):
        return {}
    offset = pair.get("offset")
    if not isinstance(offset, int) or isinstance(offset, bool):
        return {}
    return {"x_broadcast": broadcast, "x_offset": offset}


def _streamer_index(request: Request, who: str):
    _streamer(who)
    index = (getattr(request.app.state, "streamers", None) or {}).get(who)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")
    return index


@app.get("/v1/streamer/{who}/archive", dependencies=[Depends(_streamer_reads)])
async def streamer_archive(who: str) -> dict:
    """Whose archive this is and what it holds, for the page's readout."""
    spec = _streamer(who)
    episodes = _streamer_episodes(who)
    if not episodes:
        raise HTTPException(status_code=503, detail="unavailable")
    dates = sorted(e.get("published_at", "") for e in episodes
                   if e.get("published_at"))
    return {
        "name": spec["name"],
        "tries": list(spec.get("tries") or []),
        "episodes": len(episodes),
        "hours": round(sum(float(e.get("seconds") or 0)
                           for e in episodes) / 3600, 1),
        "first": dates[0] if dates else "",
        "last": dates[-1] if dates else "",
    }


@app.get("/v1/streamer/{who}/episodes", dependencies=[Depends(_streamer_reads)])
async def streamer_episodes(who: str) -> list[dict]:
    """The shelf, newest first."""
    _streamer(who)
    return sorted(
        ({"episode_id": e.get("id", ""), "title": e.get("title", ""),
          "url": e.get("url", ""),
          "published_at": e.get("published_at", ""),
          "seconds": int(float(e.get("seconds") or 0)),
          # The ingest files an upload that was not live on YouTube as an
          # interview. Here every row is one of the streamer's own streams.
          "format": "stream",
          **_streamer_on_x(who, e.get("id", ""))}
         for e in _streamer_episodes(who)),
        key=lambda e: e["published_at"], reverse=True)


@app.get("/v1/streamer/{who}/summaries", dependencies=[Depends(_streamer_reads)])
async def streamer_summaries(who: str) -> dict:
    """None written yet. The page asks, and draws its shelf either way."""
    _streamer(who)
    return {"count": 0, "summaries": {}}


@app.post("/v1/streamer/{who}/search",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def streamer_search(
    who: str,
    body: PodcastSearchRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Ask one streamer's archive."""
    index = _streamer_index(request, who)
    _track("streamer_searches", who=who, q=body.query[:120])
    key = make_key(_timed(body.query), surface=f"streamer-{who}-v1",
                   top_k=body.top_k)
    cached = answers.get(key)
    if cached is not None:
        _refund_budgets(request)
        return _streamer_payload(who, body.query, cached)
    try:
        result = await index.search(body.query, top_k=body.top_k)
    except anthropic.RateLimitError as exc:
        raise HTTPException(status_code=429,
                            detail="Rate limited; retry shortly.") from exc
    except anthropic.APIError as exc:
        logger.error("Anthropic error on the %s archive: %s",
                     who, type(exc).__name__)
        raise HTTPException(status_code=502,
                            detail="Model provider error.") from exc
    answers.put(key, result)
    return _streamer_payload(who, body.query, result)


@app.post("/v1/streamer/{who}/search/stream",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def streamer_search_stream(
    who: str, body: PodcastSearchRequest, request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    """Passages first, answer after, like the other archives."""
    index = _streamer_index(request, who)
    _track("streamer_searches", who=who, q=body.query[:120], stream=True)
    shelf = _streamer_episodes(who)
    lengths = {e.get("id"): int(float(e.get("seconds") or 0)) for e in shelf}
    urls = {e.get("id"): e.get("url", "") for e in shelf}
    return _archive_stream(index, body.query, body.top_k, lengths, answers,
                           surface=f"streamer-{who}-stream-v1", urls=urls)


_STREAMER_LINES: dict[str, said.Lines] = {}


def _streamer_lines(who: str) -> said.Lines:
    if who not in _STREAMER_LINES:
        _STREAMER_LINES[who] = said.Lines(said.path_for(who))
    return _STREAMER_LINES[who]


@app.get("/v1/streamer/{who}/said", dependencies=[Depends(_streamer_reads)])
async def streamer_said(who: str, q: str = Query("", max_length=300)) -> dict:
    """Every line that names what the question asks about, oldest first.

    Read straight off the transcript, so each time is the line's own: no
    model wrote it. See app/said.py for what is looked for and why.
    """
    _streamer(who)
    shelf = {e.get("id", ""): e for e in _streamer_episodes(who)}
    found = _streamer_lines(who).said(q)
    rows = []
    for line in found["lines"]:
        row = shelf.get(line["episode_id"])
        if row is None:
            continue
        rows.append({
            "episode_id": line["episode_id"], "title": row.get("title", ""),
            "url": row.get("url", ""),
            "published_at": row.get("published_at", ""),
            "seconds": line["seconds"],
            "timestamp": _timestamp(line["seconds"]),
            "before": line["before"], "text": line["text"],
            "then": line["then"],
            **_streamer_on_x(who, line["episode_id"])})
    rows.sort(key=lambda r: (r["published_at"], r["episode_id"], r["seconds"]))
    return {"looked_for": found["looked_for"], "count": len(rows),
            "lines": rows[:said.LIMIT]}


def _streamer_payload(who: str, question: str, result) -> dict:
    """The page's shape: each hit with its stream's length and address."""
    shelf = {e.get("id", ""): e for e in _streamer_episodes(who)}
    hits = []
    for hit in (result.hits or []):
        data = hit.model_dump() if hasattr(hit, "model_dump") else dict(hit)
        row = shelf.get(data.get("episode_id")) or {}
        data["episode_seconds"] = int(float(row.get("seconds") or 0))
        data["url"] = row.get("url", "")
        data.update(_streamer_on_x(who, data.get("episode_id") or ""))
        hits.append(data)
    return {"question": question, "answer": result.answer, "hits": hits}


# Each streamer's page at a short address of its own.
for _who in STREAMERS:
    _shortcut(f"/{_who}", f"/demo/streamer.html?s={_who}")


@app.get("/v1/mcg/archive", dependencies=[Depends(public_rate_limit)])
async def mcg_archive() -> dict:
    """What the MCG archive holds, for the readout the page opens with."""
    episodes = _mcg_episodes()
    if not episodes:
        raise HTTPException(status_code=503, detail="unavailable")
    dates = sorted(e.get("published_at", "") for e in episodes
                   if e.get("published_at"))
    return {
        "episodes": len(episodes),
        "hours": round(sum(float(e.get("seconds") or 0)
                           for e in episodes) / 3600, 1),
        "first": dates[0] if dates else "",
        "last": dates[-1] if dates else "",
    }


@app.get("/v1/mcg/episodes", dependencies=[Depends(public_rate_limit)])
async def mcg_episodes() -> list[dict]:
    """The shelf. Newest first here -- 458 episodes is a list nobody reads
    to the end of, so the useful end is the top."""
    return sorted(
        ({"episode_id": e.get("id", ""), "title": e.get("title", ""),
          "url": e.get("url", ""),
          "published_at": e.get("published_at", ""),
          "seconds": int(float(e.get("seconds") or 0)),
          # Interview or stream: the shelf labels each row with it.
          "format": e.get("format", ""),
          # Clips are cut from the X replay (_cut_from_x).
          "on_x": mcg_on_x.has_twin(e.get("id", "")),
          # Who was on it and what it was about. Two different strengths of
          # claim and they stay separate here: `guests` were introduced out
          # loud and checked against the transcript, `subject` is read off
          # the title and is never a speaker.
          **mcg_guest_index.for_episode(e.get("id", ""), e.get("title", ""))}
         for e in _mcg_episodes()),
        key=lambda e: e["published_at"], reverse=True)


@app.get("/v1/mcg/summaries", dependencies=[Depends(public_rate_limit)])
async def mcg_summaries() -> dict:
    """Every episode condensed, with the seconds each topic starts at."""
    return {"count": len(_mcg_summaries()), "summaries": _mcg_summaries()}


@app.post("/v1/mcg/search",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def mcg_search(
    body: PodcastSearchRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """Ask the MCG archive. Same engine, a third corpus, its own index."""
    _track("mcg_searches", q=body.query[:120])
    index = getattr(request.app.state, "mcg", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")

    # Keyed by surface, like the others. Three archives sharing one cache
    # would be the namespace failure arriving by a different road.
    key = make_key(_timed(body.query), surface="mcg", top_k=body.top_k)
    cached = answers.get(key)
    if cached is not None:
        _refund_budgets(request)
        return _mcg_payload(body.query, cached)

    try:
        result = await index.search(body.query, top_k=body.top_k)
    except anthropic.RateLimitError as exc:
        raise HTTPException(status_code=429,
                            detail="Rate limited; retry shortly.") from exc
    except anthropic.APIError as exc:
        logger.error("Anthropic error on the MCG archive: %s",
                     type(exc).__name__)
        raise HTTPException(status_code=502,
                            detail="Model provider error.") from exc
    answers.put(key, result)
    return _mcg_payload(body.query, result)


def _mcg_payload(question: str, result) -> dict:
    """The shape the page renders. Same position bar as the Musk page --
    these run to four hours, so a timestamp on its own says little."""
    lengths = {e.get("id"): int(float(e.get("seconds") or 0))
               for e in _mcg_episodes()}
    hits = []
    # Every passage the answer was written from, not the first six. The
    # model reads all of them (retrieval adds exact-name matches on top
    # of the top six), so a trimmed list let an answer cite a moment the
    # page never showed: 12 of 37 MCG answers did. Market Bubble never
    # trimmed; these two now match it.
    for hit in (result.hits or []):
        data = hit.model_dump() if hasattr(hit, "model_dump") else dict(hit)
        data["episode_seconds"] = lengths.get(data.get("episode_id"), 0)
        hits.append(data)
    return {"question": question, "answer": result.answer, "hits": hits}


# ─── streaming, for the two younger archives ──────────────────────────────
#
# The podcast page has streamed since the SSE endpoint above was written;
# these two shipped later and never got it, so a first-time visitor to
# /elon or /mcg watched a spinner for four to eight seconds with nothing
# on screen. The passages are ready long before the answer is, and showing
# them is the difference between a page that looks slow and one that looks
# like it is working.
#
# One generator rather than two: the archives differ only in which index
# answers and how long its recordings run. The hits they emit carry
# episode_seconds like the blocking payloads do, because both pages draw a
# position bar from it -- a timestamp says little about a conversation that
# runs eight and a half hours.
#
# Nothing here reads or writes the answer cache, matching the podcast
# stream. A cached answer has no deltas to replay, and half-streaming a
# stored string to fake it would be theatre. The cost is that a repeated
# question on these two pages pays again; the blocking endpoints still
# serve the cache, and the fallback path below still reaches them.
def _archive_stream(index, query: str, top_k, lengths: dict,
                    answers=None, surface: str = "archive",
                    urls: dict | None = None):
    """Passages first, then the answer — replayed from cache on a repeat.

    The non-streaming endpoints have been cached since the cache existed;
    these never were, so every repeat of an example chip or a shared link
    paid the full model call again. `surface` keeps the archives apart:
    the same words asked of the Musk recordings and of MCG are different
    questions with different answers.
    """
    key = make_key(_timed(query), surface=surface, top_k=top_k) if answers else None
    cached = answers.get(key) if (answers and answers.enabled) else None

    async def event_source():
        if cached:
            yield f"event: hits\ndata: {json.dumps(cached['hits'])}\n\n"
            yield f"data: {json.dumps({'text': cached['answer']})}\n\n"
            yield "event: done\ndata: {}\n\n"
            return
        hits = await index.retrieve(query, top_k)
        enriched = []
        # All of them: the answer below is written from every hit, so the
        # page has to show every hit or its citations point at nothing.
        for hit in (hits or []):
            data = hit.model_dump() if hasattr(hit, "model_dump") else dict(hit)
            data["episode_seconds"] = lengths.get(data.get("episode_id"), 0)
            if urls is not None:
                data["url"] = urls.get(data.get("episode_id"), "")
            enriched.append(data)
        yield f"event: hits\ndata: {json.dumps(enriched)}\n\n"
        whole = []
        try:
            async for delta in index.answer_stream(query, hits):
                if delta == "\x00REFUSAL\x00":
                    refusal = json.dumps({"text": PODCAST_REFUSAL})
                    yield f"event: refusal\ndata: {refusal}\n\n"
                    return
                whole.append(delta)
                yield f"data: {json.dumps({'text': delta})}\n\n"
            # Complete answers only: a stream that died halfway would
            # otherwise be replayed instantly, forever, to everyone.
            if whole and answers and answers.enabled:
                answer = "".join(whole)
                # Same reasoning as the podcast stream: the text has
                # already reached this viewer and cannot be recalled,
                # but the replay can. A shared link serves the stored
                # answer as one frame, so an invented recording would
                # otherwise be handed to every reader who follows it.
                # Only the Musk archive: the show names this knows are
                # Rogan and Lex, and MCG has neither.
                if surface.startswith("elon"):
                    fixed, relabelled = sources.correct(answer, hits)
                    if relabelled:
                        logger.warning("source corrected before caching a "
                                       "streamed answer — %s",
                                       "; ".join(relabelled))
                        answer = fixed
                answers.put(key, {"answer": answer, "hits": enriched})
            yield "event: done\ndata: {}\n\n"
        except asyncio.CancelledError:
            raise
        except Exception as exc:                              # noqa: BLE001
            logger.exception("Archive stream failure: %s", exc)
            yield ("event: error\ndata: "
                   + json.dumps({"detail": "stream failed"}) + "\n\n")

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/v1/elon/search/stream",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def elon_search_stream(
    body: PodcastSearchRequest, request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    """SSE variant of the Musk search: passages first, answer after."""
    _track("elon_searches", q=body.query[:120], stream=True)
    index = getattr(request.app.state, "elon", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")
    lengths = {e["episode_id"]: int(_runtime(e)) for e in _elon_episodes()}
    return _archive_stream(index, body.query, body.top_k, lengths,
                           answers, surface="elon-stream-v2")


@app.post("/v1/mcg/search/stream",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(per_client_daily), Depends(daily_budget)])
async def mcg_search_stream(
    body: PodcastSearchRequest, request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    """SSE variant of the MCG search."""
    _track("mcg_searches", q=body.query[:120], stream=True)
    index = getattr(request.app.state, "mcg", None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")
    lengths = {e.get("id"): int(float(e.get("seconds") or 0))
               for e in _mcg_episodes()}
    return _archive_stream(index, body.query, body.top_k, lengths,
                           answers, surface="mcg-stream")


# ─── MCG's interviews, from MCG's own transcripts ─────────────────────────
#
# A page for MCG to try, not one of the archives: nothing links to it, no
# search engine may keep it, and every route wants the code. Without the
# two settings it is not there at all.

_saves: set[asyncio.Task] = set()


def _interviews(request: Request) -> own_words.MCGInterviews:
    index = getattr(request.app.state, "mcg_interviews", None)
    code = get_settings().mcg_page_code
    if index is None or not code:
        raise HTTPException(status_code=404, detail="Not Found")
    given = request.headers.get("x-page-code", "")
    if not hmac.compare_digest(given.encode(), code.encode()):
        raise HTTPException(status_code=401, detail="That code does not open this page.")
    return index


def _save_question(question: str, answer: str, answered: bool,
                   where: str | None = None) -> None:
    """Kept so a miss can be found and fixed. The page says it is. Only on
    the server: a question asked while testing is not a reader's."""
    if not os.environ.get("RENDER_GIT_COMMIT"):
        return
    log = QuestionLog()
    task = asyncio.create_task(log.record(
        question, source="mcg-interviews", answered=answered,
        episode=where, reply=answer))
    _saves.add(task)                 # or it can be collected before it runs
    task.add_done_callback(_saves.discard)


@app.get("/mcg/interviews", include_in_schema=False)
async def mcg_interviews_page(request: Request) -> FileResponse:
    if getattr(request.app.state, "mcg_interviews", None) is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(_ROOT / "demo" / "mcg-interviews.html",
                        headers={"X-Robots-Tag": "noindex, nofollow",
                                 "Cache-Control": "no-cache",
                                 "Referrer-Policy": "strict-origin-when-cross-origin"})


@app.get("/v1/mcg/interviews", dependencies=[Depends(public_rate_limit)],
         include_in_schema=False)
async def mcg_interviews_list(request: Request) -> JSONResponse:
    return JSONResponse(_interviews(request).listing(),
                        headers={"Cache-Control": "no-store"})


@app.post("/v1/mcg/interviews/search/stream", include_in_schema=False,
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit),
                        Depends(_interviews),
                        Depends(per_client_daily), Depends(daily_budget)])
async def mcg_interviews_search(
    body: InterviewAskRequest, request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> StreamingResponse:
    index = _interviews(request)
    shelf = index.shelf
    if shelf is None:
        raise HTTPException(status_code=503, detail="The interviews are still loading.")
    if body.interview and body.interview not in shelf.interviews:
        raise HTTPException(status_code=404, detail="No interview by that name.")
    # One interview is read whole, so there is no deeper to go in it.
    seen = None if body.interview else body.seen
    _track("mcg_interview_searches" if seen is None else "mcg_interview_digs",
           q=body.query[:120])

    def done(answer: str) -> None:
        nothing = (own_words.MISSING, own_words.NOTHING_ELSE)
        _save_question(body.query if seen is None else f"DEEPER: {body.query}",
                       answer, not answer.startswith(nothing), body.interview)

    # The version is in the key: a transcript they correct must not be
    # answered from what was stored before it. So is what was already seen.
    which = body.interview or ""
    if seen is not None:
        which = "past-" + hashlib.sha256("\n".join(sorted(set(seen))).encode()).hexdigest()[:16]
    return _archive_stream(own_words.Asked(index, body.interview, done, seen), body.query,
                           None, {}, answers,
                           surface=f"mcg-interviews-{shelf.version}-{which}")


@app.post("/v1/mcg/interviews/wrong", status_code=204, include_in_schema=False,
          dependencies=[Depends(public_rate_limit), Depends(_interviews)])
async def mcg_interviews_wrong(body: WrongAnswerRequest) -> Response:
    """The reader says an answer is wrong, and what it should have been."""
    _track("mcg_interview_wrong", q=body.query[:120])
    _save_question(f"WRONG: {body.query}", f"{body.note}\n---\n{body.answer}", False)
    return Response(status_code=204)


# ─── clips ────────────────────────────────────────────────────────────────
#
# Half the archive is X broadcasts, and about half of each one never
# reaches the YouTube upload — so for those minutes a rendered clip is the
# only copy of the moment that exists anywhere. That is why this renders
# at the quality of a clip cut by hand rather than a preview.
#
# It used to say the reason was that X cannot link to a timestamp. It can:
# the broadcast player seeks on ?t=<seconds>.
#
# The cost of that is real: ~2.2 CPU-seconds per second of output, one
# encode at a time. So the limiter here is deliberately far tighter than
# the one on search, and it is per-IP rather than global, because the
# failure being prevented is one person queueing thirty clips.

# Three an hour. A person clipping a moment they just found does it once or
# twice; thirty in a row is a script.
clip_rate_limit = RateLimiter(rpm=3, burst=3)

_EPISODES_CACHE: dict[str, dict] | None = None


def _episodes_by_id() -> dict[str, dict]:
    """episodes.json, parsed once, on the first clip anyone asks for.

    Loaded lazily rather than at boot because it is the largest file the
    service owns and nothing else at runtime reads it: a deploy that never
    cuts a clip should never pay for it.
    """
    global _EPISODES_CACHE
    if _EPISODES_CACHE is not None:
        return _EPISODES_CACHE
    # The plain file locally, the gzipped one in the image. episodes.json is
    # 7.3MB and regenerated by every ingest, so committing it would add a
    # fresh 7MB blob to git each time — it stays ignored, and the 2.3MB
    # gzip beside it is what ships. Decompressing costs 0.04s, once.
    raw = _ROOT / "data" / "episodes.json"
    packed = _ROOT / "data" / "episodes.json.gz"
    try:
        if raw.exists():
            data = json.loads(raw.read_text())
        else:
            with gzip.open(packed, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
        _EPISODES_CACHE = {e["episode_id"]: e for e in data}
        logger.info("loaded %d episodes for clipping from %s",
                    len(_EPISODES_CACHE),
                    raw.name if raw.exists() else packed.name)
    except Exception as exc:  # noqa: BLE001
        # Clipping degrades to a 404 per episode rather than taking the
        # service down; everything else here works without this file.
        logger.warning("could not load episodes for clipping: %s", exc)
        _EPISODES_CACHE = {}
    return _EPISODES_CACHE


_SPEAKERS_CACHE: dict | None = None


def _speaker_labels() -> dict:
    """Who said each line, for every archive that knows: the broadcast's
    map and the Musk archive's, parsed once. Absent is fine, no names
    then.

    Two files because they are made differently, by ear for the hosts
    and by recurrence for Musk, and episode ids never collide across
    them. Either one failing to load costs its own names and not the
    other's.
    """
    global _SPEAKERS_CACHE
    if _SPEAKERS_CACHE is not None:
        return _SPEAKERS_CACHE
    labels: dict = {}
    for name in ("speaker_map.json", "elon_speaker_map.json"):
        path = _ROOT / "data" / name
        try:
            if path.exists():
                labels.update(json.loads(path.read_text()))
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not load %s: %s", name, exc)
    _SPEAKERS_CACHE = labels
    return _SPEAKERS_CACHE


@app.post("/v1/quote/check", dependencies=[Depends(public_rate_limit),
                                           Depends(global_rate_limit)])
async def quote_check(body: QuoteCheckRequest) -> dict:
    """Was this actually said, and where.

    No model runs here, which is the point twice over. It costs nothing,
    so it needs no budget dependency and cannot be a way to drain the
    daily allowance. And a verifier that asked a model whether a quote is
    real would be answering from the same kind of thing that invents
    quotes — this reads the transcript and reports what is in it.
    """
    _track("quote_checks", q=body.quote[:120])
    archive = list(_episodes_by_id().values()) + _elon_episodes()
    if not archive:
        raise HTTPException(status_code=503,
                            detail="Transcripts are not loaded on this "
                                   "instance; cannot verify anything.")
    return quotes.check(body.quote, archive, _speaker_labels())


@app.post("/v1/podcast/clip", dependencies=[Depends(clip_rate_limit)])
async def podcast_clip(req: ClipRequest, request: Request) -> dict:
    """Queue a clip. Returns a job id to poll — the render outlives a request."""
    service = getattr(request.app.state, "clips", None)
    if service is None or not ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="Clipping is not available on this server.")

    episode = _episodes_by_id().get(req.episode_id)
    if episode is None:
        raise HTTPException(status_code=404, detail="No such episode.")

    start, end = float(req.start), float(req.end)
    length = end - start
    if length < MIN_CLIP_SECONDS or length > MAX_CLIP_SECONDS:
        raise HTTPException(
            status_code=400,
            detail=f"A clip has to be between {MIN_CLIP_SECONDS} and "
                   f"{MAX_CLIP_SECONDS} seconds — that one is "
                   f"{length:.0f}.")

    # A queue this deep already means a wait of minutes; taking the job
    # anyway would just hide that behind a spinner.
    if service.queued_count() >= 4:
        raise HTTPException(
            status_code=429,
            detail="A few clips are already rendering — try again shortly.",
            headers={"Retry-After": "120"})

    job = service.submit(episode, start, end)
    _track("clips_requested")
    return {"job_id": job.id, "status": job.status,
            "seconds": round(length, 1),
            "queue_position": service.queued_count()}


@app.get("/v1/podcast/clip/{job_id}")
async def podcast_clip_status(job_id: str, request: Request) -> dict:
    service = getattr(request.app.state, "clips", None)
    job = service.get(job_id) if service else None
    if job is None:
        # Expired and never-existed are the same answer on purpose: a job id
        # is a capability, and confirming which ids were real would let one
        # be guessed.
        raise HTTPException(status_code=404, detail="No such clip.")
    # Redacted: the error is yt-dlp's or ffmpeg's own text, and either can
    # quote the proxy URL with its password in it.
    return {"job_id": job.id, "status": job.status,
            "error": redact(job.error) if job.error else job.error,
            "ready": job.status == "done",
            "url": f"/v1/podcast/clip/{job.id}/file"
                   if job.status == "done" else None}


@app.get("/v1/podcast/clip/{job_id}/file")
async def podcast_clip_file(job_id: str, request: Request):
    return _clip_file(job_id, request, "market-bubble")


def _clip_file(job_id: str, request: Request, name: str):
    """A finished clip, downloaded under its archive's name. Not a route:
    the name is fixed by the route that calls it, never by the caller."""
    service = getattr(request.app.state, "clips", None)
    job = service.get(job_id) if service else None
    if job is None or job.status != "done" or not job.path:
        raise HTTPException(status_code=404, detail="No such clip.")
    if not job.path.exists():
        # The sweep deletes on a TTL, so a job can be "done" and its file
        # already gone.
        raise HTTPException(status_code=410, detail="That clip has expired.")
    _track("clips_downloaded")
    return FileResponse(job.path, media_type="video/mp4",
                        filename=f"{name}-{job.id}.mp4")


# An MCG episode assembled for the clipper, kept briefly.
#
# Market Bubble clips read their captions from data/episodes.json, which is
# in the image. MCG has no transcripts anywhere on disk by design, so the
# words come back from the vectors that hold them -- one filtered query per
# episode, cached because a viewer who clips a moment usually clips the one
# beside it next.
_MCG_CLIP_TTL = 900
_mcg_clip_episodes: dict[tuple[str, str], tuple[float, dict]] = {}


async def _vector_clip_episode(request: Request, archive: str, shelf: list,
                               namespace: str, episode_id: str) -> dict | None:
    """The episode a clip needs: url, title, and captions with seconds.

    For an archive that keeps no transcripts on disk, MCG and ThreadGuy:
    the captions are rebuilt from the episode's own vectors.
    """
    row = next((e for e in shelf if e.get("id") == episode_id), None)
    if row is None:
        return None

    now = asyncio.get_event_loop().time()
    hit = _mcg_clip_episodes.get((archive, episode_id))
    if hit and now - hit[0] < _MCG_CLIP_TTL:
        return hit[1]

    index = getattr(request.app.state, archive, None)
    if index is None:
        return None
    settings = get_settings()
    try:
        # Blocking client on a single-worker server, same reason the render
        # itself is threaded off.
        segments = await asyncio.to_thread(
            mcg_transcript.rebuild, index.index, namespace,
            settings.embedding_dimension, episode_id)
    except Exception as exc:  # noqa: BLE001 — a clip is not worth a 500
        logger.warning("%s transcript rebuild failed for %s: %s",
                       archive, episode_id, exc)
        return None
    if not segments:
        return None

    episode = {"episode_id": episode_id, "title": row.get("title", ""),
               "url": row.get("url", ""), "platform": "youtube",
               "segments": segments}
    if len(_mcg_clip_episodes) >= 32:
        _mcg_clip_episodes.clear()
    _mcg_clip_episodes[(archive, episode_id)] = (now, episode)
    return episode


async def _mcg_clip_episode(request: Request, episode_id: str) -> dict | None:
    return await _vector_clip_episode(request, "mcg", _mcg_episodes(),
                                      get_settings().mcg_namespace, episode_id)


def _queue_clip(request: Request, episode: dict | None, start: float,
                end: float, counter: str) -> dict:
    """Validate and queue a clip. Shared so every archive refuses the same
    things in the same words."""
    service = getattr(request.app.state, "clips", None)
    if service is None or not ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="Clipping is not available on this server.")
    if episode is None:
        raise HTTPException(status_code=404, detail="No such episode.")
    length = float(end) - float(start)
    if length < MIN_CLIP_SECONDS or length > MAX_CLIP_SECONDS:
        raise HTTPException(
            status_code=400,
            detail=f"A clip has to be between {MIN_CLIP_SECONDS} and "
                   f"{MAX_CLIP_SECONDS} seconds — that one is "
                   f"{length:.0f}.")
    if service.queued_count() >= 4:
        raise HTTPException(
            status_code=429,
            detail="A few clips are already rendering — try again shortly.",
            headers={"Retry-After": "120"})
    job = service.submit(episode, float(start), float(end))
    _track(counter)
    return {"job_id": job.id, "status": job.status,
            "seconds": round(length, 1),
            "queue_position": service.queued_count()}


def _cut_from_x(episode: dict | None, start: float,
                end: float) -> tuple[dict | None, float, float]:
    """The same clip cut from the X replay, when the recording went out on
    X and the whole clip sits where the two clocks are known.

    On 9 Dec 2026 YouTube refused every section fetch, from the Mac and
    through CLIP_PROXY alike, while X served the same seconds. The page
    asks in YouTube seconds, so the url, the captions and the times all
    move to X's clock together. Anything else goes to YouTube as before.
    """
    if not episode:
        return episode, start, end
    pair = mcg_on_x.twin(episode["episode_id"], float(start), float(end))
    if pair is None:
        return episode, start, end
    broadcast, offset = pair
    # Same length; a clip from 0:00 must not ask X for a second before 0.
    at = max(0.0, float(start) + offset)
    moved = [{**seg, "t": float(seg.get("t", 0.0)) + offset}
             for seg in episode.get("segments", [])]
    return ({**episode, "url": broadcast, "platform": "x", "segments": moved},
            at, at + float(end) - float(start))


@app.post("/v1/mcg/clip", dependencies=[Depends(clip_rate_limit)])
async def mcg_clip(req: ClipRequest, request: Request) -> dict:
    """Queue a clip from the MCG archive. Same queue, same renderer.

    Cut from the X replay where the show went out on X (_cut_from_x).
    The rest is YouTube, which refuses a datacentre IP, so it needs
    CLIP_PROXY and, since 9 Dec 2026, fails even with it.
    """
    service = getattr(request.app.state, "clips", None)
    if service is None or not ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="Clipping is not available on this server.")
    episode = await _mcg_clip_episode(request, req.episode_id)
    episode, start, end = _cut_from_x(episode, req.start, req.end)
    return _queue_clip(request, episode, start, end, "mcg_clips_requested")


@app.get("/v1/mcg/clip/{job_id}")
async def mcg_clip_status(job_id: str, request: Request) -> dict:
    """Same jobs as the other archive -- an id is an id -- with this
    archive's file url, so a caller never has to switch prefixes."""
    body = await podcast_clip_status(job_id, request)
    if body.get("url"):
        body["url"] = f"/v1/mcg/clip/{job_id}/file"
    return body


@app.get("/v1/mcg/clip/{job_id}/file")
async def mcg_clip_file(job_id: str, request: Request):
    return _clip_file(job_id, request, "mcg-live")


@app.post("/v1/threadguy/clip", dependencies=[Depends(clip_rate_limit)])
async def threadguy_clip(req: ClipRequest, request: Request) -> dict:
    """Queue a clip from the ThreadGuy archive. Same queue, same renderer
    as MCG, captions rebuilt from the vectors the same way, and cut from
    the X replay the same way where there is one."""
    service = getattr(request.app.state, "clips", None)
    if service is None or not ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="Clipping is not available on this server.")
    episode = await _vector_clip_episode(
        request, "threadguy", _threadguy_episodes(),
        get_settings().threadguy_namespace, req.episode_id)
    episode, start, end = _cut_from_x(episode, req.start, req.end)
    return _queue_clip(request, episode, start, end,
                       "threadguy_clips_requested")


@app.get("/v1/threadguy/clip/{job_id}")
async def threadguy_clip_status(job_id: str, request: Request) -> dict:
    body = await podcast_clip_status(job_id, request)
    if body.get("url"):
        body["url"] = f"/v1/threadguy/clip/{job_id}/file"
    return body


@app.get("/v1/threadguy/clip/{job_id}/file")
async def threadguy_clip_file(job_id: str, request: Request):
    return _clip_file(job_id, request, "threadguy")


# A streamer's own archive (STREAMERS). Same queue, same renderer, same
# limits. The captions come from the streamer's lines file, the one the
# "every line that says it" list is read from, so a clip reads nothing
# back out of the index. Zach's tweet promised "the timestamp and clip".
#
# Cut from the X replay when the stream went out on X. On 9 Dec 2026
# YouTube refused every section fetch, from the Mac and through the
# server's proxy alike ("The page needs to be reloaded", a 403 on the
# video itself), while X served the same 12 seconds in 7. The page asks in
# YouTube seconds; the clip is cut at the X second the pair gives.
def _streamer_clip_episode(who: str, episode_id: str) -> tuple[dict | None, int]:
    row = next((e for e in _streamer_episodes(who)
                if e.get("id") == episode_id), None)
    lines = _streamer_lines(who).stream(episode_id) if row else []
    if not lines:
        return None, 0
    twin = _streamer_on_x(who, episode_id)
    offset = twin.get("x_offset", 0)
    return {"episode_id": episode_id, "title": row.get("title", ""),
            "url": twin.get("x_broadcast") or row.get("url", ""),
            "platform": "x" if twin else "youtube",
            "segments": [{"t": float(t + offset), "text": text}
                         for t, text in lines]}, offset


@app.post("/v1/streamer/{who}/clip", dependencies=[Depends(clip_rate_limit)])
async def streamer_clip(who: str, req: ClipRequest, request: Request) -> dict:
    """Queue a clip from a streamer's archive. YouTube, so in production
    it goes through CLIP_PROXY like MCG and ThreadGuy do."""
    _streamer(who)
    service = getattr(request.app.state, "clips", None)
    if service is None or not ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="Clipping is not available on this server.")
    episode, offset = _streamer_clip_episode(who, req.episode_id)
    # Same length either way; a clip from 0:00 on a stream X starts four
    # seconds earlier must not ask X for second -4.
    start = max(0.0, float(req.start) + offset)
    return _queue_clip(request, episode, start,
                       start + float(req.end) - float(req.start),
                       "streamer_clips_requested")


@app.get("/v1/streamer/{who}/clip/{job_id}")
async def streamer_clip_status(who: str, job_id: str, request: Request) -> dict:
    _streamer(who)
    body = await podcast_clip_status(job_id, request)
    if body.get("url"):
        body["url"] = f"/v1/streamer/{who}/clip/{job_id}/file"
    return body


@app.get("/v1/streamer/{who}/clip/{job_id}/file")
async def streamer_clip_file(who: str, job_id: str, request: Request):
    # The file is named after the streamer the route names, and that has to
    # be one of ours: _streamer is a 404 for anything else.
    _streamer(who)
    return _clip_file(job_id, request, who)


# ─── the browser extension ────────────────────────────────────────────────
#
# extension/ puts a button on X posts that are recordings in these
# archives: the summary, an ask box, and times that move X's own player to
# the second. Three routes, and only the last one costs anything.

_X_UNKNOWN = "Not a post this archive has."



@app.get("/v1/x/shelf", dependencies=[Depends(public_rate_limit)])
async def x_shelf(response: Response) -> dict:
    """Which posts get a button.

    The extension downloads this and decides for itself which posts on
    the page are ours, so what anyone scrolls past on X never reaches this
    server. Only a click on the button sends a post id.
    """
    response.headers["Cache-Control"] = "public, max-age=3600"
    posts = x_posts.listing()
    return {"count": len(posts), "posts": posts}


@app.get("/v1/x/post/{post_id}", dependencies=[Depends(public_rate_limit)])
async def x_post(post_id: str) -> dict:
    """The panel for one post: what it is, its summary when it has one,
    and the X second for every time the summary writes. No model call."""
    found = x_posts.describe(post_id) if x_posts.POST_ID.fullmatch(post_id) else None
    if found is None:
        raise HTTPException(status_code=404, detail=_X_UNKNOWN)
    _track("x_extension_opens")
    return found


# A style note for the model, never part of the query that is embedded.
_X_INSTRUCTION = ("The reader is watching this one recording on X and asked "
                  "about it, and every excerpt is from it. Answer from them "
                  "and give the time each point was said.")


@app.post("/v1/x/ask",
          dependencies=[Depends(public_rate_limit), Depends(global_rate_limit)])
async def x_ask(
    body: XAskRequest,
    request: Request,
    answers: AnswerCache = Depends(get_answers),
) -> dict:
    """A question about the post the reader is watching, answered from that
    recording only, with the X second of every time in the answer.

    The same limits as every other question this service answers. Nothing
    the caller sends picks an index or a namespace: the post id is looked
    up in the shelf, and only what the shelf says is used.

    The two daily budgets are charged here, once the question is known to
    reach the model, rather than as dependencies. As dependencies they ran
    before anything was checked: asks about posts that don't exist spent
    the service-wide one without a model call, so one address could empty
    everybody's day for free. Found in review on 31 Oct 2026. The
    per-minute limits above still count every request.
    """
    found = x_posts.shelf().get(body.post)
    if found is None:
        raise HTTPException(status_code=404, detail=_X_UNKNOWN)
    index = getattr(request.app.state, found["archive"], None)
    if index is None:
        raise HTTPException(status_code=503, detail="The archive is not loaded.")
    _track("x_extension_asks", post=body.post, q=body.question[:120])

    key = make_key(_timed(body.question), surface=f"x:{body.post}")
    result = answers.get(key)
    if result is None:
        # The client's cap first: one already at it is turned away without
        # spending a slot of everyone's day. And if the day is what's out,
        # the client's slot comes back, since nothing was asked.
        await per_client_daily(request)
        try:
            await daily_budget(request)
        except HTTPException:
            per_client_daily.refund(request)
            raise
        try:
            result = await index.search(body.question, instruction=_X_INSTRUCTION,
                                        episode_id=found["episode_id"])
        except anthropic.RateLimitError as exc:
            raise HTTPException(status_code=429,
                                detail="Rate limited; retry shortly.") from exc
        except anthropic.APIError as exc:
            logger.error("Anthropic error on an extension question: %s",
                         type(exc).__name__)
            raise HTTPException(status_code=502,
                                detail="Model provider error.") from exc
        if found["archive"] == "podcast":
            # The page's guard, for the page's archive: a line the
            # transcript labels as one host is never given to the other.
            fixed, demoted = attribution.correct(result.answer, result.hits)
            if demoted:
                result = result.model_copy(update={"answer": fixed})
        answers.put(key, result)
    times, links = x_posts.marks(result.answer, found)
    return {"answer": result.answer, "refused": bool(result.refused),
            "times": times, "links": links}

