"""Which of his posts name a thing, and which end of them a question wants.

A search by meaning finds posts about zcash. It cannot say which came
first. Asked "what did ansem first tweet about zcash" on 30 December 2026,
the bot answered 14 November 2025, with "theyre pumping Zcash l m a o"
sitting in the index from 30 September: the ten best matches were in front
of the model, and the oldest of ten is not the oldest there is. The same
goes for "his latest post on it" and "how many times".

So the posts that name a subject are listed, by number, in
data/terms_ansem_posts.json.gz, and Elon Musk's in terms_elon_posts. A
post's number carries the time it was written, so the list is already in
order. It holds numbers and words, never a post: the posts stay out of the
repo.

The file is the one app/terms.py reads for every archive (its rare words),
with the subjects beside them. scripts/index_posts.py writes it.
"""

from __future__ import annotations

import json
import logging
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from . import first_said, terms

logger = logging.getLogger(__name__)

# X's own clock, in milliseconds: a post's number shifted right by 22 bits
# is the time since this moment.
_EPOCH = 1288834974657

# Tickers and nicknames that are also words he uses. In a post they count
# only with the $, and in a question only with the $ or straight after
# "about": "give me the link" is not about Chainlink.
ALSO_A_WORD = frozenset("""
    pump link cards useless goat hood coin met ray uni meta rail ada arb near mon fig strategy
    photon axiom ripple helium phantom render be mu spx
    """.split())
# And two that are people first. "$TRUMP" and "trump coin" are the coin,
# "trump" is the president; $ANSEM is a coin and Ansem is whose posts
# these are.
_PEOPLE = frozenset({"trump", "ansem", "official trump"})
# The company, not the place he posts: "what did he write about twitter"
# and "before he bought twitter", never "his first post on twitter".
_THE_COMPANY = re.compile(
    r"(?i)\b(?:about|regarding|re|mention\w*|named?|buy\w*|bought|own\w*|acquir\w*|sell\w*|sold|"
    r"fir(?:ed|ing)|run\w*|joining|joined|renam\w*)\s+(?:at\s+)?twitter\b"
    r"|\btwitter(?:'s)?\s+(?:deal|purchase|takeover|acquisition|offer|employees?|staff|board|"
    r"layoffs?|bots?|stock|shares?|poll|hq|office|rebrand|logo|name|algorithm|spaces?|ceo|files|blue|"
    r"verified|verification|advertis\w+|users?|bid)\b")
# The same for its later name, one letter that no list of words can hold.
_X_THE_COMPANY = re.compile(r"(?i)\b(?:about|mention\w*|renam\w*\s+(?:it\s+)?(?:to|twitter\s+to)?)\s+x\b(?!\.com)")
# How a question leads into its subject.
_LEAD = r"\b(?:about|on|of|for|re|regarding|mention(?:s|ed|ing)?|named?|buy|bought|shill(?:ed|ing)?|call(?:ed|ing)?)\s+"


# Numbers carry the time only since November 2010. One post here is older:
# Elon Musk's first, "Please ignore prior tweets".
_BEFORE_THE_CLOCK = {15434727182: "2010-06-04"}


def day_of(post_id: object) -> str:
    """The day a post was written, UTC, read off its number."""
    number = int(str(post_id).rsplit("-", 1)[-1])
    if number in _BEFORE_THE_CLOCK:
        return _BEFORE_THE_CLOCK[number]
    ms = (number >> 22) + _EPOCH
    return datetime.fromtimestamp(ms / 1000, UTC).date().isoformat()


def _names(subject: dict) -> list[str]:
    """What people type for a subject, longest first, a person's name left
    out."""
    symbol = subject.get("symbol") or ""
    names = {n for n in first_said._names(subject)
             if n not in _PEOPLE or subject.get("kind") == "person"}
    if symbol:
        names.add(f"${symbol.lower()}")
    return sorted(names, key=lambda n: (-len(n), n))


def in_a_post(subject: dict) -> re.Pattern:
    """Whether a post names a subject, as he would type it. A subject marked
    exact is named by its own pattern and nothing else: "sec" is what people
    type for the SEC, and in a post it is a second."""
    parts = [subject["said"]]
    for name in () if subject.get("exact") else _names(subject):
        if name.startswith("$"):
            parts.append(rf"\$\s?{re.escape(name[1:])}(?!\w)")
        elif name not in ALSO_A_WORD and len(name) > 2:
            parts.append(rf"(?<![\w@]){re.escape(name)}(?!\w)")
    return re.compile("|".join(parts), re.I)


