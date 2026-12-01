"""Line up every token named on air across the shows.

    .venv/bin/python scripts/build_longtail.py            # print the counts
    .venv/bin/python scripts/build_longtail.py --write    # and save the file

Reads the mention files already in data/. No network, no model calls.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import longtail  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "longtail_candidates.json"


def load(name: str):
    with open(DATA / name) as f:
        return json.load(f)


def build() -> list[dict]:
    per_show = {}
    for show, (mentions_file, dates_file) in longtail.SHOWS.items():
        dates = longtail.episode_dates(load(dates_file))
        per_show[show] = longtail.first_mentions(load(mentions_file)["assets"], dates)
    return longtail.line_up(per_show)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true", help="save data/longtail_candidates.json")
    args = parser.parse_args()

    tokens = build()
    by_shows: dict[int, int] = {}
    for token in tokens:
        by_shows[len(token["shows"])] = by_shows.get(len(token["shows"]), 0) + 1
    print(f"{len(tokens)} tokens named on air")
    for n in sorted(by_shows, reverse=True):
        print(f"  on {n} show{'s' if n > 1 else ''}: {by_shows[n]}")
    for token in tokens[:15]:
        firsts = ", ".join(f"{s} {token['shows'][s]['first']['date']}" for s in token["order"])
        print(f"  {token['symbol']:10} {token['mentions']:5} mentions | {firsts}")

    if args.write:
        doc = {"built_at": datetime.now(UTC).isoformat(timespec="seconds"), "tokens": tokens}
        OUT.write_text(json.dumps(doc, indent=1) + "\n")
        print(f"wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
