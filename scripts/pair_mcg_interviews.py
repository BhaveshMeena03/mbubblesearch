"""Where each MCG interview sits in the YouTube video of its show.

    .venv/bin/python scripts/pair_mcg_interviews.py
    .venv/bin/python scripts/pair_mcg_interviews.py --all

MCG's API times every line on the clock of its own recording, and the
video on YouTube can start later, lose a stretch, or run at a slightly
different speed: on 9 Sep 2026 the two drift two minutes apart over an
hour. So the second is not worked out from a start time. It is measured,
by finding the same six words in MCG's transcript and in YouTube's own
captions, which time every word, and writing down how far apart they are.

Writes data/mcg_interview_clock.json, {"episode/project": {"video", "at"}},
where "at" is [[their second, seconds to add], ...]: one entry when the
clocks run together, more where they do not. It holds no words, names or
start times from MCG. app/mcg_interviews.py reads it, and an interview
that is not in it links to MCG's own page instead.

Only interviews not paired yet are looked at, unless --all.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import local_cache, mcg_interviews  # noqa: E402
from app.config import get_settings  # noqa: E402

OUT = ROOT / "data" / "mcg_interview_clock.json"
SHELF = ROOT / "data" / "mcg_index.json"
CAPTIONS = ROOT / "data" / ".captions_cache" / "mcg_words"

RUN = 6            # words in a row that have to be the same
ENOUGH = 8         # matches needed before an interview is paired
CLOSE = 1.5        # seconds a straight line may be off before it bends


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def caption_words(raw: dict) -> list[tuple[str, float]]:
    """(word, second) from YouTube's json3 captions."""
    out = []
    for event in raw.get("events") or []:
        for seg in event.get("segs") or []:
            at = (event.get("tStartMs", 0) + seg.get("tOffsetMs", 0)) / 1000
            out += [(w, at) for w in words(seg.get("utf8", ""))]
    return out


def line_words(lines: list[dict]) -> list[tuple[str, float]]:
    """The same from our own transcript, where only a line's start is
    known: the words are spread over the line."""
    out = []
    for i, line in enumerate(lines):
        said = words(line["text"])
        end = lines[i + 1]["t"] if i + 1 < len(lines) else line["t"] + 4
        long = min(max(end - line["t"], .5), len(said) * .45 + .5)
        out += [(w, line["t"] + long * j / len(said)) for j, w in enumerate(said)]
    return out


def matches(lines: list[dict], video: list[tuple[str, float]]) -> list[tuple[float, float]]:
    """[(their second, seconds to add)] wherever the opening words of one of
    their lines are found once, and only once, in the video."""
    seen = collections.defaultdict(list)
    for i in range(len(video) - RUN + 1):
        seen[tuple(w for w, _ in video[i:i + RUN])].append(video[i][1])
    opens = collections.Counter(tuple(words(x["text"])[:RUN]) for x in lines)
    out = []
    for line in lines:
        run = tuple(words(line["text"])[:RUN])
        if len(run) == RUN and opens[run] == 1 and len(seen.get(run, ())) == 1:
            theirs = line["t0_ms"] / 1000
            out.append((theirs, seen[run][0] - theirs))
    return sorted(out)


def steady(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Without the strays: a phrase said twice, once on each side."""
    out = []
    for i, (at, off) in enumerate(points):
        near = [o for _, o in points[max(0, i - 4):i + 5]]
        if abs(off - statistics.median(near)) <= 3:
            out.append((at, off))
    return out


def bend(points: list[tuple[float, float]]) -> list[list[float]]:
    """The fewest points a line through can stay within CLOSE of them all."""
    offs = [o for _, o in points]
    middle = statistics.median(offs)
    if sum(abs(o - middle) <= CLOSE for o in offs) >= .97 * len(offs):
        return [[0, round(middle, 1)]]

    def split(lo: int, hi: int) -> list[int]:
        (a, x), (b, y) = points[lo], points[hi]
        worst, at = CLOSE, None
        for i in range(lo + 1, hi):
            t, off = points[i]
            gap = abs(off - (x + (y - x) * (t - a) / ((b - a) or 1)))
            if gap > worst:
                worst, at = gap, i
        return [] if at is None else split(lo, at) + [at] + split(at, hi)

    keep = [0, *split(0, len(points) - 1), len(points) - 1]
    return [[round(points[i][0], 1), round(points[i][1], 1)] for i in keep]


def captions(video: str) -> list[tuple[str, float]]:
    """YouTube's captions for one video, fetched once and kept."""
    kept = CAPTIONS / f"{video}.json3"
    if not kept.exists():
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(
                [sys.executable, "-m", "yt_dlp", "-q", "--no-warnings",
                 "--skip-download", "--write-auto-subs", "--sub-langs",
                 "en-orig,en", "--sub-format", "json3", "-o", f"{tmp}/%(id)s",
                 f"https://www.youtube.com/watch?v={video}"],
                capture_output=True, timeout=120, check=False)
            got = sorted(Path(tmp).glob("*.json3"),
                         key=lambda p: "en-orig" not in p.name)
            if not got:
                return []
            CAPTIONS.mkdir(parents=True, exist_ok=True)
            kept.write_bytes(got[0].read_bytes())
    return caption_words(json.loads(kept.read_text()))


def pair(interview: dict, shelf: list[dict]) -> dict | None:
    """The video of that day the interview is in, and the clock between.

    The show itself first. The channel also cuts interviews out as videos of
    their own, and one of those is only looked at when the show has none of
    it, so a question never opens a cut that stops halfway."""
    that_day = [x for x in shelf if x["published_at"] == interview["episode_date"]]
    for form in ("stream", "interview"):
        best: tuple[str, list] = ("", [])
        for row in that_day:
            if row.get("format") != form:
                continue
            ours = local_cache.load_lines("mcg", row["id"])
            spoken = (line_words(ours) if ours and form == "interview"
                      else captions(row["id"]) or line_words(ours or []))
            found = steady(matches(interview["lines"], spoken))
            if len(found) > len(best[1]):
                best = (row["id"], found)
        if len(best[1]) >= ENOUGH:
            return {"video": best[0], "at": bend(best[1])}
    return None


def main() -> None:
    args = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    args.add_argument("--all", action="store_true", help="pair every one again")
    args = args.parse_args()

    if not get_settings().mcg_api_key:
        print("no MCG_API_KEY, nothing to pair")
        return
    done = {} if args.all or not OUT.exists() else json.loads(OUT.read_text())
    shelf = json.loads(SHELF.read_text())
    fresh = 0
    for interview in mcg_interviews.fetch_all(skip=set(done)):
        key = f"{interview['episode_slug']}/{interview['project_slug']}"
        found = pair(interview, shelf)
        if found is None:
            print(f"  {key}: no video of that day has it, left on MCG's page")
            continue
        done[key] = found
        fresh += 1
        print(f"  {key}: {found['video']}, {len(found['at'])} point(s)")
    if fresh:
        OUT.write_text(json.dumps(dict(sorted(done.items())), indent=1) + "\n")
    print(f"{fresh} paired, {len(done)} in all")


if __name__ == "__main__":
    main()
