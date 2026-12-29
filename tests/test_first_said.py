"""Who said it first: which questions it takes, what it answers, what the
pages say, and that no row ships that nobody read."""

import io
import json
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from app import first_pages as fp
from app import first_said as fs
from app import main, seo
from app import traffic as tr
from app.answer_cache import AnswerCache

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_first as bf  # noqa: E402

SHIPPED = json.loads((ROOT / "data" / "first_said.json").read_text())
SUBJECTS = json.loads((ROOT / "data" / "first_subjects.json").read_text())
VERDICTS = json.loads((ROOT / "data" / "first_verdicts.json").read_text())
MENTIONS = json.loads((ROOT / "data" / "first_mentions.json").read_text())
PAGE = (ROOT / "demo" / "first.html").read_text()
LIST = (ROOT / "demo" / "firsts.html").read_text()
SEEKS = re.compile(r"https://x\.com/i/broadcasts/[A-Za-z0-9]{6,20}\?t=\d{1,6}"
                   r"|https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}&t=\d{1,6}s")


def row(show, day, at, ident="dQw4w9WgXcQ", on="", price=None, quote="i like zcash here"):
    return {"show": show, "on": on, "id": ident, "title": f"A {show} recording", "date": day,
            "t": at, "quote": quote, "mark": [7, 12], "recordings": 3, "price": price,
            "link": f"https://www.youtube.com/watch?v={ident}&t={int(at)}s",
            "plays": (ident, int(at))}


def zcash(*rows, **more):
    return {"slug": "zcash", "name": "Zcash", "in_text": "Zcash", "symbol": "ZEC", "kind": "token",
            "also": ["z cash"], "listing": "ZEC-USD", "unread": [], "calls": [],
            "last": [400.0, "2026-12-21"], "shows": list(rows), **more}


ANSEM = row("ansem", "2024-03-01", 1117.4, "aaaaaaaaaaa", on="UpOnly", price=20.0)
TG = row("threadguy", "2025-10-02", 909.0, "bbbbbbbbbbb", price=100.0)
MCG = row("mcg", "2025-10-14", 13760.0, "ccccccccccc", price=250.0)
BEGINS = {"threadguy": "2023-12-16", "mcg": "2025-08-16", "ansem": "2021-12-01"}


@pytest.fixture
def client():
    return TestClient(main.app)


# --- which questions are this one ---------------------------------------------------

@pytest.mark.parametrize("asked,slug,shows", [
    ("who first talked about Hyperliquid and when", "hyperliquid", ()),
    ("who was early on fartcoin", "fartcoin", ()),
    ("who was the first person to mention pump.fun?", "pump-fun", ()),
    ("which show mentioned Venice first", "venice", ()),
    ("what was the first mention of bitcoin", "bitcoin", ()),
    ("who said it first: solana", "solana", ()),
    ("who called $ZEC first", "zcash", ()),
    ("first time anyone said bittensor on air", "bittensor", ()),
    ("when did ansem first mention HYPE", "hyperliquid", ("ansem", "podcast")),
    ("when did ansem\u2019s show first mention HYPE", "hyperliquid", ("ansem", "podcast")),
    ("when did threadguy first talk about zcash?", "zcash", ("threadguy",)),
    ("When did Elon first mention dogecoin?", "dogecoin", ("elon",)),
    ("when did Market Bubble first cover Nvidia", "nvidia", ("podcast",)),
    # the coin named after him, and him
    ("when was ansem coin first mentioned", "ansem-coin", ()),
    ("who first mentioned $ANSEM", "ansem-coin", ()),
    ("who first talked about the clarity act", "clarity-act", ()),
])
def test_a_question_about_who_was_first_is_taken(asked, slug, shows):
    subject, named = fs.read_question(asked, SUBJECTS)
    assert (subject["slug"], named) == (slug, shows)


@pytest.mark.parametrize("asked", [
    "", "first", "who first", "who first talked about foobarcoin",
    # a claim, a trade and a year: the date a name was first said is a
    # wrong answer to each of them
    "who first said bitcoin would hit 100k", "when did ansem first buy solana",
    "who was early on solana memecoins in 2023",
    # two subjects, two shows
    "who first talked about solana or ethereum", "did threadguy or ansem mention zcash first",
    "what does ansem think about hype", "why did rasmr sell all his HYPE?",
    "When did Fink change his mind on Bitcoin?", "what did ansem first say", "zcash first",
    "who said ansem was the first to call solana",
])
def test_anything_else_is_left_to_the_search(asked):
    assert fs.read_question(asked, SUBJECTS) is None


