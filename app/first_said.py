"""Who said it first.

Each archive answers for itself, so "who first talked about Hyperliquid,
and when" was answered by whichever one scored best, about its own shows
alone, and the answer was wrong whenever another show had said it sooner.
This is one dated line per subject across all of them: every show's
earliest recording that names it, with the quote, the second and the
price that day.

scripts/build_first.py finds the rows and a person reads each one before
it ships. Nothing here calls a model: the answer is written from the
fields of those rows, and a question this cannot answer exactly is left
to the ordinary search.

Pure: the shipped file and a question in, text and rows out.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from difflib import SequenceMatcher

from . import calls
from .episode_pages import clock
from .guests import long_date
from .schemas import his_own


def excerpt(text: str, start: int, end: int, before: int = 150, after: int = 170) -> str:
    """The words around a mention, on one line, never cut inside a word.

    It opens at the start of a line of the transcript when there is one
    far enough back to say what the mention was about."""
    a, b = max(0, start - before), min(len(text), end + after)
    if a:
        line = text.find("\n", a, max(a, start - 45))
        cut = line if line >= 0 else text.find(" ", a, start)
        a = cut + 1 if cut >= 0 else start
    if b < len(text):
        cut = text.rfind(" ", end, b)
        b = cut if cut >= 0 else end
    return " ".join(text[a:b].split())


def close_that_day(bars: list, day: str) -> float | None:
    """The close on a day, or the last one before it, up to four days: a
    recording put out on a Sunday is priced at Friday's bell."""
    want = datetime.fromisoformat(day).date()
    seen = [(s.date(), c) for s, _, c in bars if c is not None and s.date() <= want]
    if not seen:
        return None
    on, close = max(seen)
    return close if (want - on).days <= 4 else None


_WORD = re.compile(r"[a-z0-9]+")
# How much of a quote has to be in the lines around a mention before the
# line is taken to be where it was said. Captions hear some words another
# way, so never all of it.
AGREE = 0.5


