"""Line up every token named on air across the shows.

    .venv/bin/python scripts/build_longtail.py              # print the counts
    .venv/bin/python scripts/build_longtail.py --write      # save the line-up
    .venv/bin/python scripts/build_longtail.py --identify   # match tickers to coins

The line-up reads the mention files already in data/, no network. Matching
asks Coingecko for its coin list and the top 1,000 by market cap, kept in
data/.longtail_cache/ so a second run asks for nothing (--refresh to redo).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import (  # noqa: E402
    coingecko,
    longtail,
    longtail_identity,
    longtail_onchain,
    longtail_prices,
)

DATA = ROOT / "data"
OUT = DATA / "longtail_candidates.json"
TOKENS = DATA / "longtail_tokens.json"
BOARD = DATA / "early.json"
CHARTS = DATA / "early_charts.json"
VERDICTS = DATA / "early_verdicts.json"
CHECK_FIRST = 3  # mentions read per token per show, in case the first is not about the token
CACHE = DATA / ".longtail_cache"
REVIEW = CACHE / "review" / "passages.json"

RANK_PAGES = 4  # 250 a page, so the top 1,000
REFINE = 6       # candidates per ticker whose own pool list is read
PACE = 0.15      # seconds between calls, well under the plan's limit
DAY_PAGES = 8    # each page of day candles reaches back about six months
STALE = 6 * 3600  # a minute price older than this is not "when it was said"
OLD_POOLS = 4     # older pools tried when the token's own history is too young
THIN = 5          # fewer day candles than this after the mention is not a history
KEEP_DAYS = 3     # answers stamped with a day are asked again daily, old ones go
SIMPLE_BATCH = 100  # coin ids per /simple/price call
LOST_NOW = 3      # an unattended run may lose today's price on this many tokens
MISSED_DAYS = 7   # and a token may go without an answer this long before a person looks

# show -> the file pairing its YouTube ids with X broadcasts
LINKS = {
    "podcast": "broadcast_links.json",
    "mcg": "mcg_broadcast_links.json",
    "threadguy": "threadguy_broadcast_links.json",
    "rasmr": "rasmr_broadcast_links.json",
}


def load(name: str):
    """A data file, or its packed copy. data/episodes.json is not in the
    repo, only episodes.json.gz is."""
    path = DATA / name
    if not path.is_file():
        with gzip.open(DATA / f"{name}.gz", "rt") as f:
            return json.load(f)
    with open(path) as f:
        return json.load(f)


def build() -> list[dict]:
    per_show = {}
    for show, (mentions_file, dates_file) in longtail.SHOWS.items():
        path = DATA / mentions_file
        if not path.is_file():
            continue
        dates = longtail.episode_dates(load(dates_file))
        per_show[show] = longtail.first_mentions(load(mentions_file)["assets"], dates)
    return longtail.line_up(per_show)


def cached(name: str, fetch, refresh: bool):
    """What Coingecko said last time, or ask again."""
    path = CACHE / name
    if path.is_file() and not refresh:
        return json.loads(path.read_text())
    got = fetch()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(got))
    return got


def identify(tokens: list[dict], refresh: bool) -> list[dict]:
    api = coingecko.Coingecko(coingecko.api_key())
    coins = cached("coins_list.json", api.coins_list, refresh)

    def top() -> list[dict]:
        rows = []
        for page in range(1, RANK_PAGES + 1):
            rows.extend(api.markets_page(page))
        return [{"id": r["id"], "rank": r.get("market_cap_rank")} for r in rows]

    rank = {r["id"]: r["rank"] for r in cached("ranks.json", top, refresh) if r["rank"]}
    print(f"coingecko: {len(coins)} coins, {len(rank)} ranked, {api.calls} calls this run")
    return longtail_identity.identify(tokens, coins, rank)


def onchain(tokens: list[dict], rows: list[dict], refresh: bool, min_shows: int) -> None:
    """Second pass, on Solana: was each match trading when it was named,
    and is there one token behind a ticker Coingecko's coin list did not settle."""
    api = coingecko.Coingecko(coingecko.api_key())
    by_symbol = {r["symbol"]: r for r in rows}

    def ask(name: str, path: str, **params):
        def fetch():
            time.sleep(PACE)
            return api.get(path, **params)
        return cached(name, fetch, refresh)

    def pools_of(mint: str) -> dict:
        return ask(f"onchain/pools_{mint}.json", f"/onchain/networks/{longtail_onchain.NETWORK}/tokens/{mint}/pools")

    def search_solana(symbol: str) -> list[dict]:
        search = ask(f"onchain/search_{symbol}.json", "/onchain/search/pools",
                     query=symbol, network=longtail_onchain.NETWORK,
                     include="base_token", page=1)
        return longtail_onchain.candidates(search, symbol)

    for token in tokens:
        if len(token["shows"]) < min_shows:
            continue
        row = by_symbol[token["symbol"]]
        said = token["first_date"]
        mint = row.get("solana") or ""

        if row["status"] == "likely" and not mint:
            # the coin list gave no Solana address, the pool search may know one
            same = [c for c in search_solana(token["symbol"]) if c["coingecko_id"] == row.get("coingecko_id")]
            if len(same) == 1:
                mint = row["solana"] = same[0]["address"]

        if row["status"] == "unresolved":
            cands = search_solana(token["symbol"])
            # a search shows a few pools per token, its own list has the earliest
            cands.sort(key=lambda c: (not c["coingecko_id"], -c["liquidity_usd"]))
            for cand in cands[:REFINE]:
                pools = pools_of(cand["address"])
                cand["first_pool"] = longtail_onchain.first_pool(pools) or cand["first_pool"]
                cand["liquidity_usd"] = longtail_onchain.liquidity(pools) or cand["liquidity_usd"]
            pick, why = longtail_onchain.pick_by_show(token, cands[:REFINE])
            row["onchain"] = why
            row["solana_candidates"] = len(cands)
            if pick is None:
                continue
            mint = pick["address"]
            row.update({"status": "listed", "why": why, "name": pick["name"], "solana": mint,
                        "first_pool": pick["first_pool"], "liquidity_usd": round(pick["liquidity_usd"], 2)})
            if pick["coingecko_id"]:
                row["coingecko_id"] = pick["coingecko_id"]
            else:
                # Anyone can mint a token with a project's name. With no Coingecko
                # listing, Coingecko's own verified mark is the only thing that
                # tells the real one from a copy.
                seen = longtail_onchain.facts(ask(
                    f"onchain/info_{mint}.json", f"/onchain/networks/{longtail_onchain.NETWORK}/tokens/{mint}/info"))
                if not seen["verified"]:
                    row["status"] = "likely"
                    row["why"] = "name matches, but the token is neither listed nor verified by coingecko"
        elif mint:
            pools = pools_of(mint)
            row["first_pool"] = longtail_onchain.first_pool(pools)
            row["liquidity_usd"] = round(longtail_onchain.liquidity(pools), 2)
            trading = longtail_onchain.was_trading(row["first_pool"], said)
            if row["status"] == "likely":
                if not trading:
                    row["status"] = "unresolved"
                    row["why"] = "its only listing had no solana pool when it was named"
                    continue
                if not longtail_identity.named_after(token["symbol"], row.get("name")):
                    # left for the transcript to settle, see worth_reading()
                    row["why"] = "only listing for the ticker, but it is not named after it"
                    info = ask(f"onchain/info_{mint}.json",
                               f"/onchain/networks/{longtail_onchain.NETWORK}/tokens/{mint}/info")
                    row.update({k: v for k, v in longtail_onchain.facts(info).items()
                                if k != "name" and v not in ("", None)})
                    continue
                row["status"] = "listed"
                row["why"] = "only listing for the ticker, named after it, trading when named"
            elif row["first_pool"] and not trading:
                # matched by name, so this is talk before the token traded
                row["named_before_trading"] = True
        else:
            continue

        info = ask(f"onchain/info_{mint}.json", f"/onchain/networks/{longtail_onchain.NETWORK}/tokens/{mint}/info")
        row.update({k: v for k, v in longtail_onchain.facts(info).items() if k != "name" and v not in ("", None)})
    print(f"coingecko onchain: {api.calls} calls this run")


