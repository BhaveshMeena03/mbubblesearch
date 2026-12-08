"""The same second of an MCG Live show, on X.

MCG streams its daily show to YouTube and to X at once. The archive is
built from the YouTube copy, so every citation into it is a YouTube link,
and a YouTube link in a reply on X sends the reader to another site. The
X broadcast plays where the reader already is and opens at the second in
the link, the way Market Bubble's citations do.

It is one recording sent to two places, not two cuts of a show: measured
on the 7 October stream at 40 minutes and again at three and a half
hours, the same words sat 1.7 and 1.6 seconds earlier on X's clock than
on YouTube's, and all 484 shared eight-word runs agreed within five
seconds. So nothing is transcribed twice and nothing is indexed twice. A
show needs one fact, which broadcast it is, and one number, how far apart
the clocks are.

data/mcg_broadcast_links.json holds both, written by
scripts/pair_mcg_broadcasts.py, which measures the gap for each show
rather than assuming it. A show that is not in the file keeps its YouTube
link, which also opens at the second.

Not every show keeps one gap. On 26 October the clocks were 1.5 seconds
apart for two hours and twenty minutes and 20 after, and 21 and 23
October jumped too. Such a show is stored as "sections": stretches of
YouTube time, from and to in seconds (to is null for the last), each
with its own offset. A second in none of them is in the minutes where
the clocks moved, and keeps its YouTube link.

rasmr goes live on both at once as well, and his pairs are in
data/rasmr_broadcast_links.json: the same shape, measured the same way by
scripts/pair_rasmr_broadcasts.py, with the same rule that X's second is
YouTube's plus the offset. A video id belongs to one channel, so the
files are read as one table.

And each streamer's own archive (STREAMERS in app/main.py), whose pairs
are data/<slug>_broadcast_links.json in the same shape. CryptoZachLA's,
measured 9 Dec 2026 by matching the two transcripts, is the first.
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

_PATH = Path(__file__).resolve().parent.parent / "data" / "mcg_broadcast_links.json"
_RASMR_PATH = Path(__file__).resolve().parent.parent / "data" / "rasmr_broadcast_links.json"
_STREAMER_PATHS = (Path(__file__).resolve().parent.parent / "data" / "zach_broadcast_links.json",)

_YOUTUBE = re.compile(
    r"(?:youtube\.com/watch\?(?:[^ ]*&)?v=|youtu\.be/)([A-Za-z0-9_-]{11})")
_SECONDS = re.compile(r"[?&]t=(\d+)s?\b")


def _read(path: Path) -> dict[str, dict]:
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except Exception:  # noqa: BLE001
        # A reply that links YouTube is the reply this account has always
        # sent. Better that than no reply.
        logger.warning("could not read %s", path.name)
        return {}


@lru_cache(maxsize=1)
def _pairs() -> dict[str, dict]:
    # Each file on its own, so a broken one costs only its own links.
    pairs = {}
    for path in _STREAMER_PATHS:
        pairs.update(_read(path))
    return {**pairs, **_read(_RASMR_PATH), **_read(_PATH)}


def on_x(link: str) -> str:
    """This YouTube moment on the X broadcast of the same show, if the
    show went out on X. Anything else comes back as it was given."""
    video = _YOUTUBE.search(link or "")
    if not video:
        return link
    pair = _pairs().get(video.group(1))
    if not pair or not pair.get("broadcast"):
        return link
    at = _SECONDS.search(link)
    if not at:
        # No second to keep, so nothing to gain: the broadcast would open
        # at the waiting screen of a four hour stream.
        return link
    given = int(at.group(1))
    gap = _offset(pair, given)
    if gap is None:
        return link
    return f"{pair['broadcast']}?t={max(0, given + gap)}"


_THREADGUY_PATH = Path(__file__).resolve().parent.parent / "data" / "threadguy_broadcast_links.json"
_BROADCAST = re.compile(r"https://x\.com/i/broadcasts/[A-Za-z0-9]+")


@lru_cache(maxsize=1)
def _clip_pairs() -> dict[str, dict]:
    """Every pair a clip can be cut from: the ones replies link through
    on_x, and ThreadGuy's (data/threadguy_broadcast_links.json)."""
    return {**_read(_THREADGUY_PATH), **_pairs()}


def _seconds(value) -> int | None:
    # A bool is an int to Python and never an offset.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(value))


def has_twin(video_id: str) -> bool:
    """Did this YouTube recording also go out on X, with clocks we know?"""
    pair = _clip_pairs().get(video_id) or {}
    return bool(_BROADCAST.fullmatch(str(pair.get("broadcast") or ""))
                and (pair.get("sections")
                     or _seconds(pair.get("offset")) is not None))


def twin(video_id: str, start: float, end: float) -> tuple[str, int] | None:
    """The X broadcast that holds this stretch of a YouTube recording, and
    the one offset that holds across all of it.

    For clips. On 9 Dec 2026 YouTube refused every section fetch, from the
    Mac and through the server's proxy, while X served the same seconds.
    None when the recording did not go out on X, or when the stretch is
    not inside one section: a clip across the minutes where the clocks
    moved would cut the wrong words on one side of the jump.
    """
    pair = _clip_pairs().get(video_id) or {}
    broadcast = str(pair.get("broadcast") or "")
    if not _BROADCAST.fullmatch(broadcast):
        return None
    sections = pair.get("sections")
    if not sections:
        gap = _seconds(pair.get("offset"))
        return None if gap is None else (broadcast, gap)
    try:
        for stretch in sections:
            ends = stretch.get("to")
            if stretch["from"] <= start and (ends is None or end <= ends):
                gap = _seconds(stretch.get("offset"))
                return None if gap is None else (broadcast, gap)
    except (KeyError, TypeError, AttributeError):
        logger.warning("unreadable sections for %s", video_id)
    return None


def _offset(pair: dict, second: int) -> int | None:
    """How far X's clock is from YouTube's at this second of the show, or
    None where it is not known."""
    sections = pair.get("sections")
    if not sections:
        return int(round(pair.get("offset", 0)))
    try:
        for stretch in sections:
            ends = stretch.get("to")
            if stretch["from"] <= second and (ends is None or second < ends):
                return int(round(stretch["offset"]))
    except (KeyError, TypeError, AttributeError):
        logger.warning("unreadable sections for %s", pair.get("broadcast"))
    return None


if __name__ == "__main__":
    # .venv/bin/python -m app.mcg_on_x "https://www.youtube.com/watch?v=<id>&t=2970s"
    # For a post written by hand: prints the X link, or the link it was
    # given when that show did not go out on X.
    import sys

    for given in sys.argv[1:]:
        print(on_x(given))