def test_every_subject_is_found_by_its_own_name_and_by_nothing_elses():
    """Two subjects answering to one name would send its question to
    neither, or to the wrong one."""
    for s in SUBJECTS:
        for name in [s["name"], *s["also"]]:
            found = fs.read_question(f"who first talked about {name}?", SUBJECTS)
            assert found is not None, name
            assert found == (s, ()), name


# --- the answer -----------------------------------------------------------------------

def test_the_answer_gives_the_earliest_then_every_other_show_in_order():
    text, rows = fs.answer(zcash(ANSEM, TG, MCG), BEGINS)
    assert text == (
        "The earliest recording we have that names Zcash is an episode of UpOnly with Ansem, "
        "March 1, 2024 (18:37).\n\n"
        "Then: ThreadGuy, October 2, 2025 (15:09); MCG Live, October 14, 2025 (3:49:20).")
    assert rows == [ANSEM, TG, MCG]


def test_a_named_show_is_answered_first_and_the_others_after():
    text, rows = fs.answer(zcash(ANSEM, TG, MCG), BEGINS, ("mcg",))
    assert text.startswith("The earliest MCG Live recording we have that names Zcash is from "
                           "October 14, 2025 (3:49:20).")
    assert "The earliest on any show is an episode of UpOnly with Ansem, March 1, 2024 (18:37)." in text
    assert rows == [MCG, ANSEM, TG]


def test_the_show_that_had_it_first_is_told_so():
    text, _ = fs.answer(zcash(ANSEM, TG), BEGINS, ("ansem", "podcast"))
    assert text.startswith("The earliest recording with Ansem on it that names Zcash is an episode of "
                           "UpOnly with Ansem, ")
    assert "No other show we have said it sooner." in text and "on any show" not in text


def test_two_shows_on_one_day_are_a_tie():
    same = {**MCG, "date": TG["date"]}
    text, _ = fs.answer(zcash(TG, same), BEGINS)
    assert "Zcash first comes up on October 2, 2025, the same day on ThreadGuy (15:09) and " \
           "MCG Live (3:49:20)." in text
    assert fs.headline(zcash(TG, same)) == "ThreadGuy and MCG Live the same day, October 2, 2025."


def test_a_show_that_never_said_it_is_not_confused_with_one_nobody_has_read():
    text, _ = fs.answer(zcash(ANSEM, TG), BEGINS, ("rasmr",))
    assert text.startswith("I found no clear mention of Zcash in the rasmr recordings we have.")
    assert fs.answer(zcash(ANSEM, TG, unread=["rasmr"]), BEGINS, ("rasmr",)) is None


def test_a_mention_at_the_very_start_of_an_archive_says_so():
    """Hyperliquid is on rasmr's second recording here. He was live before
    that, so it is not evidence of when he first said it."""
    early = {**TG, "date": "2023-12-20"}
    assert fs.starts_note([early], BEGINS) == (
        "Our recordings of ThreadGuy start on December 16, 2023, "
        "so an earlier mention there may be missing.")
    assert fs.starts_note([ANSEM, TG], BEGINS) == ""
    # Market Bubble is here from its first episode.
    assert fs.starts_note([row("podcast", "2026-05-01", 5)], {"podcast": "2026-05-01"}) == ""


def test_an_answer_from_one_archive_says_it_is_one_archive():
    note = fs.one_show_note("who first said bitcoin would hit 100k", "ThreadGuy")
    assert note == "This is from ThreadGuy alone, so another show may have said it sooner."
    for asked in ("when did ansem first buy solana", "why is zcash up", "who is ansem",
                  "who did threadguy call first"):
        assert fs.one_show_note(asked, "ThreadGuy") == ""


def test_the_person_is_named_only_when_somebody_looked():
    """Hyperliquid's first was Joe McCann talking and Ansem listening."""
    episode = row("ansem", "2024-01-02", 3383.0, on="Lightspeed")
    assert fs.on_the(episode) == "an episode of Lightspeed with Ansem"
    assert fs.on_the({**episode, "by": "Joe McCann"}) == "Joe McCann on Lightspeed"
    assert fs.on_the({**MCG, "by": "Vibhu"}) == "Vibhu on MCG Live"
    assert fs.on_the({**TG, "by": "ThreadGuy"}) == "ThreadGuy"
    shipped = {s["slug"]: s["shows"][0] for s in main._first_board()[0]}
    assert fs.on_the(shipped["hyperliquid"]) == "Joe McCann on Lightspeed"


