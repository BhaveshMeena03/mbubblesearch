"""Who was early: tokens named on air, lined up across the shows.

Built for the Long Tail hackathon (1 to 15 Dec 2026). The mention data is
older and lives in data/*assets.json. This file only reads it.
"""

from __future__ import annotations

import re

# show -> (mentions file, file with the episode dates)
SHOWS = {
    "podcast": ("assets.json", "episodes.json"),
    "mcg": ("mcg_assets.json", "mcg_index.json"),
    "threadguy": ("threadguy_assets.json", "threadguy_index.json"),
    "rasmr": ("rasmr_assets.json", "rasmr_index.json"),
}

# Only these classes can be a token with a price on chain.
TOKEN_CLASSES = {"crypto", "token"}

NOTE_CHARS = 240

_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,12}$")


def clean_symbol(raw: str | None) -> str:
    """'$wif ' -> 'WIF'. Empty when it does not look like a ticker."""
    s = (raw or "").strip().lstrip("$").upper()
    return s if _SYMBOL_RE.match(s) else ""


def episode_dates(rows: list[dict]) -> dict[str, dict]:
    """episode id -> {date, format}. Rows come from an index or episodes.json."""
    out: dict[str, dict] = {}
    for row in rows:
        eid = row.get("id") or row.get("episode_id")
        date = (row.get("published_at") or "")[:10]
        if not eid or len(date) != 10:
            continue
        out[eid] = {"date": date, "format": row.get("format") or ""}
    return out


def first_mentions(assets: list[dict], dates: dict[str, dict]) -> dict[str, dict]:
    """symbol -> mentions, episodes and the earliest moment on one show.

    A moment in an episode with no known date is skipped, because without a
    date it cannot be put in order against the other shows.
    """
    out: dict[str, dict] = {}
    for asset in assets:
        if asset.get("asset_class") not in TOKEN_CLASSES:
            continue
        symbol = clean_symbol(asset.get("symbol"))
        if not symbol:
            continue
        dated = []
        for m in asset.get("moments") or []:
            ep = dates.get(m.get("episode_id"))
            if ep is None or m.get("start_seconds") is None:
                continue
            dated.append((ep["date"], float(m["start_seconds"]), m, ep))
        if not dated:
            continue
        dated.sort(key=lambda d: (d[0], d[1]))
        date, seconds, m, ep = dated[0]
        row = out.setdefault(symbol, {"names": [], "mentions": 0, "episodes": set(), "first": None})
        name = (asset.get("name") or "").strip()
        if name and name not in row["names"]:
            row["names"].append(name)
        row["mentions"] += len(dated)
        row["episodes"].update(d[2]["episode_id"] for d in dated)
        first = {
            "episode_id": m["episode_id"],
            "title": m.get("episode_title") or "",
            "date": date,
            "format": ep["format"],
            "start_seconds": seconds,
            "link": m.get("deep_link") or "",
            "kind": m.get("kind") or "",
            "note": (m.get("note") or "")[:NOTE_CHARS],
        }
        if row["first"] is None or (date, seconds) < (row["first"]["date"], row["first"]["start_seconds"]):
            row["first"] = first
    for row in out.values():
        row["episodes"] = len(row["episodes"])
    return out


def line_up(per_show: dict[str, dict[str, dict]]) -> list[dict]:
    """One row per token: every show that named it, earliest show first."""
    tokens: dict[str, dict] = {}
    for show, rows in per_show.items():
        for symbol, row in rows.items():
            token = tokens.setdefault(symbol, {"symbol": symbol, "names": [], "shows": {}})
            for name in row["names"]:
                if name not in token["names"]:
                    token["names"].append(name)
            token["shows"][show] = {
                "mentions": row["mentions"],
                "episodes": row["episodes"],
                "names": list(row["names"]),
                "first": row["first"],
            }
    out = []
    for token in tokens.values():
        shows = token["shows"]
        order = sorted(shows, key=lambda s: (shows[s]["first"]["date"], s))
        first_date = shows[order[0]]["first"]["date"]
        # Dates only so far. Two shows on the same day stay a tie until each
        # stream's start time is known, seconds into two streams do not compare.
        same_day = [s for s in order if shows[s]["first"]["date"] == first_date]
        token["order"] = order
        token["first_show"] = order[0] if len(same_day) == 1 else ""
        token["tied_first"] = same_day if len(same_day) > 1 else []
        token["first_date"] = first_date
        token["mentions"] = sum(s["mentions"] for s in token["shows"].values())
        out.append(token)
    out.sort(key=lambda t: (-len(t["shows"]), -t["mentions"], t["symbol"]))
    return out
