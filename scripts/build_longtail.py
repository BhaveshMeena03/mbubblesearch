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

from app import coingecko, longtail, longtail_identity, longtail_onchain  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "longtail_candidates.json"
TOKENS = DATA / "longtail_tokens.json"
CACHE = DATA / ".longtail_cache"

RANK_PAGES = 4  # 250 a page, so the top 1,000
REFINE = 6       # candidates per ticker whose own pool list is read
PACE = 0.15      # seconds between calls, well under the plan's limit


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


if __name__ == "__main__":
    main()