def test_the_records_guest_is_not_credited_with_the_words():
    """Bitcoin's first is a Stanford interviewer putting it to Jamie Dimon,
    and the page said "The Record (Jamie Dimon)"."""
    asked = row("tradfi", "2017-11-09", 706.18, on="Jamie Dimon")
    assert fs.on_the(asked) == "an episode of The Record with Jamie Dimon"
    assert fs.on_the({**asked, "on": ""}) == "The Record"
    assert fs.on_the({**asked, "by": "Jamie Dimon"}) == "Jamie Dimon"
    subject = next(s for s in main._first_board()[0] if s["slug"] == "bitcoin")
    assert fs.headline(subject) == ("An episode of The Record with Jamie Dimon, November 9, 2017.")


def test_asked_about_ansem_it_says_whether_it_was_him():
    both = ("ansem", "podcast")
    text, _ = fs.answer(zcash({**ANSEM, "by": "Ansem"}, TG), BEGINS, both)
    assert text.startswith("The earliest we have Ansem himself naming Zcash is on UpOnly, "
                           "March 1, 2024 (18:37).")
    text, _ = fs.answer(zcash({**ANSEM, "by": "Cobie"}, TG), BEGINS, both)
    assert text.startswith("The earliest recording with Ansem on it that names Zcash is an episode of "
                           "UpOnly with Ansem, March 1, 2024 (18:37), and it was Cobie who said it.")
    text, _ = fs.answer(zcash({**ANSEM, "by": "Cobie"}, TG), BEGINS)
    assert text.startswith("The first we have on record naming Zcash is Cobie on UpOnly, ")


def test_no_dash_or_brace_in_anything_it_writes():
    for s in SHIPPED["subjects"]:
        said = fs.headline(s) + fs.answer(s, SHIPPED["begins"])[0]
        assert not re.search(r"[\u2013\u2014{}]", said), s["slug"]


@pytest.mark.parametrize("value,said", [
    (64250.4, "$64,250"), (412.5, "$412.50"), (1.0, "$1.00"), (0.5, "$0.500"),
    (0.0123456, "$0.0123"), (0.00000812, "$0.00000812"), (None, ""), (0, "")])
def test_money(value, said):
    assert fs.money(value) == said


@pytest.mark.parametrize("then,now,said", [
    (20, 30, "up 50% since"), (30, 20, "down 33% since"), (20, 400, "20x since"),
    (100, 100.2, "level since"), (None, 5, ""), (5, None, "")])
def test_what_it_did_since(then, now, said):
    assert fs.moved_words(fs.moved(then, now)) == said


def test_a_price_that_cannot_be_the_same_asset_is_not_used():
    s = zcash(ANSEM)
    assert fs.priced(s, 410.0, "2026-12-22") == (410.0, "2026-12-22")
    assert fs.priced(s, 0.4, "2026-12-22") == (400.0, "2026-12-21")
    assert fs.priced(s, None, None) == (400.0, "2026-12-21")
    assert fs.priced(zcash(ANSEM, last=None), None, None) == (None, None)


# --- finding the words -----------------------------------------------------------------

def lines(*said):
    return [{"t": float(i * 10), "text": text} for i, text in enumerate(said)]


def test_the_first_mention_is_the_first_in_time_whatever_order_the_lines_are_in():
    """Cached passages are in no order. Forty-two of the first two hundred
    and fifty-four quotes were a later mention than the recording's first."""
    heard = lines("good morning everyone", "zcash is moving", "and bitcoin", "zcash again")
    made = bf.mention(r"\bz[- ]?cash\b", "x", list(reversed(heard)), [], -1)
    assert made["t"] == 10.0 and made["quote"].startswith("good morning everyone zcash is moving")


def test_a_name_split_over_two_lines_is_found_where_it_starts():
    made = bf.mention(r"\bz[- ]?cash\b", "x", lines("i am buying z", "cash today"), [], -1)
    assert made["t"] == 0.0