def moments_by_show() -> dict[str, dict]:
    """show -> {dates, links, moments by ticker}, every mention kept."""
    out = {}
    for show, (mentions_file, dates_file) in longtail.SHOWS.items():
        by_symbol: dict[str, list[dict]] = {}
        for asset in load(mentions_file)["assets"]:
            if asset.get("asset_class") not in longtail.TOKEN_CLASSES:
                continue
            symbol = longtail.clean_symbol(asset.get("symbol"))
            if symbol:
                by_symbol.setdefault(symbol, []).extend(asset.get("moments") or [])
        links = load(LINKS[show]) if show in LINKS else {}
        out[show] = {"dates": longtail.episode_dates(load(dates_file)), "links": links, "moments": by_symbol}
    return out


def mentions_of(symbol: str, show: str, data: dict, born: str, verdicts: dict) -> list[dict]:
    """The first few mentions of a token on one show: the report's moments
    and any line a person found that the report missed."""
    moments = data["moments"].get(symbol, [])
    moments = moments + longtail_prices.found_moments(symbol, show, verdicts, moments)
    return longtail_prices.mentions_after(moments, data["dates"], born, CHECK_FIRST)


def worth_reading(row: dict) -> bool:
    """A match the transcript can settle: a Solana token Coingecko lists.

    "likely" rows are the only Coingecko listing for their ticker, but under
    another name ("Anonymous Cat" for ZCAT). Reading the line decides them.
    A token that is neither listed nor verified stays out: any copy can carry
    the name, and the transcript cannot tell copies apart.
    """
    if not row.get("solana") or not row.get("first_pool"):
        return False
    if row["status"] == "listed":
        return True
    return row["status"] == "likely" and bool(row.get("coingecko_id"))