def second_of(quote: str, said: str, lines: list[dict]) -> float | None:
    """When a quote was said: the time of the line that names the subject,
    among the lines that say the rest of the quote. None when nothing in
    the transcript is close enough to it.

    `lines` may be another transcript of the same recording, YouTube's
    captions for one, so the name itself can be spelled another way. Then
    it is placed by the words around it.
    """
    want = _WORD.findall(quote.lower())
    if not want or not lines:
        return None
    heard: list[tuple[str, float]] = []
    for line in lines:
        heard += [(w, float(line["t"])) for w in _WORD.findall(line["text"].lower())]
    have = [w for w, _ in heard]
    named = re.search(said, quote, re.I)
    at = len(_WORD.findall(quote[:named.start()].lower())) if named else len(want) // 2
    rare = {w for w in want if len(w) > 3}
    best = (0.0, -1)
    span = len(want)
    # A coarse pass over the whole recording, then the real comparison on
    # the few stretches that share the most words.
    marks = [1 if w in rare else 0 for w in have]
    total = sum(marks[:span])
    scores = [(total, 0)]
    for i in range(1, max(1, len(have) - span + 1)):
        total += marks[i + span - 1] - marks[i - 1]
        scores.append((total, i))
    tried: list[int] = []
    for _, i in sorted(scores, key=lambda x: (-x[0], x[1])):
        if len(tried) == 12:
            break
        if any(abs(i - j) < span // 2 for j in tried):
            continue
        tried.append(i)
        a = max(0, i - span // 2)
        piece = have[a:i + span + span // 2]
        match = SequenceMatcher(None, want, piece, autojunk=False)
        blocks = [b for b in match.get_matching_blocks() if b.size]
        same = sum(b.size for b in blocks) / span
        if same > best[0]:
            # the word that stands where the name does
            near = min(blocks, key=lambda b: 0 if b.a <= at < b.a + b.size
                       else min(abs(b.a - at), abs(b.a + b.size - 1 - at)))
            best = (same, min(max(a + near.b + (at - near.a), 0), len(have) - 1))
    return heard[best[1]][1] if best[0] >= AGREE else None


# --- which question this is ---------------------------------------------------------

_FIRST = re.compile(r"\b(?:first|earliest|early)\b", re.I)
_WHO = re.compile(r"\b(?:who|whos|when|where|which|what|first|earliest)\b", re.I)
_SAID = re.compile(
    r"\b(?:sa(?:id|y|ys|ying)|mention(?:s|ed|ing)?|talk(?:s|ed|ing)?|call(?:s|ed|ing)?|"
    r"br(?:ing|ings|ought|inging)|nam(?:e|es|ed|ing)|discuss(?:es|ed|ing)?|hear[ds]?|"
    r"cover(?:s|ed|ing)?|spok?e(?:n|ak)?|speaks?|notic(?:e|ed)|spot(?:s|ted)?|shill(?:ed|ing)?|"
    r"c[ao]mes?(?: up)?|pitch(?:ed)?|on air|early (?:on|to|in|into|about)|"
    r"first (?:on|to|in|into|about))\b", re.I)
# Every word such a question is made of besides its subject and a show's
# name. One word that is not here ("who first said bitcoin would hit
# 100k", "when did ansem first buy solana") makes it another question,
# and the dates below would be a wrong answer to it.
_PLAIN = frozenset("""
    a about across air all an and any anybody anyone app archive archives are at back be been before
    being bring brings bringing brought by called call calling calls came can coin come comes company
    cover covered covering covers crypto date day did discuss discussed discusses discussing do does
    earliest early ever every everybody first for from guest guests had has have hear heard host hosts
    in into is it its live me mention mentioned mentioning mentions name named names naming notice
    noticed of on one or our out over person pitch pitched please podcast podcasts project public
    publicly recorded recording recordings s said say saying says shill shilled shilling show shows
    speak speaks spoke spoken spot spots spotted stock stream streamer streamers streams talk talked
    talking talks tell that the their them then there these they this ticker time times to token up us
    was we were what when where which who whos with year you your episode episodes interview
    """.split())
# "Who said ansem was the first to call solana" is about that claim.
_CLAIM = re.compile(r"\bsa(?:id|ys?|ying)\b.*\b(?:was|is|were)\b.*\bfirst\b", re.I)
# A show or a host named in the question: its own first is what is wanted.
# Ansem the person, never $ANSEM the coin or the hackathon, as in app/main.
_NAMED = (
    (("ansem", "podcast"), re.compile(r"(?<!\$)\bansem(?:'?s)?\b(?!\s*(?:hack|coin|token))", re.I)),
    (("podcast",), re.compile(r"\b(?:market bubble(?:'?s)?|(?:faze )?banks)\b", re.I)),
    (("mcg",), re.compile(r"\bmcg(?:'?s| live)?\b", re.I)),
    (("threadguy",), re.compile(r"\bthread ?guy(?:'?s)?\b", re.I)),
    (("rasmr",), re.compile(r"\brasmr(?:_eth)?(?:'?s)?\b", re.I)),
    (("elon",), re.compile(r"\b(?:elon(?:'?s)?(?: musk(?:'?s)?)?|musk(?:'?s)?)\b", re.I)),
    (("tradfi",), re.compile(r"\bthe record\b", re.I)),
)


def asks_who_was_first(query: str) -> bool:
    """Whether a question is about who said something first, whatever the
    something is."""
    text = query or ""
    return bool(_FIRST.search(text) and _WHO.search(text) and _SAID.search(text))


def one_show_note(query: str, label: str) -> str:
    """What is added to an ordinary answer when the question was who said
    something first: one archive answered it, and "the first mention" out
    of one show reads as the first of all of them. Nothing when a show or
    a host is named, because then one show is what was asked about."""
    if (not asks_who_was_first(query) or any(rx.search(query) for _, rx in _NAMED)
            or not re.search(r"\b(?:who|which|any(?:one|body))\b", query, re.I)):
        return ""
    return f"This is from {label} alone, so another show may have said it sooner."


def _names(subject: dict) -> list[str]:
    """What people type for a subject, longest first. A ticker of one or
    two letters is a word far more often than it is a ticker, and a coin
    named after a host is that host unless the $ is typed."""
    names = [subject["name"], subject["slug"].replace("-", " "), *subject.get("also", [])]
    symbol = subject.get("symbol") or ""
    if any(rx.fullmatch(symbol) for _, rx in _NAMED):
        names.append(f"${symbol}")
    elif len(symbol) > 2:
        names.append(symbol)
    return sorted({n.lower() for n in names if n}, key=lambda n: (-len(n), n))


def _without(text: str, name: str) -> tuple[str, int]:
    return re.subn(rf"(?<![\w])\$?{re.escape(name)}(?:'?s)?(?![\w])", " ", text, flags=re.I)


def read_question(query: str, subjects: list[dict]) -> tuple[dict, tuple[str, ...]] | None:
    """(the subject, the shows it asks about) when a question is exactly
    "who said this first", and None when it is anything else.

    The shows are () when it asks about all of them. The longest name wins
    where two overlap, so "ansem coin" is the coin and names no host. Two
    subjects, two shows, or a word this does not know, and it is None: the
    ordinary search takes the question from there.
    """
    if not asks_who_was_first(query) or _CLAIM.search(query):
        return None
    text = " ".join(query.replace("\u2019", "'").split())
    known = sorted(((n, s) for s in subjects for n in _names(s)), key=lambda x: -len(x[0]))
    subject = None
    for name, candidate in known:
        cut, count = _without(text, name)
        if not count:
            continue
        if subject is not None and candidate is not subject:
            return None
        subject, text = candidate, cut
    if subject is None:
        return None
    shows: tuple[str, ...] = ()
    for keys, rx in _NAMED:
        text, count = rx.subn(" ", text)
        if count and shows:
            return None
        if count:
            shows = keys
    left = set(re.findall(r"[a-z0-9]+", text.lower())) - _PLAIN
    return None if left else (subject, shows)


# --- saying it -----------------------------------------------------------------------

SHOWS = {"podcast": "Market Bubble", "mcg": "MCG Live", "threadguy": "ThreadGuy",
         "rasmr": "rasmr", "elon": "Elon Musk", "tradfi": "The Record"}
KINDS = (("token", "Coins"), ("stock", "Stocks"), ("project", "Apps and projects"),
         ("company", "Companies"), ("person", "People"), ("idea", "Ideas"))
# A show whose own recordings start this close behind may have said it on
# one that is not here.
NEAR_THE_START = 21


def on_the(row: dict) -> str:
    """What a row's recording is, in the middle of a sentence.

    The recording and never who was talking, unless somebody has looked:
    "Ansem's guest spot on Lightspeed" had Hyperliquid first, and it was
    Joe McCann saying it while Ansem listened.
    """
    on = " ".join(str(row.get("on") or "").split())
    if row.get("by"):
        where = SHOWS[row["show"]] if row["show"] in ("podcast", "mcg", "threadguy", "rasmr") else on
        return f"{row['by']} on {where}" if where and row["by"] != where else row["by"]
    if row["show"] == "ansem":
        if his_own(on):
            return "Ansem's own video on X"
        return f"an episode of {on} with Ansem" if on else "a podcast episode with Ansem"
    if row["show"] == "elon":
        return f"Elon Musk's interview with {on}" if on else "an Elon Musk interview"
    if row["show"] == "tradfi":
        # Not "The Record (Jamie Dimon)", which reads as him saying it: the
        # first mention of Bitcoin is a Stanford interviewer asking him.
        return f"an episode of The Record with {on}" if on else "The Record"
    return SHOWS[row["show"]]


def opening(text: str) -> str:
    """The same words at the start of a line. rasmr is written small."""
    return text if text.startswith("rasmr") else text[:1].upper() + text[1:]


def comes_up(row: dict) -> str:
    """How much of a show has said it, in the show's own terms."""
    count = int(row.get("recordings") or 0)
    if count < 2:
        return ""
    if row["show"] == "ansem":
        return f"comes up in {count:,} of Ansem's guest spots and videos"
    if row["show"] == "elon":
        return f"comes up in {count:,} of the Elon Musk interviews"
    if row["show"] == "tradfi":
        return f"comes up in {count:,} recordings on The Record"
    return f"comes up in {count:,} {SHOWS[row['show']]} recordings"


def archive_name(show: str) -> str:
    return "Ansem's own" if show == "ansem" else SHOWS[show]


def began(row: dict, begins: dict) -> str | None:
    """The day a show's recordings start here, when the first mention is
    so close behind it that an earlier one may simply not be here. Only
    for the daily shows, which were on the air before that day: Market
    Bubble is here from its first episode, and the interviews are a pick."""
    start = begins.get(row["show"])
    if not start or row["show"] not in ("mcg", "threadguy", "rasmr"):
        return None
    gap = (date.fromisoformat(row["date"]) - date.fromisoformat(start)).days
    return start if gap <= NEAR_THE_START else None


def starts_note(rows: list[dict], begins: dict) -> str:
    """What the shows in `rows` may have said before we have them."""
    late = [r for r in rows if began(r, begins)]
    if not late:
        return ""
    when = listed([f"{archive_name(r['show'])} on {long_date(begins[r['show']])}" for r in late])
    return (f"Our recordings of {when.replace(' on ', ' start on ', 1)}, "
            "so an earlier mention there may be missing.")


def money(value: float | None) -> str:
    if not value:
        return ""
    if value >= 1000:
        return f"${value:,.0f}"
    if value >= 1:
        return f"${value:,.2f}"
    return f"${value:.{max(2, 2 - math.floor(math.log10(value)))}f}"


def moved(then: float | None, now: float | None) -> float | None:
    return round((now / then - 1) * 100, 1) if then and now else None


def moved_words(change: float | None) -> str:
    """'up 42% since'. Past ten times it is said as a multiple."""
    if change is None:
        return ""
    if change >= 900:
        return f"{change / 100 + 1:,.0f}x since"
    if abs(change) < 0.5:
        return "level since"
    return f"{'up' if change > 0 else 'down'} {abs(change):,.0f}% since"


def listed(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def in_text(subject: dict) -> str:
    """Its name in the middle of a sentence: "the CLARITY Act"."""
    return subject.get("in_text") or subject["name"]


def leaders(subject: dict) -> list[dict]:
    """The earliest row, and any other show's from the same day: how far
    into each recording it was says nothing about which was first."""
    day = subject["shows"][0]["date"]
    return [r for r in subject["shows"] if r["date"] == day]


def headline(subject: dict) -> str:
    """The answer in one sentence."""
    first = leaders(subject)
    said = listed([on_the(r) for r in first])
    tail = " the same day," if len(first) > 1 else ","
    return f"{opening(said)}{tail} {long_date(first[0]['date'])}."


def answer(subject: dict, begins: dict,
           only: tuple[str, ...] = ()) -> tuple[str, list[dict]] | None:
    """The front door's answer and the rows it stands on, the one asked
    about first. None when it asks about a show whose row nobody has read
    yet: "it never came up" would be a guess."""
    rows, name = subject["shows"], in_text(subject)

    def at(row: dict) -> str:
        return f"{long_date(row['date'])} ({clock(row['t'])})"

    said, asked = [], next((r for r in rows if r["show"] in only), None)
    if only and asked is None:
        if set(only) & set(subject.get("unread") or []):
            return None
        said.append(f"I found no clear mention of {name} in the {archive_name(only[0])} "
                    "recordings we have.")
    elif asked is not None and "ansem" in only:
        # He is on two of them: his own show, and other people's. On one
        # of those the words can be another guest's.
        by = asked.get("by")
        if by == "Ansem":
            said.append(f"The earliest we have Ansem himself naming {name} is on "
                        f"{on_the(asked).removeprefix('Ansem on ')}, {at(asked)}.")
        else:
            said.append(f"The earliest recording with Ansem on it that names {name} is "
                        f"{on_the({**asked, 'by': ''})}, {at(asked)}"
                        + (f", and it was {by} who said it." if by else "."))
    elif asked is not None:
        said.append(f"The earliest {archive_name(asked['show'])} recording we have that names "
                    f"{name} is from {at(asked)}.")
    first = leaders(subject)
    if asked is not None and len(first) == 1 and first[0] is asked:
        said.append("No other show we have said it sooner.")
    elif len(first) > 1:
        said.append(f"{opening(name)} first comes up on {long_date(first[0]['date'])}, the same day on "
                    + listed([f"{on_the(r)} ({clock(r['t'])})" for r in first]) + ".")
    elif only:
        said.append(f"The earliest on any show is {on_the(first[0])}, {at(first[0])}.")
    elif first[0].get("by"):
        said.append(f"The first we have on record naming {name} is "
                    f"{on_the(first[0])}, {at(first[0])}.")
    else:
        said.append(f"The earliest recording we have that names {name} is "
                    f"{on_the(first[0])}, {at(first[0])}.")
    told = [asked, *first] if asked is not None else first
    rest = [r for r in rows if not any(r is t for t in told)]
    if rest:
        said.append("Then: " + "; ".join(f"{on_the(r)}, {at(r)}" for r in rest) + ".")
    note = starts_note(rows, begins)
    if note:
        said.append(note)
    order = ([asked] if asked is not None else []) + [r for r in rows if r is not asked]
    return "\n\n".join(said), order


# --- as it is served ------------------------------------------------------------------

def board(shipped: dict, place) -> list[dict]:
    """The shipped subjects with every row's links worked out.

    `place(show, episode_id, second)` gives (link, in_page): the address
    that opens the moment, and (video, second) where it plays in a page.
    One of Ansem's own videos on X opens at its post and not at a second,
    because X has no link that does. Done once and kept.
    """
    out = []
    for subject in shipped.get("subjects") or []:
        shows = []
        for row in subject["shows"]:
            link, plays = place(row["show"], row["id"], row["t"])
            shows.append({**row, "link": link, "plays": plays})
        latest = []
        for row in subject.get("latest") or []:
            link, plays = place(row["show"], row["id"], row["t"])
            latest.append({**row, "link": link, "plays": plays})
        if shows:
            out.append({**subject, "shows": shows, "latest": latest})
    return out


def hits(rows: list[dict]) -> list[dict]:
    """Rows as the front door draws passages. A recording that is its own
    YouTube copy plays in the page, as its passages always have."""
    out = []
    for r in rows:
        link = r["link"]
        if r["plays"] and r["plays"][0] == r["id"]:
            link = f"https://www.youtube.com/watch?v={r['id']}&t={int(r['t'])}s"
        out.append({"episode_id": r["id"], "title": r["title"], "start_seconds": int(r["t"]),
                    "end_seconds": int(r["t"]), "timestamp": clock(r["t"]),
                    "published_at": r["date"], "text": r["quote"], "speakers": [],
                    "deep_link": link, "score": 1.0})
    return out


def public(subject: dict, now: float | None = None, now_on: str | None = None) -> dict:
    """One subject for the API: what its page says, as data."""
    price, on = priced(subject, now, now_on)
    return {"slug": subject["slug"], "name": subject["name"], "symbol": subject["symbol"],
            "kind": subject["kind"], "first": headline(subject),
            "price_now": price, "priced_on": on,
            "shows": [{"show": archive_name(r["show"]), "on": r["on"], "title": r["title"],
                       "episode_id": r["id"], "date": r["date"], "seconds": int(r["t"]),
                       "timestamp": clock(r["t"]), "quote": r["quote"], "link": r["link"],
                       "recordings": r["recordings"], "price_then": r["price"],
                       "moved_pct": moved(r["price"], price)}
                      for r in subject["shows"]],
            "latest": [{"show": archive_name(r["show"]), "on": r["on"], "title": r["title"],
                        "episode_id": r["id"], "date": r["date"], "seconds": int(r["t"]),
                        "timestamp": clock(r["t"]), "quote": r["quote"], "link": r["link"]}
                       for r in subject["latest"]]}


def priced(subject: dict, now: float | None, now_on: str | None) -> tuple[float | None, str | None]:
    """Today's price, or the one the file was built with when the fresh
    one is missing or cannot be the same asset (app/calls.py, _SANE)."""
    built, on = subject.get("last") or (None, None)
    low, high = calls._SANE
    if now and (not built or low <= now / built <= high):
        return now, now_on
    return built, on