def test_a_mention_read_as_something_else_is_passed_over():
    heard = lines("a jupiter mission", "nothing", "swap it on jupiter")
    assert bf.mention(r"\bjupiter\b", "x", heard, [], 0)["t"] == 20.0
    assert bf.mention(r"\bjupiter\b", "x", heard, [], 20) is None


def test_a_quote_is_placed_in_another_transcript_of_the_same_show():
    heard = lines("so we start with the news of the day", "my conviction is really high on zee cash",
                  "because privacy matters more than people think", "anyway next topic is stocks")
    quote = "my conviction is really high on zcash because privacy matters more than people think"
    assert fs.second_of(quote, r"\bz[- ]?cash\b", heard) == 10.0
    assert fs.second_of("nothing like this was ever said by anybody here today",
                        r"\bzcash\b", heard) is None
    assert fs.second_of(quote, r"\bzcash\b", []) is None


def test_the_passages_are_put_back_in_order_from_their_ids(monkeypatch):
    import hashlib

    def passage(at, text):
        return {"id": hashlib.sha256(f"vid:{at}".encode()).hexdigest()[:32], "text": text}
    monkeypatch.setattr(bf.local_cache, "load_windows", lambda show, ident: [
        passage(62.5, "c\nd"), passage(0.0, "a\nb"), passage(31.04, "b\nc")])
    # and the line two of them share is there once
    assert bf.in_order.__wrapped__("mcg", "vid", 90.0) == [(0.0, "a\nb"), (31.04, "c"), (62.5, "d")]


def test_a_quote_from_a_passage_is_only_looked_for_where_the_passage_is(monkeypatch):
    """A question read out twice on ThreadGuy was placed at the second
    reading, seven minutes after the passage it came from."""
    asked = "can he answer about using zcash or monero"
    monkeypatch.setattr(bf, "captions", lambda video: [
        {"t": 909.0, "text": asked}, {"t": 1330.0, "text": f"{asked} today"}])
    made = bf.mention(r"\bzcash\b", "x", None, [(890.0, asked), (960.0, "something else")], -1)
    assert made["t"] == 909.0 and made["from"] == "captions" and made["quote"].startswith(asked)
    monkeypatch.setattr(bf, "captions", lambda video: [])
    assert bf.mention(r"\bzcash\b", "x", None, [(890.0, asked)], -1) is None


# --- what ships -------------------------------------------------------------------------

def test_a_newest_mention_is_the_transcripts_words_at_the_line_that_says_it(monkeypatch):
    """The token report had Meta's stock down as MetaDAO, and a symbol two
    things share. Only what the transcript says at that second is shown."""
    report = {"assets": [
        {"symbol": "ZEC", "name": "Zcash", "moments": [
            {"episode_id": "new", "start_seconds": 100, "kind": "analysis", "note": "Up a lot."},
            {"episode_id": "new", "start_seconds": 400, "kind": "mention", "note": "Named."},
            {"episode_id": "wrong", "start_seconds": 10, "kind": "analysis", "note": "Zcash is up."},
            {"episode_id": "old", "start_seconds": 0, "kind": "mention", "note": ""},
            {"episode_id": "gone", "start_seconds": 0, "kind": "mention", "note": "Deleted."}]},
        {"symbol": "ZEC", "name": "Zectopia", "moments": [
            {"episode_id": "other", "start_seconds": 5, "kind": "analysis", "note": "Zectopia."}]}]}
    monkeypatch.setattr(bf, "REPORTS", ("a report",))
    monkeypatch.setattr(bf, "_json", lambda path: report)
    said = {"new": {90: "so today", 110: "zcash is up a lot", 405: "zcash again"},
            "wrong": {10: "solana is up", 300: "zcash"},
            "old": {20: "what about zcash"}, "other": {5: "zcash zectopia"}}
    said = {i: [{"t": t, "text": text} for t, text in rows.items()] for i, rows in said.items()}
    about = {i: {"id": i, "show": "mcg", "on": "", "title": i, "date": day} for i, day in (
        ("new", "2026-12-02"), ("wrong", "2026-12-03"), ("old", "2026-12-01"), ("other", "2026-12-04"))}
    subject = {"slug": "zcash", "name": "Zcash", "also": [], "symbol": "ZEC", "said": r"\bzcash\b"}
    got = bf.latest([subject], about, lambda show, ident: said[ident])["zcash"]
    assert [(r["id"], r["t"]) for r in got] == [("new", 110.0), ("old", 20.0)]
    for r in got:
        a, b = r["mark"]
        assert r["quote"][a:b] == "zcash" and "note" not in r


