"""Who said it first: the earliest recording of each show that names a
coin, a company or a subject.

    .venv/bin/python scripts/build_first.py --unread   what still has to be read
    .venv/bin/python scripts/build_first.py            write data/first_said.json
    .venv/bin/python scripts/build_first.py --offline  the same, with no prices asked for
    .venv/bin/python scripts/build_first.py --find     find where each recording first says it

A search finds the passages closest to a question, and the earliest of
those is not the earliest there is. So this reads every word of all six
archives, off the transcripts on this Mac, and takes the first recording
by date that says the name.

What is looked for is in data/first_subjects.json: a name, how the
transcripts spell it, and what people type. A name that is also a word
("near", "gold") is not in there, because the first time somebody said
the word is not the first time somebody said the coin.

Nothing ships unread. "Avalanche" was first an avalanche of political
support and "Jupiter" the planet, so every row is looked at once by a
person and written down in data/first_verdicts.json: `read` is the
recording that was right, `rejected` the ones that were not and why. A
row nobody has read is left out and named by --unread.

A passage covers minutes, and the page promises the second. It comes off
the transcript's own lines where those are kept, and off YouTube's
captions, asked for one video at a time, where they are not.
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
import functools
import gzip
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import call_prices, first_said, local_cache  # noqa: E402

DATA = ROOT / "data"
SUBJECTS = DATA / "first_subjects.json"
VERDICTS = DATA / "first_verdicts.json"
MENTIONS = DATA / "first_mentions.json"
CALLS = (DATA / "calls.json", DATA / "threadguy_calls.json")
OUT = DATA / "first_said.json"
# What each show said about each token, one moment at a time.
REPORTS = tuple(DATA / f"{name}.json" for name in
                ("assets", "mcg_assets", "threadguy_assets", "rasmr_assets"))
LATEST = 10
# How far from a report's second the name may be said, in seconds.
BEFORE, AFTER = 40.0, 60.0
CAPTIONS = DATA / ".captions_cache"        # gitignored
SCANNED = DATA / ".first_scan.json"      # gitignored; the last scan, for a rerun

# Indexed from YouTube: the listing here, the words in the window cache.
SHELVES = {"mcg": "mcg_index.json", "threadguy": "threadguy_index.json",
           "rasmr": "rasmr_index.json"}
# Whole transcripts in the repo, with a time on every line.
WHOLE = {"podcast": "episodes.json.gz", "elon": "elon_episodes.json.gz",
         "tradfi": "tradfi_episodes.json.gz"}
WORKERS = 5


def _json(path: Path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def recordings() -> list[dict]:
    """Every dated recording: which show, when, what it is called. A guest
    spot of Ansem's on somebody else's show is its own show here."""
    found = []
    for show, name in SHELVES.items():
        for row in _json(DATA / name):
            found.append({"show": show, "id": row["id"], "title": row.get("title") or "",
                          "date": str(row.get("published_at") or "")[:10], "on": ""})
    for show, name in WHOLE.items():
        for row in _json(DATA / name):
            guest = show == "podcast" and row.get("show")
            found.append({"show": "ansem" if guest else show, "id": row["episode_id"],
                          "title": row.get("title") or "",
                          "date": str(row.get("published_at") or "")[:10],
                          "on": row.get("show") or row.get("channel") or row.get("subject") or ""})
    return [r for r in found if len(r["date"]) == 10]


def words(show: str, episode_id: str, whole: dict[str, str]) -> str:
    if episode_id in whole:
        return whole[episode_id]
    return "\n".join(w["text"] for w in local_cache.load_windows(show, episode_id))


def scan(part: int) -> list[tuple]:
    """(slug, show, date, id) for every recording in one slice that names
    a subject."""
    subjects = [(s["slug"], re.compile(s["said"], re.I)) for s in _json(SUBJECTS)]
    whole = {row["episode_id"]: "\n".join(s["text"] for s in row["segments"])
             for name in WHOLE.values() for row in _json(DATA / name)}
    out = []
    for row in recordings()[part::WORKERS]:
        # A name can be split over two lines of a transcript.
        text = words(row["show"], row["id"], whole).replace("\n", " ")
        out += [(slug, row["show"], row["date"], row["id"])
                for slug, said in subjects if said.search(text)]
    return out


def scan_all() -> list[tuple]:
    """Every slice at once. Kept until a transcript or a pattern changes:
    reading the rows takes several runs."""
    patterns = [(s["slug"], s["said"]) for s in _json(SUBJECTS)]
    seen = hashlib.sha256(json.dumps(patterns).encode())
    files = [DATA / n for n in (*SHELVES.values(), *WHOLE.values())]
    files += [p for show in SHELVES for p in sorted((local_cache.WINDOWS / show).glob("*.gz"))]
    for path in files:
        stat = path.stat()
        seen.update(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    key = seen.hexdigest()
    if SCANNED.exists():
        kept = _json(SCANNED)
        if kept["key"] == key:
            return [tuple(r) for r in kept["rows"]]
    with ProcessPoolExecutor(WORKERS) as pool:
        rows = [r for part in pool.map(scan, range(WORKERS)) for r in part]
    SCANNED.write_text(json.dumps({"key": key, "rows": rows}))
    return rows


@functools.cache
def captions(video_id: str) -> list[dict]:
    """A video's English captions as [{t, text}], or [] when it has none.
    One at a time with a pause: the ingest asks the same place. Kept, so
    a second run asks for nothing."""
    kept = CAPTIONS / f"{video_id}.json.gz"
    if kept.exists():
        return _json(kept)
    from fetch_episodes import YTDLP

    from app.captions import parse_vtt
    for wait in (2, 15):                        # one more try: a miss is often passing
        time.sleep(wait)
        with tempfile.TemporaryDirectory() as work:
            subprocess.run([YTDLP, "-q", "--no-warnings", "--skip-download", "--write-auto-subs",
                            "--write-subs", "--sub-langs", "en-orig,en", "--sub-format", "vtt",
                            "-o", f"{work}/%(id)s.%(ext)s",
                            f"https://www.youtube.com/watch?v={video_id}"],
                           capture_output=True, text=True, timeout=120, check=False)
            tracks = sorted(Path(work).glob("*.vtt"),
                            key=lambda p: (".en-orig." not in p.name, p.name))
            lines = parse_vtt(tracks[0].read_text(encoding="utf-8")) if tracks else []
        if lines:
            break
    if lines:
        CAPTIONS.mkdir(exist_ok=True)
        kept.write_bytes(gzip.compress(json.dumps(lines).encode()))
    return lines


@functools.cache
def in_order(show: str, episode_id: str, seconds: float) -> list[tuple[float, str]]:
    """A recording's passages from start to end, each with the second it
    starts at. The cached ones are in no order and carry no time, but a
    passage's id is the hash of the second it starts at, so the second can
    be found by trying them all."""
    windows = local_cache.load_windows(show, episode_id)
    want, got = {w["id"] for w in windows}, {}
    base = hashlib.sha256(f"{episode_id}:".encode())
    for n in range(int((seconds or 12 * 3600) * 100) + 1):
        at = round(n / 100, 2)
        for form in (str(at), str(n // 100)) if n % 100 == 0 else (str(at),):
            tried = base.copy()
            tried.update(form.encode())
            ident = tried.hexdigest()[:32]
            if ident in want:
                got[ident] = at
        if len(got) == len(want):
            break
    placed = sorted((got[w["id"]], w["text"]) for w in windows if w["id"] in got)
    out: list[tuple[float, str]] = []
    before: list[str] = []
    for at, text in placed:
        # Each opens with the last line or two of the one before it.
        rows = text.split("\n")
        same = next((n for n in range(min(4, len(before), len(rows)), 0, -1)
                     if before[-n:] == rows[:n]), 0)
        before = rows
        if rows[same:]:
            out.append((at, "\n".join(rows[same:])))
    return out


def mention(said: str, episode_id: str, lines: list[dict] | None,
            passages: list[tuple[float, str]], after: float) -> dict | None:
    """The first time a recording names a subject: the second and the words
    around it. `after` skips what was read and is about something else.

    With the transcript's own lines the second is the line's. Without them
    the words come from the passages and the second from YouTube's captions,
    looked for only in the stretch the passage covers: the same question
    read out twice was placed seven minutes late.
    """
    lines = sorted(lines or [], key=lambda x: float(x["t"]))
    pieces = [(float(x["t"]), x["text"]) for x in lines] or passages
    heard = [] if lines else captions(episode_id)
    if not lines and not heard:
        return None
    starts, at = [], 0
    for _, piece in pieces:
        starts.append(at)
        at += len(piece) + 1
    text = "\n".join(piece for _, piece in pieces)
    for found in re.finditer(said, text.replace("\n", " "), re.I):
        quote = first_said.excerpt(text, *found.span())
        i = bisect.bisect_right(starts, found.start()) - 1
        t = pieces[i][0]
        if not lines:
            until = pieces[i + 1][0] if i + 1 < len(pieces) else t + 600
            t = first_said.second_of(quote, said, [
                x for x in heard if t - 20 <= float(x["t"]) <= until + 40])
        if t is not None and t > after:
            return {"t": round(t, 2), "quote": quote, "from": "lines" if lines else "captions"}
    return None


def find_them(found: dict, subjects: list[dict], verdicts: dict) -> int:
    """Write down the first mention in every earliest recording that has
    none written yet."""
    whole = {row["episode_id"]: row["segments"] for name in WHOLE.values()
             for row in _json(DATA / name)}
    runs = {r["id"]: r.get("seconds") for name in SHELVES.values() for r in _json(DATA / name)}
    known = _json(MENTIONS) if MENTIONS.exists() else {}
    after = verdicts.get("after", {})
    lost = 0
    rows = [(s, show, row["id"], whole.get(row["id"]) or local_cache.load_lines(show, row["id"]))
            for s in subjects for show, row in found.get(s["slug"], {}).items()]
    # The ones with lines of their own first: they take no time at all.
    for s, show, ident, lines in sorted(rows, key=lambda r: not r[3]):
        key, passages = f"{s['slug']}|{ident}", []
        skip = float(after.get(key, -1))
        if key in known and known[key]["t"] > skip:
            continue
        if not lines:
            passages = in_order(show, ident, float(runs.get(ident) or 0))
        made = mention(s["said"], ident, lines, passages, skip)
        if made is None:
            lost += 1
            print(f"  no first mention found for {key}", flush=True)
            continue
        known[key] = made
        MENTIONS.write_text(json.dumps(known, indent=0, sort_keys=True, ensure_ascii=False) + "\n")
    print(f"{len(known)} written down, {lost} not found")
    return 0


def read_as(ident: str, said: dict) -> str:
    """What a verdict is about: these words at this second. When either
    changes, somebody has to read it again."""
    return f"{ident}@{int(said['t'])}"


def rejected(verdicts: dict, slug: str, show: str, episode_id: str) -> bool:
    no = verdicts.get("rejected", {}).get(slug, {})
    return episode_id in no or f"show:{show}" in no


def earliest(rows: list[tuple], verdicts: dict) -> dict[str, dict[str, dict]]:
    """slug -> show -> its earliest recording that was not turned down,
    and how many recordings name it."""
    out: dict[str, dict[str, dict]] = {}
    for slug, show, day, ident in sorted(rows, key=lambda r: (r[2], r[3])):
        if rejected(verdicts, slug, show, ident):
            continue
        kept = out.setdefault(slug, {}).setdefault(
            show, {"id": ident, "date": day, "recordings": 0})
        kept["recordings"] += 1
    return out


def sound_from(bars: list) -> date | None:
    """The day a listing's history can be trusted from: the last one it
    closed more than eight times away from the day before, if any did.
    Celestia's ticker opened as another coin, at $0.006 in January 2025."""
    closes = [(start, closed) for start, _, closed in bars if closed]
    broken = [b[0].date() for a, b in zip(closes, closes[1:], strict=False)
              if not 1 / 8 <= b[1] / a[1] <= 8]
    return broken[-1] if broken else None