def naming(subject: dict):
    """A test of one post, by its text and its day, for a subject. Most are
    a pattern. A word that changed what it means carries the days it meant
    this: "doge" is the coin in Elon Musk's posts until he gave a government
    department the same name in August 2024."""
    always = in_a_post(subject)
    dated = [(re.compile(d["said"], re.I), d.get("since", ""), d.get("until", "9999"))
             for d in subject.get("dated", ())]

    def named(text: str, day: str) -> bool:
        return bool(always.search(text)) or any(
            since <= day <= until and rx.search(text) for rx, since, until in dated)
    return named


# How many posts from each end of the timeline are kept for a common word.
ENDS = 8


def _fold(word: str) -> str:
    """"memecoins" and "trump's" under "memecoin" and "trump"."""
    word = word.removesuffix("'s")
    return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith("ss") else word


def build(posts: list[dict], subjects: list[dict], stop: frozenset | set = frozenset(),
          max_df: int = 60, slug: str = "ansem") -> dict:
    """The file, for posts with a number and readable text: which posts
    name each subject, and which hold each rare word."""
    rows = sorted(posts, key=lambda p: int(p["id"]))
    said: dict[str, list[int]] = {}
    folded: dict[str, set[int]] = {}
    for at, post in enumerate(rows):
        plain = re.sub(r"https?://\S+", " ", post["text"])
        for word in sorted({w for w in terms.words(plain) if terms.worth_indexing(w)}):
            if word not in stop:
                said.setdefault(word, []).append(at)
                folded.setdefault(_fold(word), set()).add(at)
    named = {}
    days = [day_of(p["id"]) for p in rows]
    for subject in subjects:
        named_in = naming(subject)
        at = [i for i, day in enumerate(days) if named_in(rows[i]["text"], day)]
        if at:
            named[subject["slug"]] = {"name": subject["name"], "names": _names(subject), "at": at}
            if subject.get("kind") == "person":
                named[subject["slug"]]["person"] = True
    return {"ids": [f"{slug}-{p['id']}" for p in rows],
            "terms": {w: at for w, at in sorted(said.items()) if len(at) <= max_df},
            # A common word is not worth a list, and "when did he first tweet
            # about trump" is still asked: the first of them, the last of
            # them, and how many.
            "ends": {w: [len(at), sorted(at)[:ENDS], sorted(at)[-ENDS:]]
                     for w, at in sorted(folded.items()) if len(at) > max_df},
            "subjects": named}


# --- reading the question ------------------------------------------------------------

_FIRST = re.compile(
    r"\b(?:first|earliest|oldest|how\s+early|since\s+when|"
    r"(?:start(?:ed)?|began|begin)\s+(?:to\s+)?(?:tweet|post|talk|writ)\w*)\b", re.I)
# "Did he tweet about zcash before it pumped" asks how early he was, and
# the ten best matches do not know. Answered from those on 30 December
# 2026 it said he had not, with "zcash season" there from May 2025.
_BEFORE_IT_RAN = re.compile(
    r"\bbefore\s+(?:it|they|the|everyone|everybody|anyone|anybody|people)\b\s*(?:all\s+|even\s+)?"
    r"(?:pump(?:ed|s)?|ran|run|moved?|mooned|blew\s+up|took\s+off|went\s+up|went\s+crazy|"
    r"exploded|did|was\s+(?:cool|popular|big)|started\s+(?:pumping|running))?(?!\w)", re.I)
_LAST = re.compile(
    r"\b(?:latest|newest|most\s+recent(?:ly)?|"
    r"last(?!\s+(?:week|month|year|night|summer|winter|spring|fall|few|couple|\d|"
    r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)))\b", re.I)
_COUNT = re.compile(r"\bhow\s+(?:many|often)\b", re.I)
# What a question of these kinds is made of besides its subject. A word
# that is not here asks for something narrower ("when did he first tweet
# that zcash would hit 1000"), and the first post naming zcash is the
# wrong answer to it.
_PLAIN = first_said._PLAIN | frozenset("""
    tweet tweets tweeted tweeting post posts posted posting wrote write writes written writing x twitter
    timeline tl feed account his he him hes start started starting began begin
    latest last recent recently most newest oldest many much often number total again so far now show
    read quote quoted reply replied replies s d re regarding see find got anything something since
    early how long ago think thinks thoughts take takes opinion view views what whats ever if
    really actually exactly were bot hey yo pls ur u also own actual single thing things word words
    """.split())

