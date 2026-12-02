"""When a ticker was said, and what the token cost then and after.

A stream that also went out on X has a start time: the post that carried
the broadcast was created the second it went live. With that a line can be
priced to the minute. Everything else only has the day it was uploaded and
is priced at that day's close, and says so.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

DAY = 86400

# X post ids count milliseconds from this moment.
SNOWFLAKE_EPOCH_MS = 1288834974657


def post_time(post_id: str | int) -> float:
    """When an X post was created, in seconds since 1970."""
    return ((int(post_id) >> 22) + SNOWFLAKE_EPOCH_MS) / 1000


def offset_at(link: dict, seconds: float) -> float | None:
    """X second minus YouTube second at this point of a paired stream.

    A stream measured in stretches has a gap between them where the two
    clocks were never compared. None there.
    """
    sections = link.get("sections")
    if not sections:
        return float(link.get("offset") or 0)
    for part in sections:
        end = part.get("to")
        if seconds >= part["from"] and (end is None or seconds <= end):
            return float(part["offset"])
    return None


def said_at(episode_id: str, seconds: float, links: dict[str, dict]) -> float | None:
    """The moment a line was said, or None when only its day is known."""
    if episode_id.startswith("x-") and episode_id[2:].isdigit():
        # recorded off X: the id is the post, the seconds are X seconds
        return post_time(episode_id[2:]) + seconds
    link = links.get(episode_id)
    if not link or not link.get("post"):
        return None
    offset = offset_at(link, seconds)
    if offset is None:
        return None
    return post_time(link["post"]) + seconds + offset


def first_after(moments: list[dict], dates: dict[str, dict], first_pool: str) -> dict | None:
    """The earliest mention on or after the day the token first traded.

    The same ticker said before that day was about something else, the
    site before the coin or an older coin with the name.
    """
    born = first_pool[:10]
    best = None
    for m in moments:
        ep = dates.get(m.get("episode_id"))
        if ep is None or m.get("start_seconds") is None or ep["date"] < born:
            continue
        key = (ep["date"], float(m["start_seconds"]))
        if best is None or key < best[0]:
            best = (key, m, ep)
    if best is None:
        return None
    (day, seconds), m, ep = best
    return {
        "episode_id": m["episode_id"],
        "title": m.get("episode_title") or "",
        "date": day,
        "format": ep["format"],
        "start_seconds": seconds,
        "link": m.get("deep_link") or "",
        "kind": m.get("kind") or "",
        "note": m.get("note") or "",
    }


def day_start(day: str) -> int:
    return int(datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=UTC).timestamp())


def candle_at(candles: list[list], when: float) -> list | None:
    """The last candle that opened at or before this moment."""
    best = None
    for c in candles:
        if c[0] <= when and (best is None or c[0] > best[0]):
            best = c
    return best


def close_on(days: list[list], day: str) -> float | None:
    """That day's closing price. None when the token had no trades that day."""
    start = day_start(day)
    for c in days:
        if c[0] == start:
            return float(c[4])
    return None


def after(days: list[list], when: float, n: int) -> float | None:
    """The close n days later. None when that day has not happened yet or
    the token did not trade on it or in the week before it."""
    target = day_start(datetime.fromtimestamp(when, UTC).date().isoformat()) + n * DAY
    last = max((c[0] for c in days), default=0)
    if target > last:
        return None
    c = candle_at(days, target)
    if c is None or target - c[0] > 7 * DAY:
        return None
    return float(c[4])


def peak_since(days: list[list], when: float) -> dict | None:
    """The highest price on any day from the mention on."""
    start = day_start(datetime.fromtimestamp(when, UTC).date().isoformat())
    later = [c for c in days if c[0] >= start]
    if not later:
        return None
    top = max(later, key=lambda c: float(c[2]))
    return {"price": float(top[2]), "date": datetime.fromtimestamp(top[0], UTC).date().isoformat()}


def change(then: float | None, later: float | None) -> float | None:
    """Percent change, one decimal. None when either price is missing."""
    if not then or later is None:
        return None
    return round((later / then - 1) * 100, 1)


def outcome(price: float | None, when: float, days: list[list], now: float | None) -> dict:
    """What a token did after it was named at this price."""
    d7, d30 = after(days, when, 7), after(days, when, 30)
    peak = peak_since(days, when)
    return {
        "price": price,
        "d7": change(price, d7),
        "d30": change(price, d30),
        "now": change(price, now),
        "peak": change(price, peak["price"]) if peak else None,
        "peak_date": peak["date"] if peak else None,
    }


def day_end(day: str) -> int:
    """The last second of a day, for asking for the candle that covers it."""
    return day_start((date.fromisoformat(day) + timedelta(days=1)).isoformat()) - 1