async def prices(rows: list[dict], before: dict, offline: bool) -> dict[str, dict]:
    """listing -> {day: close, "last": [price, day]} for the days wanted."""
    wanted: dict[str, set[str]] = {}
    names: dict[str, str] = {}
    for row in rows:
        if row.get("listing"):
            names[row["listing"]] = row["answers_to"]
            wanted.setdefault(row["listing"], set()).update(s["date"] for s in row["shows"])
    out: dict[str, dict] = {k: dict(before.get(k) or {}) for k in wanted}
    if offline:
        return out
    today = datetime.now(UTC).date()
    gate = asyncio.Semaphore(3)

    async def one(listing: str, days: set[str], client: httpx.AsyncClient) -> None:
        async with gate:
            first = date.fromisoformat(min(days)) - timedelta(days=6)
            for attempt in range(4):
                try:
                    meta, bars = await call_prices.chart(listing, first, today, client=client)
                    break
                except Exception as exc:                        # noqa: BLE001
                    if attempt == 3:
                        print(f"  no prices for {listing}: {type(exc).__name__}")
                        return
                    await asyncio.sleep(3 * (attempt + 1))
            if not call_prices.is_listing(meta, listing, names[listing]):
                print(f"  {listing} answered as {meta.get('longName') or meta.get('shortName')!r}")
                out[listing] = {}
                return
            got, sound = {}, sound_from(bars)
            for day in days:
                close = first_said.close_that_day(bars, day)
                if close and sound and date.fromisoformat(day) < sound:
                    print(f"  {listing} is not one coin before {sound}: no price for {day}")
                elif close:
                    got[day] = close
            last = call_prices.latest(bars)
            if last:
                got["last"] = [last[0], last[1].date().isoformat()]
            out[listing] = got

    async with httpx.AsyncClient(timeout=20.0) as client:
        await asyncio.gather(*(one(k, v, client) for k, v in wanted.items()))
    return out