def off_board(row: dict, ask) -> str:
    """Why a matched token does not belong on a board of Solana tokens, '' if it does."""
    if longtail_onchain.is_copy(row.get("name")):
        return "a wrapped copy"
    if not row.get("coingecko_id"):
        return ""
    try:
        coin = ask(f"coin_{row['coingecko_id']}.json", f"/coins/{row['coingecko_id']}",
                   localization="false", tickers="false", market_data="false",
                   community_data="false", developer_data="false")
    except RuntimeError:
        return ""
    return longtail_onchain.not_a_solana_token(coin)


def asker(api, refresh: bool):
    """Ask Coingecko once per question and keep the answer."""
    def ask(name: str, path: str, **params):
        def fetch():
            time.sleep(PACE)
            return api.get(path, **params)
        return cached(name, fetch, refresh)
    return ask


def lines_for(show: str, episode_id: str, podcast: dict, reader) -> list[dict] | None:
    """One recording's lines with their seconds, None when not on this Mac."""
    if show == "podcast":
        return podcast.get(episode_id)
    from app import local_cache
    lines = local_cache.load_lines(show, episode_id)
    if lines is None and reader is not None:
        lines = reader(show, episode_id)
    return lines


def index_reader():
    """Reads a recording's lines from Pinecone once and keeps them here."""
    from pinecone import Pinecone

    from app import egress
    from app.config import get_settings
    from scripts import extract_mcg_assets as extractor

    settings = get_settings()
    client = Pinecone(api_key=settings.pinecone_api_key)
    indexes: dict[str, object] = {}

    def read(show: str, episode_id: str) -> list[dict] | None:
        spec = extractor.ARCHIVES[show]
        name = spec["index"](settings)
        if name not in indexes:
            indexes[name] = egress.metered(client.Index(name), "longtail")
        return extractor.timed_lines(show, indexes[name], spec["passages"](settings),
                                     settings.embedding_dimension, episode_id, False)
    return read