def test_the_feed_is_an_atom_feed_a_reader_can_take():
    atom = "{http://www.w3.org/2005/Atom}"
    for subject in main._first_board()[0]:
        tree = ElementTree.fromstring(fp.feed(subject))
        entries = tree.findall(f"{atom}entry")
        assert len(entries) == len(subject["latest"])
        ids = [e.findtext(f"{atom}id") for e in entries]
        assert len(set(ids)) == len(ids), subject["slug"]
        for e in [tree, *entries]:
            assert e.findtext(f"{atom}title") and e.findtext(f"{atom}updated").endswith("Z")
            assert e.find(f"{atom}link").get("href").startswith("https://")


def test_the_feed_is_served_and_is_not_counted_as_somebody_reading(client):
    r = client.get("/first/zcash/feed.xml")
    assert r.status_code == client.head("/first/zcash/feed.xml").status_code == 200
    assert r.headers["content-type"].startswith("application/atom+xml")
    assert client.get("/first/nothing-here/feed.xml").status_code == 404
    # A feed reader asks every hour whether anybody is there or not.
    assert tr.FIRST.match("/first/zcash") and not tr.FIRST.match("/first/zcash/feed.xml")
    assert not tr.PAGES.match("/first/zcash/feed.xml")


def test_a_ticker_that_was_another_coin_is_only_used_from_the_day_it_was_not():
    """Yahoo's file for Celestia opens at $0.006 and is at $3.68 a day
    later: the first is another coin."""
    def bars(*closes):
        start = datetime(2025, 3, 7, tzinfo=UTC)
        return [(start + timedelta(days=i), None, c) for i, c in enumerate(closes)]
    assert bf.sound_from(bars(0.006, 0.006, 3.68, None, 3.5)) == date(2025, 3, 9)
    assert bf.sound_from(bars(7149.0, 298.0, 0.013, 0.012)) == date(2025, 3, 9)
    assert bf.sound_from(bars(1.0, 3.0, 9.0, 2.0)) is None


def test_no_shipped_price_is_from_before_a_tickers_own_coin():
    tia = {s["slug"]: s for s in main._first_board()[0]}["celestia"]
    assert all(r["price"] is None for r in tia["shows"] if r["date"] < "2025-03-09")


def test_every_row_that_ships_was_read_as_it_is():
    """The verdict is on the words and the second. A row whose either one
    changed since is waiting for somebody, not on the page."""
    read = VERDICTS["read"]
    for s in SHIPPED["subjects"]:
        for r in s["shows"]:
            said = MENTIONS[f"{s['slug']}|{r['id']}"]
            assert read[s["slug"]][r["show"]] == bf.read_as(r["id"], said), (s["slug"], r["id"])
            assert (r["quote"], r["t"]) == (said["quote"], said["t"])
            assert r["id"] not in VERDICTS["rejected"].get(s["slug"], {})


def test_every_quote_says_the_name_and_marks_it():
    said = {s["slug"]: s["said"] for s in SUBJECTS}
    for s in SHIPPED["subjects"]:
        for r in s["shows"]:
            a, b = r["mark"]
            assert re.fullmatch(said[s["slug"]], r["quote"][a:b], re.I), (s["slug"], r["quote"][a:b])


def test_the_rows_run_in_order_one_to_a_show():
    for s in SHIPPED["subjects"]:
        days = [r["date"] for r in s["shows"]]
        assert days == sorted(days) and days
        assert len({r["show"] for r in s["shows"]}) == len(days)


def test_every_shipped_time_can_be_opened_at_its_second():
    subjects, _ = main._first_board()
    assert len(subjects) == len(SHIPPED["subjects"]) > 100
    for s in subjects:
        for r in s["shows"]:
            if fs.his_own(r["on"]):
                # X opens a posted video from the start, whatever the link says.
                assert re.fullmatch(r"https://x\.com/\w+/status/\d+", r["link"]) and not r["plays"]
                continue
            assert SEEKS.fullmatch(r["link"]), (s["slug"], r["show"], r["id"])