_MONTHS = ("january", "february", "march", "april", "may", "june", "july",
           "august", "september", "october", "november", "december")
_MONTH = "|".join(m[:3] + (f"(?:{m[3:]})?" if m[3:] else "") for m in _MONTHS) + "|sept"
_IN = r"(?P<how>in|on|during|since|after|before|until|till|from|around|by)"
_WHEN = re.compile(rf"""(?ix)
    (?:\b{_IN}\s+(?:early\s+|mid\s+|late\s+|the\s+)?|(?P<bare>(?<!\w)))
    (?: (?P<iso>20\d\d-\d\d-\d\d)
      | (?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m1>{_MONTH})\b\.?(?:,?\s+(?P<y1>20\d\d))?
      | (?P<m2>{_MONTH})\b\.?\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(?P<y2>20\d\d))?
      | (?P<m3>{_MONTH})\b\.?,?\s+(?P<y3>20\d\d)
      | (?P<m4>{_MONTH})\b
      | (?P<y5>20\d\d)
      | (?P<tenten>10/10)
    )\b""")
# A year or a month he is asked to have an opinion on, not to have written in.
_AHEAD = re.compile(r"\b(?:will|would|gonna|going\s+to|predict\w*|target\w*|hit|reach|expect\w*|"
                    r"end\s+of|by\s+the\s+end|happen\w*)\b", re.I)


def wants_an_end(query: str) -> bool:
    """Whether a question asks for his first or his last on something."""
    return bool(_FIRST.search(query or "") or _LAST.search(query or ""))


# Whose posts these are is said in the question and is no part of its subject:
# app/posts.py has the names for each. Not the other person's: "when did ansem
# first tweet about elon" is about Elon.
_ANSEM = frozenset({"ansem", "ansems", "blknoiz06"})


# What every question put to this index says and no post is about. Left in,
# "what did ansem write about elon on his timeline" is nearest to the posts
# that say $ANSEM and nothing else: ten of those came back, and none of the
# twenty that name Elon (30 December 2026). $ANSEM the coin keeps its $.
_ASKING = frozenset("""
    a about account an and any anything are been can could did do does ever feed find for
    get give had has have he him his how i if in is it list me of on one or please pls post posted
    posting posts pull quote read regarding said say saying says search show so something tell that
    the thing think thinks thought thoughts timeline tl to tweet tweeted tweeting tweets twitter up
    us was were what whats when where which who write writes writing written wrote x yo you
    first last latest earliest newest recent recently most many often times time exactly
    """.split())


# His coin by any other name. Without the $ it goes the way of his own name.
_HIS_COIN = re.compile(
    r"(?<!\w)(?:\$?ansem(?:'?s)?|his)\s+(?:own\s+)?(?:coin|token|memecoin)\b", re.I)


def topic(query: str, days: tuple[str, str] | None = None,
          called: frozenset[str] = _ANSEM) -> str:
    """What a question is about: the words every question here is made of
    taken out, and the days too when those are already looked in. The
    question as it came when nothing is left."""
    text = re.sub(r"https?://\S+", " ", query or "")
    if days:
        text = _YESTERDAY.sub(" ", _WHEN.sub(" ", text))
    if "ansem" in called:
        text = _HIS_COIN.sub("$ANSEM", text)
    apart = _ASKING | called
    if _THE_COMPANY.search(text):
        apart -= {"twitter"}
    kept = [w for w in text.replace("\u2019", "'").split()
            if (bare := w.lower().strip("\"'.,!?:;()").removesuffix("'s")) and bare not in apart]
    return " ".join(kept) or query


def _month(name: str) -> int:
    return next(i for i, full in enumerate(_MONTHS, 1) if full.startswith(name[:3].lower()))


def _last_day(year: int, month: int) -> date:
    return date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)


_YESTERDAY = re.compile(r"\byesterday\b", re.I)