def review(rows: list[dict], read_index: bool) -> None:
    """Lay out what was said around each first mention, for a person to read."""
    shows = moments_by_show()
    podcast = {e["episode_id"]: e.get("segments") or [] for e in load("episodes.json")}
    reader = index_reader() if read_index else None
    verdicts = json.loads(VERDICTS.read_text()) if VERDICTS.is_file() else {}
    ask = asker(coingecko.Coingecko(coingecko.api_key()), False)
    items, blind = [], 0
    for row in rows:
        if not worth_reading(row) or off_board(row, ask):
            continue
        for show, data in shows.items():
            found = mentions_of(row["symbol"], show, data, row["first_pool"], verdicts)
            for m in found:
                key = longtail_prices.verdict_key(row["symbol"], show, m)
                lines = lines_for(show, m["episode_id"], podcast, reader)
                said = longtail_prices.passage(lines or [], m["start_seconds"])
                blind += 0 if said else 1
                items.append({
                    "key": key, "symbol": row["symbol"], "name": row.get("name") or "", "show": show,
                    "date": m["date"], "title": m["title"], "seconds": m["start_seconds"],
                    "note": m["note"], "passage": said, "verdict": verdicts.get(key),
                })
    REVIEW.parent.mkdir(parents=True, exist_ok=True)
    REVIEW.write_text(json.dumps(items, indent=1))
    unread = sum(1 for i in items if i["verdict"] is None)
    print(f"{len(items)} mentions laid out, {unread} with no verdict yet, {blind} with no lines on this Mac")
    if read_index:
        from app import egress
        print(f"pinecone read: {egress.snapshot()['since_start_mb']} MB")
    print(f"wrote {REVIEW.relative_to(ROOT)}")


