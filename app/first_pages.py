"""The "who said it first" pages, written on the server.

/first lists the subjects and /first/<slug> is one of them: each show's
earliest recording that names it, in date order, with the words, the time
and what it cost that day. app/first_said.py has the rows and the
sentences; this puts them in a page that is whole without a script, so a
search engine and a share card read the same thing a visitor does.

A time plays in the page where the moment is on YouTube, and the X
broadcast at the same second is linked beside it (demo/episode.js, the
player the episode pages use).
"""

from __future__ import annotations

import re
from urllib.parse import quote

from . import first_said
from .episode_pages import _SEEKS, _cut, _e, _time_html, clock, recording
from .guests import fill, long_date
from .seo import SITE

# How many of the hosts' own calls a page repeats. The rest are on /calls.
CALLS_SHOWN = 6
# And how many of the newest mentions. The feed carries all it is given.
LATEST_SHOWN = 5


def address(slug: str) -> str:
    return f"{SITE}/first/{slug}"


def question(subject: dict) -> str:
    return f"Who talked about {first_said.in_text(subject)} first?"


def _quote_html(row: dict) -> str:
    """The words, with the subject's own in bold. Escaped piece by piece,
    so nothing a transcript holds is markup."""
    text, mark = row["quote"], row.get("mark")
    if not (isinstance(mark, list) and len(mark) == 2 and 0 <= mark[0] < mark[1] <= len(text)):
        return _e(text)
    a, b = mark
    pieces = [_e(text[:a]), f"<b>{_e(text[a:b])}</b>", _e(text[b:])]
    # _e trims each piece; the spaces between them are put back.
    left = " " if text[a - 1:a].isspace() else ""
    right = " " if text[b:b + 1].isspace() else ""
    return pieces[0] + left + pieces[1] + right + pieces[2]


def _row_html(row: dict, first: bool, price: float | None, has_page) -> str:
    said = clock(row["t"])
    time = _time_html(said, said, row["plays"], row["link"] or "")
    who = first_said.on_the(row)
    tag = ' <span class="tag">First</span>' if first else ""
    title = _e(row["title"])
    if has_page(row["id"]):
        title = f'<a href="/episodes/{_e(row["id"])}">{title}</a>'
    facts = [title]
    if row.get("price"):
        since = first_said.moved_words(first_said.moved(row["price"], price))
        facts.append(_e(f"{first_said.money(row['price'])} that day" + (f", {since}" if since else "")))
    if first_said.comes_up(row):
        facts.append(_e(first_said.comes_up(row)))
    link = str(row["link"] or "")
    if row["plays"] and link.startswith("https://x.com/"):
        facts.append(f'<a href="{_e(link)}" target="_blank" rel="noopener" '
                     f'aria-label="Watch on X from {_e(said)}">Watch on X</a>')
    elif recording(link) and not _SEEKS.fullmatch(link):
        facts.append(f'<a href="{_e(link)}" target="_blank" rel="noopener">Open the post on X</a>')
    return (f'<div class="topic">{time}<div>'
            f'<p class="when"><b>{_e(first_said.opening(who))}</b> '
            f'<span>{_e(long_date(row["date"]))}</span>{tag}</p>'
            f'<blockquote>“{_quote_html(row)}”</blockquote>'
            f'<p class="about">{" · ".join(facts)}</p></div></div>')


def _latest_html(subject: dict, has_page) -> str:
    """The newest recordings that talked about it, and the way to hear of
    the next one."""
    rows = (subject.get("latest") or [])[:LATEST_SHOWN]
    if not rows:
        return ""
    out = [f"<h2>The newest mentions of {_e(first_said.in_text(subject))}</h2>"]
    for r in rows:
        said = clock(r["t"])
        title = _e(r["title"])
        if has_page(r["id"]):
            title = f'<a href="/episodes/{_e(r["id"])}">{title}</a>'
        out.append(f'<div class="topic">{_time_html(said, said, r["plays"], r["link"] or "")}<div>'
                   f'<p class="when"><b>{_e(first_said.opening(first_said.on_the(r)))}</b> '
                   f'<span>{_e(long_date(r["date"]))}</span></p>'
                   f'<blockquote>“{_quote_html(r)}”</blockquote>'
                   f'<p class="about">{title}</p></div></div>')
    out.append(f'<p class="more"><a href="/first/{_e(subject["slug"])}/feed.xml">'
               f'Follow {_e(first_said.in_text(subject))} by RSS</a>: a line each time it '
               'comes up on Market Bubble, MCG Live, ThreadGuy or rasmr. No account needed.</p>')
    return "\n".join(out)