def span(query: str, first: str, last: str, today: date | None = None) -> tuple[str, str] | None:
    """The days a question asks about, inside the ones the index covers, or
    None. "On 10 October 2025", "in may 2025", "since march", "in 2025",
    "last year". Not "about the october 10 crash", which is a subject and
    not a day to look in, and not "will it hit 1000 in 2026"."""
    text = query or ""
    begin, end = date.fromisoformat(first[:10]), date.fromisoformat(last[:10])
    whole = re.search(r"\b(last|this)\s+year\b", text, re.I)
    if whole and not _AHEAD.search(text):
        year = end.year - (whole.group(1).lower() == "last")
        return _inside(date(year, 1, 1), date(year, 12, 31), begin, end)
    if _YESTERDAY.search(text) and not _WHEN.search(text):
        day = (today or datetime.now(UTC).date()) - timedelta(days=1)
        return _inside(day, day, begin, end)
    found: list[tuple[str, date, date]] = []
    for m in _WHEN.finditer(text):
        how = (m.group("how") or "").lower()
        before = text[:m.start()].rstrip().lower()
        if not how and re.search(r"\b(?:the|about|re|regarding|this|that|of)$", before):
            continue
        try:
            if m.group("iso"):
                a = b = date.fromisoformat(m.group("iso"))
            elif m.group("tenten"):
                if not how:
                    continue
                a = b = date(2025, 10, 10)
            elif m.group("d1") or m.group("d2"):
                month = _month(m.group("m1") or m.group("m2"))
                day, year = int(m.group("d1") or m.group("d2")), m.group("y1") or m.group("y2")
                a = b = (date(int(year), month, day) if year
                         else _newest(lambda y, mo=month, d=day: date(y, mo, d), end))
            elif m.group("m3"):
                if _AHEAD.search(text):
                    continue
                month, year = _month(m.group("m3")), int(m.group("y3"))
                a, b = date(year, month, 1), _last_day(year, month)
            elif m.group("m4"):
                # "may" and "mar" are words. Alone, a month needs its "in".
                if _AHEAD.search(text) or not (how or before.endswith(("last", "past"))):
                    continue
                a = _newest(lambda y, mo=_month(m.group("m4")): date(y, mo, 1), end)
                b = _last_day(a.year, a.month)
            else:
                if _AHEAD.search(text) or not how or how == "by":
                    continue
                a, b = date(int(m.group("y5")), 1, 1), date(int(m.group("y5")), 12, 31)
        except ValueError:
            continue
        found.append((how, a, b))
    if not found:
        return None
    if len(found) == 1:
        how, a, b = found[0]
        if how in ("since", "from"):
            b = end
        elif how == "after":
            a, b = b + timedelta(days=1), end
        elif how in ("before", "until", "till", "by"):
            a, b = begin, a - timedelta(days=1)
        elif how == "around":
            a, b = a - timedelta(days=2), b + timedelta(days=2)
        return _inside(a, b, begin, end)
    return _inside(min(a for _, a, _b in found), max(b for *_x, b in found), begin, end)


def _newest(make, end: date) -> date:
    """The last time a day or a month came round before the newest post."""
    this = make(end.year)
    return this if this <= end else make(end.year - 1)


def _inside(a: date, b: date, begin: date, end: date) -> tuple[str, str]:
    """Kept to what the index covers. Days it does not cover at all come
    back as they were asked for, so nothing is found in them."""
    if b < begin or a > end or a > b:
        return a.isoformat(), max(a, b).isoformat()
    return max(a, begin).isoformat(), min(b, end).isoformat()


@dataclass(frozen=True)
class Named:
    """The posts a question about one end of the timeline is answered from."""

    wants: str                  # "first", "last" or "count"
    subject: str                # "Zcash", or "" when it is about any post
    ids: tuple[str, ...]        # the ones to read, oldest first
    total: int
    first: str                  # day of the oldest that names it
    last: str                   # and of the newest