def price(rows: list[dict], refresh: bool) -> tuple[list[dict], dict, dict]:
    """The board: each Solana token, who named it first and what it did after.
    Also each token's day closes for its chart, and what was left off and why."""
    api = coingecko.Coingecko(coingecko.api_key())
    shows = moments_by_show()
    base = f"/onchain/networks/{longtail_onchain.NETWORK}/tokens"

    def ask(name: str, path: str, **params):
        def fetch():
            time.sleep(PACE)
            return api.get(path, **params)
        return cached(name, fetch, refresh)

    def candles(got: dict) -> list[list]:
        return ((got.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []

    pools_at = f"/onchain/networks/{longtail_onchain.NETWORK}/pools"

    today = datetime.now(UTC).strftime("%Y%m%d")

    def older_pools(mint: str, day: str) -> list[str]:
        pools = ask(f"onchain/pools_{mint}.json", f"{base}/{mint}/pools")
        return longtail_onchain.pools_before(pools, day)[:OLD_POOLS]

    def facts_today(mint: str) -> dict:
        """Liquidity and holders as of this run. The ones on the matched
        row are from the day the token was matched."""
        pools = ask(f"today/pools_{mint}_{today}.json", f"{base}/{mint}/pools")
        info = ask(f"today/info_{mint}_{today}.json", f"{base}/{mint}/info")
        held = longtail_onchain.liquidity(pools)
        # pools that all fail the check leave no figure, which is not zero
        known = held or not pools.get("data")
        return {"liquidity_usd": round(held, 2) if known else None,
                "holders": longtail_onchain.facts(info)["holders"]}

    def page_back(name: str, path: str, back_to: int, before: int | None, **params) -> list[list]:
        """Day candles, newest page first, until they reach back_to.
        Each page is kept under the moment it ends at, and the newest one
        under today's date, so tomorrow's run asks for today's close."""
        out: list[list] = []
        for _ in range(DAY_PAGES):
            got = candles(ask(f"onchain/{name}_{before or 'now-' + today}.json", path, limit=1000,
                              before_timestamp=before, **params))
            if not got:
                break
            out.extend(got)
            oldest = min(c[0] for c in got)
            if oldest <= back_to:
                break
            before = oldest - 1
        return out

    def days_of(mint: str, back_to: int) -> list[list]:
        """Day candles from today back to the day it was first named."""
        own = page_back(f"days_{mint}", f"{base}/{mint}/ohlcv/day", back_to, None,
                        include_inactive_source="true")
        day = datetime.fromtimestamp(back_to, UTC).date().isoformat()
        return longtail_prices.with_older_pools(
            own, back_to, THIN, lambda: older_pools(mint, day),
            lambda pool: page_back(f"pooldays_{pool}", f"{pools_at}/{pool}/ohlcv/day", back_to, None, token=mint))

    def minute_of(mint: str, when: float, day: str) -> float | None:
        """The price in the minute it was said, from the token or an older pool."""
        tries = [(f"onchain/min_{mint}_{int(when)}.json", f"{base}/{mint}/ohlcv/minute",
                  {"include_inactive_source": "true"})]
        tries += [(f"onchain/poolmin_{pool}_{int(when)}.json", f"{pools_at}/{pool}/ohlcv/minute", {"token": mint})
                  for pool in older_pools(mint, day)]
        for name, path, extra in tries:
            got = candles(ask(name, path, aggregate=1, limit=1, before_timestamp=int(when), **extra))
            if got and when - got[0][0] <= STALE:
                return float(got[0][4])
        return None

    verdicts = json.loads(VERDICTS.read_text()) if VERDICTS.is_file() else {}
    board = []
    charts = {}
    left_out = Counter()
    dropped = Counter()
    for row in rows:
        mint, born = row.get("solana"), row.get("first_pool")
        if not worth_reading(row):
            continue
        why_not = off_board(row, ask)
        if why_not:
            # Aave or Chainlink bridged over: its first Solana pool is not
            # when the coin began, so "who was early" would mean nothing
            left_out[why_not] += 1
            continue
        named = {}
        for show, data in shows.items():
            found = mentions_of(row["symbol"], show, data, born, verdicts)
            if not found:
                continue
            # only a mention somebody read against the transcript and kept
            first = longtail_prices.first_kept(row["symbol"], show, found, verdicts)
            if first is None:
                keys = [longtail_prices.verdict_key(row["symbol"], show, m) for m in found]
                dropped["not read yet" if any(k not in verdicts for k in keys) else "not about the token"] += 1
                continue
            verdict = verdicts[longtail_prices.verdict_key(row["symbol"], show, first)]
            first["said"] = verdict.get("quote") or ""
            named[show] = first
        if not named:
            continue
        earliest = min(longtail_prices.day_start(m["date"]) for m in named.values())
        days = days_of(mint, earliest)
        last = days[-1] if days else None
        now = float(last[4]) if last and time.time() - last[0] < 3 * longtail_prices.DAY else None

        for show, m in named.items():
            when = longtail_prices.said_at(m["episode_id"], m["start_seconds"], shows[show]["links"])
            cost = minute_of(mint, when, m["date"]) if when is not None else None
            if cost is not None:
                m["precision"] = "minute"
                m["when"] = datetime.fromtimestamp(when, UTC).isoformat(timespec="seconds")
            else:
                m["precision"] = "day"
                when = longtail_prices.day_start(m["date"])
                cost = longtail_prices.close_on(days, m["date"])
            m["sort"] = when
            m["watch"] = longtail_prices.watch_link(
                m["link"], m["episode_id"], m["start_seconds"], shows[show]["links"])
            m.update(longtail_prices.outcome(cost, when, days, now))

        if all(m["price"] is None for m in named.values()):
            # named on air, but Coingecko has no trade for it on any of those days
            left_out["no price history for the day it was named"] += 1
            continue
        order = sorted(named, key=lambda s: (named[s]["sort"], s))
        first_day = named[order[0]]["date"]
        same_day = [s for s in order if named[s]["date"] == first_day]
        # same day only counts as a win when both were timed to the minute
        tie = len(same_day) > 1 and any(named[s]["precision"] != "minute" for s in same_day)
        for m in named.values():
            del m["sort"]
        points = longtail_prices.chart(days, earliest)
        if len(points) < 2:
            left_out["traded for less than two days"] += 1
            continue
        charts[row["symbol"]] = points
        fresh = facts_today(mint)
        board.append({
            "symbol": row["symbol"],
            "name": row.get("name") or "",
            "mint": mint,
            "coingecko_id": row.get("coingecko_id") or "",
            "first_pool": born,
            "verified": bool(row.get("verified")),
            "holders": fresh["holders"] if fresh["holders"] is not None else row.get("holders"),
            "twitter": row.get("twitter") or "",
            "image": row.get("image") or "",
            "liquidity_usd": fresh["liquidity_usd"],
            "price_now": now,
            "shows": named,
            "order": order,
            "first_show": "" if tie else order[0],
            "tied_first": same_day if tie else [],
        })
    print(f"coingecko prices: {api.calls} calls this run, {len(board)} tokens on the board, "
          f"{sum(left_out.values())} matched tokens left off")
    for why, n in left_out.most_common():
        print(f"  {n} left off: {why}")
    for why, n in dropped.most_common():
        print(f"  {n} show mentions left off: {why}")
    board.sort(key=lambda t: (-len(t["shows"]), t["symbol"]))
    checked = {
        "mentions_read": len(verdicts),
        "mentions_kept": sum(1 for v in verdicts.values() if v.get("keep")),
        "mentions_rejected": sum(1 for v in verdicts.values() if not v.get("keep")),
        "tokens_left_off": dict(left_out.most_common()),
    }
    return board, charts, checked


def save(path: Path, text: str) -> None:
    """Write a file whole or not at all. The morning job commits the board
    it finds, so a run cut short must not leave half of one."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


def prune(today: str) -> int:
    """Clear answers stamped with a day more than KEEP_DAYS back. Each run
    asks again for whatever ends at today, so yesterday's copies pile up."""
    cutoff = (datetime.strptime(today, "%Y%m%d") - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
    stale = [f for f in [*(CACHE / "onchain").glob("*_now-????????.json"), *(CACHE / "today").glob("*_????????.json")]
             if f.stem[-8:].isdigit() and f.stem[-8:] < cutoff]
    for f in stale:
        f.unlink()
    return len(stale)


def carry_missing(before: list[dict], board: list[dict], verdicts: dict, today: str) -> list[dict]:
    """The tokens on file that Coingecko gave nothing for this morning, to
    stay on the board with no price rather than an old one.

    Only when every line on the row is still kept: a row somebody has since
    rejected has to go. missed_since remembers the first such morning.
    """
    have = {t["symbol"] for t in board}
    out = []
    for token in before:
        keys = longtail_prices.rows_of([token])
        if token["symbol"] in have or not all((verdicts.get(k) or {}).get("keep") for k in keys):
            continue
        kept = {k: v for k, v in token.items() if k != "second_source"}
        kept["price_now"] = None
        kept["shows"] = {show: {**m, "now": None} for show, m in token["shows"].items()}
        kept["missed_since"] = token.get("missed_since") or today
        out.append(kept)
    return out


def held(before: list[dict], board: list[dict], verdicts: dict, today: str) -> list[str]:
    """Why an unattended run must not replace the board on file, [] if it may.

    The morning job moves prices, and puts up a line a person has read and
    kept once Coingecko has a price for its day. A line nobody has kept, a
    row that vanishes, or too many tokens with no price wait for a person.
    """
    old, new = longtail_prices.rows_of(before), longtail_prices.rows_of(board)
    why = []
    if old - new:
        why.append(f"{len(old - new)} rows gone: {', '.join(sorted(old - new)[:5])}")
    unread = {k for k in new - old if not (verdicts.get(k) or {}).get("keep")}
    if unread:
        why.append(f"{len(unread)} rows new: {', '.join(sorted(unread)[:5])}")
    missed = [t for t in board if t.get("missed_since")]
    if len(missed) > LOST_NOW:
        why.append(f"{len(missed)} tokens with no answer: {', '.join(t['symbol'] for t in missed[:5])}")
    long_gone = [t["symbol"] for t in missed
                 if (date.fromisoformat(today) - date.fromisoformat(t["missed_since"])).days > MISSED_DAYS]
    if long_gone:
        why.append(f"no answer for over {MISSED_DAYS} days: {', '.join(long_gone)}")
    had = sum(1 for t in before if t.get("price_now") is not None)
    has = sum(1 for t in board if t.get("price_now") is not None)
    if had - has > LOST_NOW:
        why.append(f"{had - has} tokens lost today's price")
    seen = sum(1 for t in before if t.get("second_source"))
    sees = sum(1 for t in board if t.get("second_source"))
    if seen - sees > LOST_NOW:
        why.append(f"{seen - sees} tokens lost their second price")
    return why


def crosscheck(refresh: bool) -> None:
    """Set the board beside a second price for each coin, and say where they differ.

    The board is priced from Solana pool candles. A coin Coingecko lists
    also has its own price, drawn from every market it trades on. For each
    token's first mention the change since then is worked out again from
    that price, and kept on the row next to the pool's.
    """
    doc = json.loads(BOARD.read_text())
    second_prices(doc, refresh)
    save(BOARD, json.dumps(doc, indent=1) + "\n")


def second_prices(doc: dict, refresh: bool) -> None:
    """crosscheck on a board held in memory. Nothing is written here."""
    api = coingecko.Coingecko(coingecko.api_key())
    ask = asker(api, refresh)
    today = datetime.now(UTC).strftime("%Y%m%d")
    for token in doc["tokens"]:
        token.pop("second_source", None)
    listed = [t for t in doc["tokens"] if t.get("coingecko_id") and t.get("order")]
    ids = sorted({t["coingecko_id"] for t in listed})
    now: dict[str, float] = {}
    for i in range(0, len(ids), SIMPLE_BATCH):
        batch = ",".join(ids[i:i + SIMPLE_BATCH])
        # kept under the coins asked for, so a board that gained a token
        # today is not answered from this morning's shorter list
        asked = hashlib.sha256(batch.encode()).hexdigest()[:12]
        got = ask(f"today/simple_{asked}_{today}.json", "/simple/price", ids=batch, vs_currencies="usd")
        now.update({coin: float(v["usd"]) for coin, v in got.items() if v.get("usd")})
    differ = []
    compared = 0
    for token in listed:
        first = token["shows"][token["order"][0]]
        coin_now = now.get(token["coingecko_id"])
        if first.get("now") is None or coin_now is None:
            continue
        day = first["date"]
        when = datetime.fromisoformat(first["when"]).timestamp() if first.get("when") else longtail_prices.day_end(day)
        try:
            got = ask(f"coinday_{token['coingecko_id']}_{day}.json",
                      f"/coins/{token['coingecko_id']}/market_chart/range", vs_currency="usd",
                      **{"from": longtail_prices.day_start(day), "to": longtail_prices.day_end(day) + 1})
        except RuntimeError:
            continue
        # no price that day: the coin was named on air before Coingecko listed it
        then = longtail_prices.price_near(got.get("prices") or [], when)
        coin = longtail_prices.change(then, coin_now)
        if coin is None:
            continue
        compared += 1
        agrees = longtail_prices.sources_agree(first["now"], coin)
        token["second_source"] = {"now": coin, "agrees": agrees}
        if not agrees:
            differ.append(token["symbol"])
            print(f"  {token['symbol']:10} pool {first['now']:+.1f}%  coin {coin:+.1f}%")
    doc["checked"]["second_source"] = {"compared": compared, "agree": compared - len(differ), "differ": sorted(differ)}
    print(f"second price: {compared} tokens compared, {compared - len(differ)} agree, {len(differ)} differ, "
          f"{len(doc['tokens']) - compared} with no second price, {api.calls} calls this run")


def report(tokens: list[dict], rows: list[dict]) -> None:
    shows = {t["symbol"]: len(t["shows"]) for t in tokens}
    for label, keep in (("all tokens", lambda n: True), ("on 2+ shows", lambda n: n >= 2)):
        some = [r for r in rows if keep(shows[r["symbol"]])]
        status = Counter(r["status"] for r in some)
        on_solana = sum(1 for r in some if r["status"] == "listed" and r.get("solana"))
        print(f"{label}: {len(some)} | matched {status['listed']} ({on_solana} with a Solana address), "
              f"likely {status['likely']}, not known yet {status['unresolved']}")
        for why, n in Counter(r["why"] for r in some).most_common():
            print(f"  {n:5} {why}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true", help="save data/longtail_candidates.json")
    parser.add_argument("--identify", action="store_true", help="match tickers to Coingecko coins")
    parser.add_argument("--refresh", action="store_true", help="ask Coingecko again")
    parser.add_argument("--onchain", action="store_true",
                        help="with --identify: check each match on Solana (needs COINGECKO_API_KEY)")
    parser.add_argument("--review", action="store_true",
                        help="lay out what was said around each first mention, to be read")
    parser.add_argument("--read-index", action="store_true",
                        help="with --review: read missing lines from Pinecone, once, and keep them")
    parser.add_argument("--price", action="store_true",
                        help="price every matched Solana token from when it was named (needs the key)")
    parser.add_argument("--hold", action="store_true",
                        help="with --price: write nothing if the rows on the board would change")
    parser.add_argument("--crosscheck", action="store_true",
                        help="compare the board with Coingecko's own price for each coin")
    parser.add_argument("--min-shows", type=int, default=2,
                        help="onchain pass only for tokens named on this many shows")
    args = parser.parse_args()

    tokens = build()
    by_shows = Counter(len(token["shows"]) for token in tokens)
    print(f"{len(tokens)} tokens named on air")
    for n in sorted(by_shows, reverse=True):
        print(f"  on {n} show{'s' if n > 1 else ''}: {by_shows[n]}")

    now = datetime.now(UTC).isoformat(timespec="seconds")
    if args.write:
        OUT.write_text(json.dumps({"built_at": now, "tokens": tokens}, indent=1) + "\n")
        print(f"wrote {OUT.relative_to(ROOT)}")

    if args.identify:
        rows = identify(tokens, args.refresh)
        report(tokens, rows)
        if args.onchain:
            onchain(tokens, rows, args.refresh, args.min_shows)
            report(tokens, rows)
        doc = {
            "built_at": now,
            "source": "Coingecko API: /coins/list, /coins/markets, /onchain/search/pools, "
                      "/onchain/networks/solana/tokens/{address}/pools and /info",
            "tokens": rows,
        }
        TOKENS.write_text(json.dumps(doc, indent=1) + "\n")
        print(f"wrote {TOKENS.relative_to(ROOT)}")

    if args.review:
        review(json.loads(TOKENS.read_text())["tokens"], args.read_index)

    if args.price:
        rows = json.loads(TOKENS.read_text())["tokens"]
        board, charts, checked = price(rows, args.refresh)
        doc = {
            "built_at": now,
            "source": "Coingecko API: /onchain/networks/solana/tokens/{address}/ohlcv/day and /ohlcv/minute",
            "checked": checked,
            "tokens": board,
        }
        if args.crosscheck:
            # before anything is written: a board is saved with its second
            # price or, if that fails, not saved at all
            second_prices(doc, args.refresh)
        if args.hold:
            before = json.loads(BOARD.read_text())["tokens"] if BOARD.is_file() else []
            verdicts = json.loads(VERDICTS.read_text()) if VERDICTS.is_file() else {}
            today = datetime.now(UTC).date().isoformat()
            missing = carry_missing(before, board, verdicts, today)
            if missing:
                print("no answer from Coingecko, kept with no price: "
                      + ", ".join(t["symbol"] for t in missing))
                drawn = json.loads(CHARTS.read_text())["charts"] if CHARTS.is_file() else {}
                charts.update({t["symbol"]: drawn[t["symbol"]] for t in missing if t["symbol"] in drawn})
                board.extend(missing)
                board.sort(key=lambda t: (-len(t["shows"]), t["symbol"]))
            why = held(before, board, verdicts, today)
            if why:
                sys.exit("the board on file stays, nothing written: " + "; ".join(why))
            arrived = longtail_prices.rows_of(board) - longtail_prices.rows_of(before)
            if arrived:
                print(f"read before, on the board from today: {', '.join(sorted(arrived)[:5])}")
        cleared = prune(datetime.now(UTC).strftime("%Y%m%d"))
        if cleared:
            print(f"cleared {cleared} answers from earlier days")
        save(BOARD, json.dumps(doc, indent=1) + "\n")
        save(CHARTS, json.dumps({"built_at": now, "charts": charts}, separators=(",", ":")) + "\n")
        print(f"wrote {BOARD.relative_to(ROOT)} and {CHARTS.relative_to(ROOT)}")
    elif args.crosscheck:
        crosscheck(args.refresh)


if __name__ == "__main__":
    main()
