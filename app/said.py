"""Every line that says it: an exact scan of a streamer's own words.

The answer on a streamer's page is written by a model reading passages,
and a model copying a time off one of fifty short lines gets it wrong
now and then. On 8 December 2026, asked "when did i mention bitcoin at
48k", it put "I think 49 to 48k is bottom" at 32:35 of a stream where the
line is at 27:50. The page promises the second.

So beside the answer the page lists the lines themselves. No model and no
index: the question's price levels, or failing those its rare words, are
looked for in every line of every stream, and each line found comes back
with the second it was transcribed at. A level is matched as a number, so
"48k" finds "$48K", "48,000" and "48 thousand".

The lines are written by scripts/build_streamer_lines.py from what the
ingest kept on the Mac, and shipped in the image.
"""

from __future__ import annotations

import gzip
import json
import logging
import re
from collections import Counter
from pathlib import Path

from .terms import words

logger = logging.getLogger(__name__)

_DATA = Path(__file__).resolve().parent.parent / "data"

# A number and what it is counted in. A letter has to touch the number
# ("48k", never "48 k": "10 m" is minutes), a word may follow a space.
_NUMBER = re.compile(
    r"(?<![\w.,])\$?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
    r"(?:(k|m|b)|[ -]?(thousand|grand|million|mil|billion))?(?!\w)",
    re.IGNORECASE)
_TIMES = {"k": 1e3, "thousand": 1e3, "grand": 1e3,
          "m": 1e6, "mil": 1e6, "million": 1e6,
          "b": 1e9, "billion": 1e9}
# Below this a number is a count, a percentage or a time, not a level.
_LEVEL_FROM = 1000

# Words a question is built from, which say nothing about what was said.
_SKIP = frozenset("""
what which who whom whose when where why how did does do done say says said
saying talk talked talking about discuss discussed think thinks thought
mention mentioned call called calling tell told the and but for with from
that this they them their there here was were are have has had ever first
last time times stream streams video videos vod vods back then into onto
went going would could should will just like really thing things something
anything everything myself yourself bitcoin crypto market
""".split())

# A word said on more lines than this is not a thing anybody is looking
# for a list of: it is how the streamer talks.
MAX_LINES = 15
# How many lines one answer lists.
LIMIT = 40


def path_for(who: str) -> Path:
    return _DATA / f"{who}_lines.json.gz"


def levels(text: str) -> set[int]:
    """The price levels in a line or a question, as whole numbers.

    "48k", "$48K", "48,000" and "48 thousand" are all 48000. A bare "48"
    is not a level: it is an age, a percentage or a minute as often as a
    price, and matching it would list every one of those.
    """
    found = set()
    for number, letter, word in _NUMBER.findall(text or ""):
        try:
            value = float(number.replace(",", ""))
        except ValueError:
            continue
        value *= _TIMES.get((letter or word).lower(), 1)
        if value >= _LEVEL_FROM:
            found.add(int(round(value)))
    return found


def level_name(value: int) -> str:
    """48000 as it is said: 48k."""
    for size, letter in ((10**9, "b"), (10**6, "m"), (10**3, "k")):
        if value >= size:
            return f"{value / size:.2f}".rstrip("0").rstrip(".") + letter
    return str(value)


class Lines:
    """One streamer's transcript, line by line, with the second of each."""

    def __init__(self, path: Path) -> None:
        self._streams: dict[str, list[tuple[int, str]]] = {}
        self._said_on: Counter[str] = Counter()
        try:
            raw = json.loads(gzip.decompress(path.read_bytes()))
        except FileNotFoundError:
            return
        except Exception as exc:                                # noqa: BLE001
            logger.warning("could not read %s: %s", path.name, exc)
            return
        for episode_id, rows in raw.items():
            kept = [(int(t), str(text)) for t, text in rows if str(text).strip()]
            self._streams[episode_id] = kept
            for _, text in kept:
                self._said_on.update(set(words(text)))

    def __len__(self) -> int:
        return sum(len(rows) for rows in self._streams.values())

    def stream(self, episode_id: str) -> list[tuple[int, str]]:
        """Every line of one stream, in order, or nothing for one not here.
        The clip captions are read from this."""
        return list(self._streams.get(episode_id, ()))

    def looked_for(self, question: str) -> tuple[set[int], list[str]]:
        """What to scan for: the question's levels, or else its rare words.

        Levels win outright. "when did i mention bitcoin at 48k" is a
        question about 48k, and a list that also carried every line with
        some other word of the question in it would bury the four that
        answer it.
        """
        wanted = levels(question)
        if wanted:
            return wanted, []
        rare = [w for w in dict.fromkeys(words(question))
                if len(w) >= 4 and w not in _SKIP and not w[0].isdigit()
                and 0 < self._said_on.get(w, 0) <= MAX_LINES]
        return set(), rare

    def said(self, question: str) -> dict:
        """Every line that names what the question asks about.

        In the order the file holds them; the caller knows the dates and
        sorts. `before` and `then` are the lines either side, when they are
        within fifteen seconds, because a transcript line is often half a
        sentence: "headed to 48k but right now" follows "if we break 54k
        we're probably".
        """
        wanted, rare = self.looked_for(question)
        looked = [level_name(v) for v in sorted(wanted)] + rare
        if not looked:
            return {"looked_for": [], "lines": []}
        found, most = [], 1
        for episode_id, rows in self._streams.items():
            last = None
            for position, (second, text) in enumerate(rows):
                # Where two pieces of the recording met, the transcriber
                # wrote the same second twice. Once is enough.
                if second == last:
                    continue
                if wanted:
                    count = len(wanted & levels(text))
                else:
                    count = len(set(rare) & set(words(text)))
                if not count:
                    continue
                most = max(most, count)
                last = second
                before = then = ""
                if position and second - rows[position - 1][0] <= 15:
                    before = rows[position - 1][1]
                if position + 1 < len(rows) and rows[position + 1][0] - second <= 15:
                    then = rows[position + 1][1]
                found.append((count, {"episode_id": episode_id, "seconds": second,
                                      "before": before, "text": text, "then": then}))
        # Two words asked for together ("golden pocket") mean the lines
        # that say both, when there are any: "the golden rule" is not one.
        return {"looked_for": looked,
                "lines": [line for count, line in found if count == most]}