class PostWords:
    """The word file, read once. Missing or unreadable, every question is
    answered the way it was before there was one."""

    def __init__(self, path: Path, called: frozenset[str] = _ANSEM) -> None:
        self._plain = _PLAIN | called
        self.ids: list[str] = []
        self._subjects: dict[str, dict] = {}
        self._rare: dict[str, list[int]] = {}
        self._ends: dict[str, list] = {}
        try:
            raw = terms.read(path)
            self.ids, self._subjects = raw.get("ids") or [], raw.get("subjects") or {}
            self._rare, self._ends = raw.get("terms") or {}, raw.get("ends") or {}
        except FileNotFoundError:
            pass
        except (OSError, EOFError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("his posts' word file is unreadable (%s)", type(exc).__name__)

    def subjects_in(self, query: str) -> tuple[list[dict], str]:
        """The subjects a question names, and the question without them."""
        text = " ".join((query or "").replace("\u2019", "'").split())
        known = sorted(((n, s) for s in self._subjects.values() for n in s["names"]),
                       key=lambda x: -len(x[0]))
        found: list[dict] = []
        for name, subject in known:
            if name == "twitter" and not _THE_COMPANY.search(text):
                continue
            lead = (r"\$" if name.startswith("$") else _LEAD if name in ALSO_A_WORD else "")
            text, n = re.subn(rf"(?<![\w@$]){lead}{re.escape(name.lstrip('$'))}(?:'?s)?(?!\w)",
                              " ", text, flags=re.I)
            if n and subject not in found:
                found.append(subject)
        return found, text

    def about_people(self, query: str) -> tuple[list[str], list[re.Pattern], bool]:
        """For a question that names somebody: the posts that name them,
        their first and last names, and whether it asks about anything
        else. "Sam Altman" was answered with three posts about Sam Harris."""
        found, rest = self.subjects_in(query)
        people = [s for s in found if s.get("person")]
        at = sorted({i for s in people for i in s["at"]})
        parts = {w for s in people for w in s["name"].lower().split() if len(w) > 2}
        left = [w for w in terms.words(_WHEN.sub(" ", rest)) if w.removesuffix("'s") not in self._plain]
        return ([self.ids[i] for i in at if i < len(self.ids)],
                [re.compile(rf"\b{re.escape(w)}\b", re.I) for w in sorted(parts)],
                bool(left) or len(found) > len(people))

    def _by_word(self, left: list[str]) -> tuple[str, list[int], int] | None:
        """(the words, the posts, how many) for what is left of a question
        when it is a name used as a word ("first tweet pump"), words rare
        enough to be listed in full, or one common word, whose two ends
        are kept."""
        said = " ".join(left)
        for subject in self._subjects.values():
            if said in subject["names"]:
                return subject["name"], subject["at"], len(subject["at"])
        if len(left) == 1 and _fold(said) in self._ends:
            total, first, last = self._ends[_fold(said)]
            return said, sorted({*first, *last}), total
        lists = []
        for word in left:
            one = _fold(word)
            if one in self._ends:
                return None
            at = {i for form in {word, one, one + "s", one + "'s"} for i in self._rare.get(form, ())}
            lists.append(at)
        both = set.intersection(*lists) if lists else set()
        return (said, sorted(both), len(both)) if both else None

    def asked(self, query: str, days: tuple[str, str] | None = None, take: int = 8) -> Named | None:
        """The posts at the end of the timeline a question asks about, when
        it is plainly that: his first, last, or number of posts naming one
        thing, or his newest posts of all. None for everything else."""
        if not self.ids:
            return None
        wants = ("count" if _COUNT.search(query or "")
                 else "first" if _FIRST.search(query or "") or _BEFORE_IT_RAN.search(query or "")
                 else "last" if _LAST.search(query or "") else None)
        if not wants or _X_THE_COMPANY.search(query):
            return None
        found, rest = self.subjects_in(_BEFORE_IT_RAN.sub(" ", query))
        if days:
            rest = _WHEN.sub(" ", re.sub(r"(?i)\b(?:last|this)\s+year\b", " ", rest))
        plain = self._plain - {"twitter"} if _THE_COMPANY.search(rest) else self._plain
        left = list(dict.fromkeys(
            w for w in terms.words(rest) if w.removesuffix("'s") not in plain))
        if len(found) > 1 or (found and left):
            return None
        total = 0
        if found:
            name, at = found[0]["name"], found[0]["at"]
        elif left:
            by_word = self._by_word(left)
            if by_word is None:
                return None
            name, at, total = by_word
            if days and total > len(at):
                return None        # only the two ends of it are known
        elif wants == "count":
            return None
        else:
            name, at = "", range(len(self.ids))
        ids = [self.ids[i] for i in at if i < len(self.ids)]
        if days:
            when = [day_of(i) for i in ids]
            ids = ids[bisect_left(when, days[0]):bisect_right(when, days[1])]
        if not ids:
            return None
        half = take // 2
        picked = (ids[:take] if wants == "first" else ids[-take:] if wants == "last"
                  else list(dict.fromkeys(ids[:half] + ids[-half:])))
        return Named(wants, name, tuple(picked), len(ids) if days else max(total, len(ids)),
                     day_of(ids[0]), day_of(ids[-1]))
