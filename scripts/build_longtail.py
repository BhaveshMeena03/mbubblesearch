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
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import coingecko, longtail, longtail_identity  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "longtail_candidates.json"
TOKENS = DATA / "longtail_tokens.json"
CACHE = DATA / ".longtail_cache"

RANK_PAGES = 4  # 250 a page, so the top 1,000


def load(name: str):
    with open(DATA / name) as f:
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
    CACHE.mkdir(parents=True, exist_ok=True)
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
        doc = {
            "built_at": now,
            "source": "Coingecko API: /coins/list and /coins/markets",
            "tokens": rows,
        }
        TOKENS.write_text(json.dumps(doc, indent=1) + "\n")
        print(f"wrote {TOKENS.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