def feed(subject: dict) -> str:
    """The same newest mentions as an Atom feed, for a feed reader or for
    the bot that posts feeds into somebody's Discord or Telegram."""
    url, name = address(subject["slug"]), first_said.in_text(subject)
    rows = subject.get("latest") or []
    entries = []
    for r in rows:
        who = first_said.opening(first_said.on_the(r))
        title = f"{who} on {name}, {long_date(r['date'])}"
        # Its own page when it has no time to open at, so every entry has a link.
        link = r["link"] or url
        entries.append(
            f"<entry><id>{_e(url)}#{_e(r['id'])}</id>"
            f"<title>{_e(title)}</title>"
            f'<link href="{_e(link)}"/><updated>{_e(r["date"])}T00:00:00Z</updated>'
            f"<author><name>{_e(who)}</name></author>"
            f"<summary>“{_e(r['quote'])}” ({_e(r['title'])}, {_e(clock(r['t']))})</summary></entry>")
    newest = rows[0]["date"] if rows else subject["shows"][-1]["date"]
    return ('<?xml version="1.0" encoding="utf-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom">'
            f"<id>{_e(url)}</id><title>{_e(first_said.opening(name))} on the shows, "
            "Market Bubble Search</title>"
            f'<link href="{_e(url)}"/><link rel="self" href="{_e(url)}/feed.xml"/>'
            f"<updated>{_e(newest)}T00:00:00Z</updated>\n" + "\n".join(entries) + "\n</feed>\n")


_DOES = {"exit": "sold or left it", "target": "gave a target", "pick": "picked it",
         "holding": "said they hold it"}


def _calls_html(subject: dict) -> str:
    """What the hosts said to do with it, newest first."""
    rows = [c for c in reversed(subject.get("calls") or []) if c.get("quote")][:CALLS_SHOWN]
    if not rows:
        return ""
    out = ["<h2>What the hosts said to do with it</h2>"]
    for c in rows:
        stamp = " ".join(str(c.get("timestamp") or "").split())
        time = _time_html(stamp, stamp, None, str(c.get("link") or ""))
        does = "bet against it" if c.get("stance") == "short" else _DOES.get(c.get("kind"), "")
        facts = [first_said.opening(does)] if does else []
        if c.get("price_then"):
            facts.append(f"it was at {first_said.money(c['price_then'])}")
        out.append(f'<div class="topic">{time}<div><p class="when"><b>{_e(c.get("speaker"))}</b> '
                   f'<span>{_e(long_date(c.get("date")))}</span></p>'
                   f'<blockquote>“{_e(c["quote"])}”</blockquote>'
                   + (f'<p class="about">{_e(" · ".join(facts))}</p>' if facts else "")
                   + "</div></div>")
    out.append('<p class="more"><a href="/calls">Every call, and what each has done since</a></p>')
    return "\n".join(out)


def _price_line(subject: dict, price: float | None, on: str | None) -> str:
    then = first_said.leaders(subject)[0].get("price")
    if not then or not price:
        return ""
    since = first_said.moved_words(first_said.moved(then, price))
    return (f'<p class="lead price">It closed at <b>{_e(first_said.money(then))}</b> that day and was '
            f'<b>{_e(first_said.money(price))}</b> on {_e(long_date(on))}'
            + (f": {_e(since)}." if since else ".") + "</p>")


def share_text(subject: dict) -> str:
    return f"{question(subject)}\n\n{first_said.headline(subject)}"