def heard_at(said: str, lines: list[dict], t: float) -> float | None:
    """The second the name is said at, by the line nearest to `t`."""
    near = [float(x["t"]) for x in lines
            if -BEFORE <= float(x["t"]) - t <= AFTER and re.search(said, x["text"], re.I)]
    return min(near, key=lambda at: abs(at - t)) if near else None


def latest(subjects: list[dict], about: dict[str, dict], lines_of) -> dict[str, list[dict]]:
    """slug -> the newest recordings that talked about it, one moment out
    of each, off the token reports the dashboards serve.

    The reports are a model's work, and a symbol is not enough: META is
    MetaDAO's here and Meta's there. So they only say where to look. A
    moment is kept when the transcript says the name at that second, and
    what is shown is the transcript's own words from that line.
    """
    assets = [a for path in REPORTS for a in _json(path)["assets"]]
    out: dict[str, list[dict]] = {}
    for s in subjects:
        names = {s["name"].lower(), *map(str.lower, s["also"])}
        moments: dict[str, list[dict]] = {}
        for asset in assets:
            name = str(asset.get("name") or "")
            if name.lower() in names or re.fullmatch(s["said"], name, re.I):
                for m in asset["moments"]:
                    if m["episode_id"] in about:
                        moments.setdefault(m["episode_id"], []).append(m)
        rows: list[dict] = []
        for ident in sorted(moments, key=lambda i: (about[i]["date"], i), reverse=True):
            if len(rows) == LATEST:
                break
            row = about[ident]
            # The most said about it in that recording, then the soonest.
            for m in sorted(moments[ident],
                            key=lambda m: (m.get("kind") != "analysis", float(m["start_seconds"]))):
                lines = lines_of(row["show"], ident)
                t = heard_at(s["said"], lines, float(m["start_seconds"]))
                if t is None:
                    continue
                said = mention(s["said"], ident, [x for x in lines if t - 60 <= float(x["t"])
                                                  <= t + 60], [], t - 0.01)
                if said is None:
                    continue
                named = re.search(s["said"], said["quote"], re.I)
                rows.append({"show": row["show"], "on": row["on"], "id": ident,
                             "title": row["title"], "date": row["date"], "t": said["t"],
                             "quote": said["quote"], "mark": list(named.span()) if named else None})
                break
        if rows:
            out[s["slug"]] = rows
    return out