def test_a_new_row_nobody_has_read_never_becomes_the_first(tmp_path, monkeypatch, capsys):
    """A recording added later can be the earliest of all. Until it is
    read the page keeps what it said; it does not promote the next row and
    it does not disappear."""
    import asyncio

    subject = {"slug": "zcash", "name": "Zcash", "symbol": "ZEC", "kind": "token",
               "said": r"\bzcash\b", "also": [], "listing": ""}
    kept = zcash(ANSEM, TG)
    files = {"SUBJECTS": [subject], "MENTIONS": {
                 "zcash|new": {"t": 5.0, "quote": "zcash early", "from": "lines"},
                 "zcash|bbbbbbbbbbb": {"t": 909.0, "quote": "i like zcash here", "from": "lines"}},
             "VERDICTS": {"read": {"zcash": {"threadguy": "bbbbbbbbbbb@909"}}, "rejected": {}},
             "OUT": {"subjects": [kept], "prices": {}}}
    for name, body in files.items():
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(body))
        monkeypatch.setattr(bf, name, path)
    monkeypatch.setattr(bf, "recordings", lambda: [
        {"show": "rasmr", "id": "new", "title": "t", "date": "2020-01-01", "on": ""},
        {"show": "threadguy", "id": "bbbbbbbbbbb", "title": "t", "date": "2025-10-02", "on": ""}])
    monkeypatch.setattr(bf, "scan_all", lambda: [
        ("zcash", "rasmr", "2020-01-01", "new"), ("zcash", "threadguy", "2025-10-02", "bbbbbbbbbbb")])
    monkeypatch.setattr(bf, "calls_on", lambda symbol: [])
    monkeypatch.setattr(sys, "argv", ["build_first.py", "--offline"])
    asyncio.run(bf.main())
    built = json.loads((tmp_path / "OUT.json").read_text())["subjects"]
    assert [r["id"] for r in built[0]["shows"]] == ["aaaaaaaaaaa", "bbbbbbbbbbb"]
    assert "READ THIS ONE, it may be the first: zcash" in capsys.readouterr().out


# --- the pages ---------------------------------------------------------------------------

def test_a_page_says_the_answer_and_every_row_without_a_script():
    page = fp.render_subject(PAGE, zcash(ANSEM, TG), BEGINS, price=400.0, price_on="2026-12-21")
    assert "{{" not in page
    assert "<h1>Who talked about Zcash first?</h1>" in page
    assert "An episode of UpOnly with Ansem, March 1, 2024." in page
    assert "It closed at <b>$20.00</b> that day and was <b>$400.00</b> on December 21, 2026: 20x since." in page
    assert "“i like <b>zcash</b> here”" in page
    assert page.count('class="tag"') == 1
    assert re.findall(r"<script[^>]*>", page) == ['<script src="/demo/episode.js" defer>',
                                                  '<script src="/demo/seen.js" defer>']
    assert f'<link rel="canonical" href="{seo.SITE}/first/zcash">' in page
    assert f'content="{seo.SITE}/og/first/zcash.png?v=2"' in page
    assert "noindex" not in page


def test_nothing_from_a_transcript_or_a_title_becomes_markup():
    bad = {**TG, "quote": '<script>x</script> zcash "&', "mark": [19, 24],
           "title": '"><img src=x onerror=alert(1)>', "on": "<b>"}
    call = {"date": "2026-10-08", "speaker": "<i>", "stance": "long", "kind": "pick",
            "quote": "<script>", "link": "javascript:alert(1)", "timestamp": "1:00", "price_then": 2}
    page = fp.render_subject(PAGE, zcash(bad, calls=[call], symbol="<s>"), BEGINS)
    body = page[page.index("<body>"):]
    assert "<img" not in body and "<script>" not in body and "<i>" not in body and "<s>" not in body
    assert "javascript:" not in page
    assert "&lt;script&gt;x&lt;/script&gt; <b>zcash</b> &quot;&amp;" in page


def test_a_time_plays_here_and_the_broadcast_on_x_is_beside_it():
    on_x = {**TG, "link": "https://x.com/i/broadcasts/1dxYlaZbXWQJX?t=911"}
    page = fp.render_subject(PAGE, zcash(on_x), BEGINS)
    assert 'data-yt="bbbbbbbbbbb" data-at="909"' in page
    assert 'href="https://x.com/i/broadcasts/1dxYlaZbXWQJX?t=911"' in page and "Watch on X" in page
    assert "Watch on X" not in fp.render_subject(PAGE, zcash(TG), BEGINS)


