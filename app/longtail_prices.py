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


def mentions_after(moments: list[dict], dates: dict[str, dict], first_pool: str,
                   limit: int = 3) -> list[dict]:
    """The earliest mentions on or after the day the token first traded.

    The same ticker said before that day was about something else, the
    site before the coin or an older coin with the name. More than one is
    returned because the first can turn out not to be about the token.
    """
    born = first_pool[:10]
    found = []
    for m in moments:
        ep = dates.get(m.get("episode_id"))
        if ep is None or m.get("start_seconds") is None or ep["date"] < born:
            continue
        found.append(((ep["date"], float(m["start_seconds"])), m, ep))
    found.sort(key=lambda f: f[0])
    out = []
    for (day, seconds), m, ep in found[:limit]:
        out.append({
            "episode_id": m["episode_id"],
            "title": m.get("episode_title") or "",
            "date": day,
            "format": ep["format"],
            "start_seconds": seconds,
            "link": m.get("deep_link") or "",
            "kind": m.get("kind") or "",
            "note": m.get("note") or "",
        })
    return out


def first_after(moments: list[dict], dates: dict[str, dict], first_pool: str) -> dict | None:
    """The earliest mention on or after the day the token first traded."""
    found = mentions_after(moments, dates, first_pool, limit=1)
    return found[0] if found else None


def verdict_key(symbol: str, show: str, mention: dict) -> str:
    """How one mention is named in the hand-kept verdict file."""
    return f"{symbol}|{show}|{mention['episode_id']}|{int(mention['start_seconds'])}"


def first_kept(symbol: str, show: str, mentions: list[dict], verdicts: dict[str, dict]) -> dict | None:
    """The earliest mention a person read and kept. One nobody has read
    stops the search: a later mention cannot be called the first while an
    earlier one is still unread."""
    for mention in mentions:
        verdict = verdicts.get(verdict_key(symbol, show, mention))
        if verdict is None:
            return None
        if verdict.get("keep"):
            return mention
    return None


def passage(lines: list[dict], seconds: float, before: float = 60, after: float = 90) -> str:
    """What was said around a moment, each line with its time."""
    out = []
    for line in lines:
        t = float(line.get("t") or 0)
        if seconds - before <= t <= seconds + after:
            mark = ">>" if abs(t - seconds) < 0.5 else "  "
            out.append(f"{mark} [{int(t // 60)}:{int(t % 60):02d}] {line.get('text') or ''}")
    return "\n".join(out)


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
    """The highest daily close from the mention on.

    Closes, not highs: on a thin pool one stray trade prints a high a
    thousand times the real price.
    """
    start = day_start(datetime.fromtimestamp(when, UTC).date().isoformat())
    later = [c for c in days if c[0] >= start]
    if not later:
        return None
    top = max(later, key=lambda c: float(c[4]))
    return {"price": float(top[4]), "date": datetime.fromtimestamp(top[0], UTC).date().isoformat()}


def change(then: float | None, later: float | None) -> float | None:
    """Percent change, one decimal. None when either price is missing."""
    if not then or later is None:
        return None
    return round((later / then - 1) * 100, 1)


def outcome(price: float | None, when: float, days: list[list], now: float | None) -> dict:
    """What a token did after it was named at this price."""
    d7, d30 = after(days, when, 7), after(days, when, 30)
    peak = peak_since(days, when)
    if price and (peak is None or peak["price"] < price):
        # Named at the top: nothing after it closed higher, so the best it
        # did after being named is where it was named.
        peak = {"price": price, "date": datetime.fromtimestamp(when, UTC).date().isoformat()}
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


def watch_link(link: str, episode_id: str, seconds: float, links: dict[str, dict]) -> str:
    """The same moment on the X broadcast when the show went out on X."""
    pair = links.get(episode_id)
    if not pair or not pair.get("broadcast"):
        return link
    offset = offset_at(pair, seconds)
    if offset is None:
        return link
    return f"{pair['broadcast']}?t={max(0, int(round(seconds + offset)))}"


def chart(days: list[list], since: float, points: int = 160) -> list[list]:
    """Day closes from two weeks before it was first named to today,
    thinned to what a small chart can show."""
    kept = [[int(c[0]), float(f"{float(c[4]):.6g}")] for c in days if c[0] >= since - 14 * DAY]
    if len(kept) <= points:
        return kept
    step = (len(kept) - 1) / (points - 1)
    return [kept[round(i * step)] for i in range(points)]


def _median(values: list[float]) -> float | None:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else round((values[mid - 1] + values[mid]) / 2, 1)


def summary(tokens: list[dict]) -> dict:
    """The headline numbers, taken from each token's first mention."""
    firsts = [t["shows"][t["order"][0]] for t in tokens if t["order"]]
    priced = [m for m in firsts if m.get("now") is not None]
    return {
        "tokens": len(tokens),
        "mentions": sum(len(t["shows"]) for t in tokens),
        "priced": len(priced),
        "below": sum(1 for m in priced if m["now"] < 0),
        "median_now": _median([m["now"] for m in priced]),
        "median_peak": _median([m.get("peak") for m in firsts]),
        "median_d7": _median([m.get("d7") for m in firsts]),
        "median_d30": _median([m.get("d30") for m in firsts]),
    }


def by_show(tokens: list[dict], shows: list[str]) -> list[dict]:
    """Each show's own record: what its tokens did after it named them."""
    out = []
    for show in shows:
        mine = [t["shows"][show] for t in tokens if show in t["shows"]]
        priced = [m for m in mine if m.get("now") is not None]
        out.append({
            "show": show,
            "tokens": len(mine),
            "first": sum(1 for t in tokens if t.get("first_show") == show and len(t["shows"]) > 1),
            "median_d7": _median([m.get("d7") for m in mine]),
            "median_d30": _median([m.get("d30") for m in mine]),
            "median_peak": _median([m.get("peak") for m in mine]),
            "median_now": _median([m["now"] for m in priced]),
            "above": sum(1 for m in priced if m["now"] > 0),
            "priced": len(priced),
        })
    return out