def calls_on(symbol: str) -> list[dict]:
    """What the hosts said to do with it, on the record, oldest first."""
    if not symbol:
        return []
    rows = [c for path in CALLS for c in _json(path)["calls"] if c["symbol"] == symbol]
    return [{k: c.get(k) for k in ("date", "speaker", "stance", "kind", "quote", "link",
                                   "timestamp", "price_then", "episode_id", "source")}
            for c in sorted(rows, key=lambda c: (c["date"], c["id"]))]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--unread", action="store_true", help="print what nobody has read yet")
    ap.add_argument("--accept", action="store_true",
                    help="with --unread: write down that everything printed was read and is right")
    ap.add_argument("--find", action="store_true",
                    help="find where each earliest recording first says it")
    ap.add_argument("--offline", action="store_true", help="ask for no prices")
    args = ap.parse_args()

    subjects, verdicts = _json(SUBJECTS), _json(VERDICTS)
    found, read = earliest(scan_all(), verdicts), verdicts.setdefault("read", {})

    if args.find:
        return find_them(found, subjects, verdicts)

    known = _json(MENTIONS) if MENTIONS.exists() else {}
    if args.unread:
        for s in subjects:
            for show, row in sorted(found.get(s["slug"], {}).items(), key=lambda kv: kv[1]["date"]):
                said = known.get(f"{s['slug']}|{row['id']}")
                if not said or read.get(s["slug"], {}).get(show) == read_as(row["id"], said):
                    continue
                print(f"{s['slug']} | {show} {row['date']} {row['id']} {int(said['t'])} | {said['quote']}")
                if args.accept:
                    read.setdefault(s["slug"], {})[show] = read_as(row["id"], said)
        if args.accept:
            VERDICTS.write_text(json.dumps(verdicts, indent=1, ensure_ascii=False) + "\n")
        return 0

    about = {r["id"]: r for r in recordings()}
    before = _json(OUT) if OUT.exists() else {}
    shipped = {s["slug"]: s for s in before.get("subjects") or []}
    begins: dict[str, str] = {}
    for r in about.values():
        begins[r["show"]] = min(begins.get(r["show"], "9999"), r["date"])

    whole = {row["episode_id"]: row["segments"] for name in WHOLE.values()
             for row in _json(DATA / name)}

    @functools.cache
    def lines_of(show: str, ident: str) -> list[dict]:
        return whole.get(ident) or local_cache.load_lines(show, ident) or []

    newest = latest(subjects, about, lines_of)
    spoken = verdicts.get("by", {})
    out, left = [], []
    for s in subjects:
        shows, unread = [], {}
        for show, row in found.get(s["slug"], {}).items():
            said = known.get(f"{s['slug']}|{row['id']}")
            if not said or read.get(s["slug"], {}).get(show) != read_as(row["id"], said):
                unread[show] = row["date"]
                left.append(f"{s['slug']}|{show}|{row['id']}")
                continue
            info = about[row["id"]]
            named = re.search(s["said"], said["quote"], re.I)
            shows.append({"show": show, "on": info["on"], "id": row["id"], "title": info["title"],
                          "date": row["date"], "t": said["t"],
                          "quote": said["quote"], "mark": list(named.span()) if named else None,
                          "recordings": row["recordings"],
                          # Who is seen saying it, where somebody checked the
                          # video. Tied to the second, like a read row.
                          "by": spoken.get(f"{s['slug']}|{read_as(row['id'], said)}", "")})
        # A row nobody has read may be the first of them all, and the
        # second one must not be printed in its place. The page keeps what
        # it said until somebody reads the new one.
        if not shows or (unread and min(unread.values()) <= min(r["date"] for r in shows)):
            if s["slug"] in shipped:
                out.append({**shipped[s["slug"]], "latest": newest.get(s["slug"], []),
                            "answers_to": s.get("answers_to") or s["name"]})
            print(f"  READ THIS ONE, it may be the first: {s['slug']}")
            continue
        shows.sort(key=lambda r: (r["date"], r["show"]))
        out.append({"slug": s["slug"], "name": s["name"], "in_text": s.get("in_text") or s["name"],
                    "symbol": s["symbol"], "kind": s["kind"],
                    "also": s["also"], "listing": s["listing"],
                    "answers_to": s.get("answers_to") or s["name"],
                    "shows": shows, "unread": sorted(unread), "calls": calls_on(s["symbol"]),
                    "latest": newest.get(s["slug"], [])})
    priced = await prices(out, before.get("prices") or {}, args.offline)
    for row in out:
        closes = priced.get(row["listing"]) or {}
        for show in row["shows"]:
            show["price"] = closes.get(show["date"])
        row["last"] = closes.get("last")
        row.pop("answers_to")
    body = {"built_at": datetime.now(UTC).date().isoformat(), "begins": begins,
            "through": max(r["date"] for r in about.values()),
            "recordings": len(about), "subjects": out,
            "prices": priced}
    OUT.write_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(f"{len(out)} of {len(subjects)} subjects, "
          f"{sum(len(r['shows']) for r in out)} first mentions")
    for row in left:
        print(f"  left out, unread or with no time: {row}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