def test_his_own_video_shows_its_time_as_text_and_links_the_post():
    own = {**row("ansem", "2026-10-28", 252.0, "x-2115418459765113280", on="Ansem on X"),
           "link": "https://x.com/blknoiz06/status/2115418459765113280", "plays": None}
    page = fp.render_subject(PAGE, zcash(own), BEGINS)
    assert '<span class="at off">4:12</span>' in page
    assert ">Open the post on X</a>" in page and "Ansem&#x27;s own video on X" in page


def test_every_shipped_page_renders():
    subjects, shipped = main._first_board()
    for s in subjects:
        price, on = fs.priced(s, None, None)
        page = fp.render_subject(PAGE, s, shipped["begins"], price=price, price_on=on)
        assert "{{" not in page and not re.search(r">\s*None\b|\$None", page), s["slug"]
        assert page.count('<div class="topic">') >= len(s["shows"])


def test_the_list_links_every_page_and_carries_the_names_people_type(client):
    page = client.get("/first").text
    for s in SHIPPED["subjects"]:
        assert f'href="/first/{s["slug"]}"' in page
    assert re.search(r'href="/first/dogwifhat" data-name="[^"]*\bwif\b', page)
    assert "{{" not in page and f"<b>{len(SHIPPED['subjects'])} coins, stocks and ideas</b>" in page