def render_subject(template: str, subject: dict, begins: dict, *, price: float | None = None,
                   price_on: str | None = None, has_page=lambda _: False,
                   beside: list[dict] | None = None) -> str:
    """One subject's page."""
    asked, said = question(subject), first_said.headline(subject)
    first = first_said.leaders(subject)
    url = address(subject["slug"])
    name = first_said.in_text(subject)
    kind = dict(first_said.KINDS).get(subject["kind"], "")
    plate = " · ".join(["<b>Who said it first</b>"]
                       + [_e(p) for p in (kind, subject["symbol"]) if p])
    rows = "\n".join(_row_html(r, any(r is f for f in first), price, has_page)
                     for r in subject["shows"])
    others = "\n".join(f'<a href="/first/{_e(s["slug"])}">{_e(s["name"])}</a>' for s in beside or [])
    intent = ("https://x.com/intent/post?text=" + quote(share_text(subject), safe="")
              + "&url=" + quote(url, safe=""))
    return fill(template, {
        "title": _e(f"{asked} | Market Bubble Search"),
        "description": _e(_cut(f"{said} Every show's first mention, dated, quoted and linked to the "
                               "second.", 220)),
        "og_title": _e(asked),
        "url": _e(url),
        "image": _e(f"{SITE}/og/first/{subject['slug']}.png?v=2"),
        "plate": plate,
        "question": _e(asked),
        "headline": _e(said),
        "price": _price_line(subject, price, price_on),
        "ask": _e("/home?q=" + quote(f"What was said about {name}?", safe="")),
        "name": _e(name),
        "share": _e(intent),
        "rows": rows,
        "latest": _latest_html(subject, has_page),
        "calls": _calls_html(subject),
        "starts": _e(first_said.starts_note(subject["shows"], begins)),
        "beside": others,
    })


def render_index(template: str, subjects: list[dict], recordings: int, through: str) -> str:
    """Every subject, by kind, each with who had it first."""
    sections = []
    for kind, label in first_said.KINDS:
        shelf = sorted((s for s in subjects if s["kind"] == kind), key=lambda s: s["name"].lower())
        if not shelf:
            continue
        rows = []
        for s in shelf:
            first = first_said.leaders(s)
            who = first_said.listed([first_said.on_the(r) for r in first])
            named = " ".join([s["name"], s["symbol"], *s.get("also", [])]).lower()
            symbol = f' <i>{_e(s["symbol"])}</i>' if s["symbol"] and s["symbol"] != s["name"] else ""
            rows.append(f'<a class="row" href="/first/{_e(s["slug"])}" data-name="{_e(named)}">'
                        f'<b>{_e(s["name"])}{symbol}</b>'
                        f'<span>{_e(first_said.opening(who))}</span>'
                        f'<span class="day">{_e(long_date(first[0]["date"]))}</span></a>')
        sections.append(f'<section><h2>{_e(label)} <span>{len(shelf)}</span></h2>\n'
                        + "\n".join(rows) + "\n</section>")
    return fill(template, {"sections": "\n".join(sections), "count": str(len(subjects)),
                           "recordings": f"{recordings:,}", "through": _e(long_date(through))})


_FILLER = re.compile(r"(?:(?:um+|uh+|and|so|but|like|you know|i mean)\b[\s,]*)+", re.I)
_STUTTER = re.compile(r"(\S+)\s+(?=\1\s)", re.I)


def near_the_name(row: dict, before: int = 90, words: int = 6) -> str:
    """The quote from the sentence that says the name, or from a few words
    before it when the transcript has no full stop close by. A card shows
    three lines, and the name used to come in the second or third."""
    text, at = row["quote"], (row.get("mark") or [0])[0]
    lead = text[:at]
    ends = [m.end() for m in re.finditer(r"[.?!]\s+", lead)]
    if ends and at - ends[-1] <= before:
        start, cut = ends[-1], ""
    elif at <= 40:
        return text
    else:
        starts = [m.start() for m in re.finditer(r"\S+", lead)]
        start, cut = starts[-words] if len(starts) > words else 0, "\u2026"
    while skip := (_FILLER.match(text, start, at) or _STUTTER.match(text, start, at)):
        start, cut = skip.end(), "\u2026"
    return (cut if start else "") + text[start:]


def card_words(subject: dict) -> tuple[str, str, str, str]:
    """What goes on a share card: the question, who had it, the day, and
    the words."""
    first = first_said.leaders(subject)
    who = first_said.listed([first_said.on_the(r) for r in first])
    return (question(subject), first_said.opening(who), long_date(first[0]["date"]),
            near_the_name(first[0]))
