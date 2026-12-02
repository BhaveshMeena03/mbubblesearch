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
import json
import sys
import time
from collections import Counter
from datetime import UTC, datetime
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
CACHE = DATA / ".longtail_cache"

RANK_PAGES = 4  # 250 a page, so the top 1,000
REFINE = 6       # candidates per ticker whose own pool list is read
PACE = 0.15      # seconds between calls, well under the plan's limit
DAY_PAGES = 8    # each page of day candles reaches back about six months
STALE = 6 * 3600  # a minute price older than this is not "when it was said"

# show -> the file pairing its YouTube ids with X broadcasts
LINKS = {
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
            pick, why = longtail_onchain.pick_onchain(token["symbol"], token["names"], said, cands[:REFINE])
            row["onchain"] = why
            row["solana_candidates"] = len(cands)
            if pick is None:
                continue
            mint = pick["address"]
            row.update({"status": "listed", "why": why, "name": pick["name"], "solana": mint,
                        "first_pool": pick["first_pool"], "liquidity_usd": round(pick["liquidity_usd"], 2)})
            if pick["coingecko_id"]:
                row["coingecko_id"] = pick["coingecko_id"]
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
                    row["why"] = "only listing for the ticker, but it is not named after it"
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


def price(rows: list[dict], refresh: bool) -> tuple[list[dict], dict]:
    """The board: each Solana token, who named it first and what it did after.
    Also each token's day closes for its chart."""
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

    def older_pool(mint: str, day: str) -> str:
        pools = ask(f"onchain/pools_{mint}.json", f"{base}/{mint}/pools")
        return longtail_onchain.pool_before(pools, day)

    def page_back(name: str, path: str, back_to: int, before: int | None, **params) -> list[list]:
        out: list[list] = []
        for page in range(DAY_PAGES):
            got = candles(ask(f"onchain/{name}_{page}.json", path, limit=1000,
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
        out = page_back(f"days_{mint}", f"{base}/{mint}/ohlcv/day", back_to, None,
                        include_inactive_source="true")
        oldest = min((c[0] for c in out), default=None)
        if oldest is None or oldest > back_to:
            # the token's own history follows a pool younger than the mention
            day = datetime.fromtimestamp(back_to, UTC).date().isoformat()
            pool = older_pool(mint, day)
            if pool:
                out.extend(page_back(f"pooldays_{pool}", f"{pools_at}/{pool}/ohlcv/day", back_to,
                                     oldest - 1 if oldest else None, token=mint))
        return sorted({c[0]: c for c in out}.values())

    def minute_of(mint: str, when: float, day: str) -> float | None:
        """The price in the minute it was said, from the token or an older pool."""
        got = candles(ask(f"onchain/min_{mint}_{int(when)}.json", f"{base}/{mint}/ohlcv/minute",
                          aggregate=1, limit=1, before_timestamp=int(when),
                          include_inactive_source="true"))
        if not (got and when - got[0][0] <= STALE):
            pool = older_pool(mint, day)
            got = candles(ask(f"onchain/poolmin_{pool}_{int(when)}.json", f"{pools_at}/{pool}/ohlcv/minute",
                              aggregate=1, limit=1, before_timestamp=int(when), token=mint)) if pool else []
        if got and when - got[0][0] <= STALE:
            return float(got[0][4])
        return None

    def native_chain(coin_id: str) -> str:
        """The chain Coingecko says a coin lives on, '' when it does not say."""
        try:
            coin = ask(f"coin_{coin_id}.json", f"/coins/{coin_id}", localization="false", tickers="false",
                       market_data="false", community_data="false", developer_data="false")
        except RuntimeError:
            return ""
        return coin.get("asset_platform_id") or ""

    board = []
    charts = {}
    bridged = []
    for row in rows:
        mint, born = row.get("solana"), row.get("first_pool")
        if row["status"] != "listed" or not mint or not born:
            continue
        native = native_chain(row["coingecko_id"]) if row.get("coingecko_id") else ""
        if native and native != longtail_onchain.NETWORK:
            # Aave or Chainlink bridged over: its first Solana pool is not
            # when the coin began, so "who was early" would mean nothing
            bridged.append(row["symbol"])
            continue
        named = {}
        for show, data in shows.items():
            first = longtail_prices.first_after(data["moments"].get(row["symbol"], []), data["dates"], born)
            if first:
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

        order = sorted(named, key=lambda s: (named[s]["sort"], s))
        first_day = named[order[0]]["date"]
        same_day = [s for s in order if named[s]["date"] == first_day]
        # same day only counts as a win when both were timed to the minute
        tie = len(same_day) > 1 and any(named[s]["precision"] != "minute" for s in same_day)
        for m in named.values():
            del m["sort"]
        charts[row["symbol"]] = longtail_prices.chart(days, earliest)
        board.append({
            "symbol": row["symbol"],
            "name": row.get("name") or "",
            "mint": mint,
            "coingecko_id": row.get("coingecko_id") or "",
            "first_pool": born,
            "verified": bool(row.get("verified")),
            "holders": row.get("holders"),
            "twitter": row.get("twitter") or "",
            "liquidity_usd": row.get("liquidity_usd"),
            "price_now": now,
            "shows": named,
            "order": order,
            "first_show": "" if tie else order[0],
            "tied_first": same_day if tie else [],
        })
    print(f"coingecko prices: {api.calls} calls this run, {len(board)} tokens on the board, "
          f"{len(bridged)} left out as bridged from another chain")
    board.sort(key=lambda t: (-len(t["shows"]), t["symbol"]))
    return board, charts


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
    parser.add_argument("--price", action="store_true",
                        help="price every matched Solana token from when it was named (needs the key)")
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

    if args.price:
        rows = json.loads(TOKENS.read_text())["tokens"]
        board, charts = price(rows, args.refresh)
        doc = {
            "built_at": now,
            "source": "Coingecko API: /onchain/networks/solana/tokens/{address}/ohlcv/day and /ohlcv/minute",
            "tokens": board,
        }
        BOARD.write_text(json.dumps(doc, indent=1) + "\n")
        CHARTS.write_text(json.dumps({"built_at": now, "charts": charts}, separators=(",", ":")) + "\n")
        print(f"wrote {BOARD.relative_to(ROOT)} and {CHARTS.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