def test_the_pages_are_served_with_get_and_head(client):
    for path in ("/first", "/first/hyperliquid"):
        assert client.get(path).status_code == client.head(path).status_code == 200
        assert "X-Robots-Tag" not in client.get(path).headers
    for path in ("/first/nothing-here", "/first/<script>", "/first/HYPERLIQUID"):
        r = client.get(path)
        assert r.status_code == 404 and "script>" not in r.text and len(r.text) < 500
    for name in ("first.html", "firsts.html"):
        r = client.get(f"/demo/{name}", follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == "/first"


def test_the_other_hosts_send_a_page_to_the_one_address(client):
    r = client.get("/first/zcash", headers={"host": "concierge.lexthedev.com"}, follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == f"{seo.SITE}/first/zcash"
    assert client.get("/firstly", headers={"host": "concierge.lexthedev.com"},
                      follow_redirects=False).status_code == 404


def test_the_same_thing_as_data(client):
    listed = client.get("/v1/first").json()
    assert len(listed["subjects"]) == len(SHIPPED["subjects"])
    one = client.get("/v1/first/hyperliquid").json()
    assert one["name"] == "Hyperliquid" and one["shows"][0]["date"] == listed["subjects"][
        [s["slug"] for s in listed["subjects"]].index("hyperliquid")]["date"]
    assert all(r["quote"] and r["timestamp"] for r in one["shows"])
    assert client.get("/v1/first/nothing").status_code == 404


@pytest.mark.parametrize("quote, name, opens", [
    # no full stop close by: a few words before the name, without the stutter
    ("l2s like these are actually really they're good experiences right there's there's there's "
     "exchanges out there like hyper liquid that I mean it's great", "hyper liquid",
     "\u2026there's exchanges out there like hyper liquid that"),
    # a sentence that starts close by is kept whole
    ("kind of rules around it. I think like one of the reasons that pump.fun has been doing well",
     "pump.fun", "I think like one of the reasons that pump.fun"),
    # its throat clearing is not, and the card says something was left out
    ("We printed money. But um people confuse debasement with inflation", "debasement",
     "\u2026people confuse debasement"),
    # already near the front: untouched
    ("so i like zcash here", "zcash", "so i like zcash here"),
    ("zcash", "zcash", "zcash"),
])
def test_a_card_opens_on_the_name(quote, name, opens):
    at = quote.index(name)
    got = fp.near_the_name({"quote": quote, "mark": [at, at + len(name)]})
    assert got.startswith(opens)
    assert quote.endswith(got.lstrip("\u2026")), "only ever starts later, never changes a word"


def test_every_card_still_has_the_name_in_its_words():
    for s in json.loads((ROOT / "data" / "first_said.json").read_text())["subjects"]:
        row = fs.leaders(s)[0]
        start, end = row["mark"]
        words = fp.card_words(s)[3]
        assert row["quote"][start:end] in words[:140], s["slug"]


def test_the_card_is_a_picture_and_is_not_drawn_twice(client):
    from PIL import Image
    r = client.get("/og/first/hyperliquid.png")
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).size == (1200, 630)
    again = client.get("/og/first/hyperliquid.png", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304
    assert client.get("/og/first/nothing.png").status_code == 404


def test_the_sitemap_has_the_list_and_every_subject(client):
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    found = {u.findtext("s:loc", "", ns) for u in
             ElementTree.fromstring(client.get("/sitemap.xml").text).findall("s:url", ns)}
    assert {f"{seo.SITE}/first", *(fp.address(s["slug"]) for s in SHIPPED["subjects"])} <= found


def test_every_subject_view_is_counted_in_one_row():
    t = tr.Traffic(index=None, salt="s", dimension=4)
    for path in ("/first/zcash", "/first/solana/", "/first", "/first/a/b"):
        t.page(path, "1.2.3.4", "Mozilla/5.0 Safari", None)
    assert dict(t._day()["pages"]) == {"/first/*": 2, "/first": 1}
    assert t.seen("/first/zcash", "1.2.3.4", "Mozilla/5.0 Safari")


def test_the_front_door_and_the_menu_link_it():
    assert '<a href="/first">Who said it first</a>' in (ROOT / "demo" / "home.html").read_text()
    assert '"/first"' in (ROOT / "demo" / "nav.js").read_text()
    assert "search.lexthedev.com/first" in (ROOT / "demo" / "llms.txt").read_text()


# --- the front door ------------------------------------------------------------------------

class Never:
    """An archive that must not be asked."""

    async def retrieve(self, *a, **k):
        raise AssertionError("the search was asked")

    search = with_newer = retrieve


@pytest.fixture
def no_search(monkeypatch):
    for key, *_ in main._ROOMS:
        monkeypatch.setattr(main.app.state, key, Never(), raising=False)
    monkeypatch.setitem(main.app.dependency_overrides, main.get_answers,
                        lambda: AnswerCache(max_entries=0))


def test_the_front_door_answers_it_without_a_search_or_a_model(client, no_search):
    r = client.post("/v1/search", json={"query": "who first talked about Hyperliquid and when"})
    body = r.json()
    assert r.status_code == 200
    assert body["archive"] == {"key": "first", "label": "every show we have",
                               "href": "/first/hyperliquid"}
    assert re.match(r"The (earliest recording we have that names|first we have on record naming) "
                    r"Hyperliquid is ", body["answer"])
    assert [h["published_at"] for h in body["hits"]] == sorted(h["published_at"] for h in body["hits"])


def test_the_stream_says_the_same_in_the_shape_the_page_reads(client, no_search):
    asked = {"query": "who first talked about Hyperliquid and when"}
    whole = client.post("/v1/search", json=asked).json()
    said = client.post("/v1/search/stream", json=asked).text
    events = [dict(line.split(": ", 1) for line in block.splitlines())
              for block in said.strip().split("\n\n")]
    assert [e.get("event") for e in events] == ["rooms", "hits", None, "done"]
    assert json.loads(events[0]["data"]) == {"archive": whole["archive"], "considered": []}
    assert json.loads(events[1]["data"]) == whole["hits"]
    assert json.loads(events[2]["data"]) == {"text": whole["answer"]}


def test_every_time_in_an_answer_has_the_passage_it_plays():
    """demo/cite.js links a time only to a passage that covers it."""
    subjects, shipped = main._first_board()
    for s in subjects:
        text, rows = fs.answer(s, shipped["begins"])
        stamps = {h["timestamp"] for h in fs.hits(rows)}
        assert set(re.findall(r"\((\d[\d:]*)\)", text)) == stamps
        assert all(h["deep_link"].startswith("https://") for h in fs.hits(rows))


def test_a_file_that_cannot_be_read_leaves_the_front_door_as_it_was(monkeypatch):
    monkeypatch.setattr(main, "_FIRST_BOARD", None)
    monkeypatch.setattr(main, "_FIRST_FILE", ROOT / "data" / "not_there.json")
    assert main._first_answer("who first talked about Hyperliquid") is None
    assert TestClient(main.app).get("/first").status_code == 503


def test_the_page_draws_it_without_a_scoreboard():
    home = (ROOT / "demo" / "home.html").read_text()
    assert 'room.key === "first"' in home and "see the whole timeline" in home

