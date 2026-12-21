"""The front door, guarded where it is cheap to guard.

The page is the one surface that touches every archive at once, and it
renders straight from the /v1/search payload. That makes it quietly
fragile: rename a field on the endpoint and the page keeps loading, keeps
looking finished, and silently stops linking anywhere.

That is not hypothetical. The page was first written against a `url`
field the endpoint has never returned. Every result rendered, every
timestamp looked clickable, and not one of them opened anything. Nothing
in the suite noticed, because nothing in the suite read the page.

So these assert the contract from both ends: the endpoint still lists the
four rooms the page draws meters for, and the page still reads the field
names the endpoint actually sends.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.main import _ROOMS  # noqa: E402

PAGE = (ROOT / "demo" / "home.html").read_text()


def test_the_page_draws_a_meter_for_every_room_the_endpoint_serves():
    for key, _label, href in _ROOMS:
        assert f'k:"{key}"' in PAGE, f"no channel for {key}"
        assert f'href:"{href}"' in PAGE, f"{key} does not link to {href}"


def test_a_timestamp_reads_the_field_the_endpoint_sends():
    """`deep_link`, not `url`. The whole page hangs off this one name."""
    assert "h.deep_link" in PAGE
    assert "h.url" not in PAGE


def test_seconds_are_coerced_before_arithmetic():
    """start_seconds arrives as a string, so the embed start would read
    "1507.96" and YouTube would ignore it."""
    assert "Number(h.start_seconds)" in PAGE


def test_the_losing_archives_stay_on_the_page():
    """Routing is a judgement and is sometimes close. Showing only the
    winner would hide that, so the runners-up dim rather than disappear."""
    assert "considered" in PAGE
    assert "#chans.judged .chan{opacity:" in PAGE
    assert "display:none" not in PAGE.split("#chans.judged")[1][:400]


def test_no_em_dashes_in_the_copy():
    assert "—" not in PAGE


# The four below are the findings of an adversarial pass over the page,
# kept here because the browser battery that found them is not part of
# the suite and the failures it caught are all silent ones.


def test_a_failed_request_is_not_reported_as_an_empty_archive():
    """The endpoint sits behind four rate limiters and returns 503 when an
    archive is unloaded. Without an r.ok check the error body falls into
    render(), which finds no archive on it and tells the visitor that
    nothing in 1,187 hours matched. Being throttled and being unanswered
    must never read the same."""
    assert "if (!r.ok)" in PAGE
    assert "429:" in PAGE and "503:" in PAGE


def test_a_stalled_request_cannot_hang_the_button_forever():
    assert "AbortController" in PAGE
    assert "AbortError" in PAGE


def test_an_error_returns_the_board_to_rest():
    """Dimming the channels with no winner lit reads as broken rather
    than as an error, so trouble() puts them back to idle."""
    assert "function idle()" in PAGE
    assert 'classList.toggle("judged", !!winner)' in PAGE


def test_archive_text_cannot_push_the_page_sideways():
    """Titles, speaker names and transcript text all come from the
    archive, so none of their lengths are ours to assume. A flex child
    will not shrink below its content without min-width:0, and one long
    token was widening the page to 2089px inside a 375px viewport."""
    assert ".hit .row > *{min-width:0;overflow-wrap:anywhere}" in PAGE


def test_a_timestamp_is_reachable_without_a_mouse():
    assert 'tc.setAttribute("role", "button")' in PAGE
    assert 'tc.setAttribute("tabindex", "0")' in PAGE
    assert "tc.onkeydown" in PAGE
    assert "focus-visible" in PAGE


def test_only_one_recording_plays_at_a_time():
    assert "function stopPlaying(keepTicker){" in PAGE


def test_the_board_is_not_an_empty_instrument_at_rest():
    """Four rails with 'idle' written on them is a dashboard with nothing
    in it, which reads as unfinished rather than as ready. At rest the
    channels are a directory; the meters arrive with the first reading."""
    assert "#chans:not(.live) .bar{display:none}" in PAGE
    assert 'classList.add("live")' in PAGE
    # At rest each row says how big its archive is; that figure steps
    # aside for the score once there is one.
    assert "#chans.live .size{opacity:0" in PAGE


def test_the_page_shows_the_archive_rather_than_describing_it():
    """A search box on an empty page is a form, not a product, so the
    page carries what the shows actually talk about: every ticker they
    named, counted, with a recording and a second behind each one.

    The count and the moment travel together on purpose. A number with
    nothing to open is a claim the reader has to take on trust, and this
    page exists to not ask for that."""
    assert 'id="ranks"' in PAGE
    assert "var RANKS = [" in PAGE
    for field in ('"sym":', '"n":', '"vid":', '"at":', '"title":'):
        assert PAGE.count(field) >= 8, f"a ranked row is missing {field}"


def test_a_ranked_row_is_reachable_without_a_mouse():
    assert 'el.setAttribute("role", "button")' in PAGE
    assert "el.onkeydown" in PAGE


def test_a_recording_can_be_taken_fullscreen():
    """The embed carried no allowfullscreen, so the button inside the
    YouTube chrome was there and did nothing when pressed."""
    assert "f.allowFullscreen = true" in PAGE
    assert "allowfullscreen" in PAGE
    assert PAGE.count("fullscreen; picture-in-picture") >= 2


def test_switching_rows_fades_rather_than_snapping():
    """Rebuilding the block on every click flashed the whole stage away
    and back. It is built once and its contents are swapped behind a
    fade instead."""
    assert ".stage.on{opacity:1}" in PAGE
    assert "transition:opacity .3s var(--ease)" in PAGE
    assert "var fresh = st.hidden" in PAGE


def test_the_page_moves_in_one_language():
    """Half the page eased and half of it snapped. One easing token and
    two durations, so nothing moves in a way the rest of it does not."""
    assert "--ease:cubic-bezier(" in PAGE
    assert "--quick:" in PAGE and "--slow:" in PAGE
    # the answer used to appear instantly while everything around it moved
    assert "#out.shown{opacity:1;transform:none}" in PAGE
    assert 'classList.add("shown")' in PAGE
    # and a reader who asked for less motion still gets none of it
    assert "#out{transition:none;opacity:1;transform:none}" in PAGE


def test_an_answer_is_shown_even_in_a_background_tab():
    """The rise was triggered from requestAnimationFrame, which browsers
    do not run in a background tab. Switching away mid-search meant
    coming back to an answer that had arrived and would never appear.
    A forced reflow runs whether or not anybody is looking."""
    assert 'void $("out").offsetHeight' in PAGE
    assert "requestAnimationFrame(" not in PAGE  # the comment may name it


def test_hovering_a_ranked_row_does_not_move_the_rows_below_it():
    """The episode line was toggled from display:none on hover, which
    grew the row and shoved every row under it down. Hovering down the
    list made the whole thing jump. The line is always in the layout now
    and only its colour changes."""
    assert ".rank:hover .where,.rank.playing .where{color:var(--ink-3)}" in PAGE
    where = PAGE.split(".rank .where{")[1].split("}")[0]
    assert "display:none" not in where


def test_every_channel_card_points_at_a_real_archive():
    """They are the only way off this page, and a card that goes nowhere
    looks like a broken page rather than a missing route."""
    for _key, _label, href in _ROOMS:
        assert f'href:"{href}"' in PAGE
    assert PAGE.count('a.href = c.href') == 1


def test_the_hero_is_built_around_the_search_box():
    """A headline beside a rail of figures had no width that sat right:
    stretched, it left a hole down the middle; capped, it left one
    against the outside edge. The page is a search box, so the search
    box is the middle of it and everything lines up on that axis."""
    hero = PAGE.split(".hero{")[1].split("}")[0]
    assert "margin:0 auto" in hero and "text-align:center" in hero
    assert "heroGrid" not in PAGE          # the two column version is gone
    # the figures are a line under the search, not a column beside it
    assert ".scale{display:flex;justify-content:center" in PAGE


def test_the_demo_leads_with_the_question():
    """Bare quotes read fine and looked flat. The question is what turns
    three sentences somebody liked into a demonstration of the thing the
    page does, so it leads the card and the answer follows it."""
    assert 'id="moments"' in PAGE
    assert "var MOMENTS = [" in PAGE
    for field in ('q:"', 'said:"', 'who:"', 'vid:"', "at:"):
        assert PAGE.count(field) >= 3, f"a card is missing {field}"
    assert '.moment .q{' in PAGE


def test_the_sections_are_numbered_in_the_order_they_appear():
    """Inserting the demo above the ranking left two sections numbered
    01 for a while, which is the sort of thing only a reader notices."""
    for n, sel in (("01", "#asked-sect"), ("02", "#archive-sect"),
                   ("03", ".board"), ("04", "#more"), ("05", "#behaves")):
        assert f'{sel} h2::before{{content:"{n}"}}' in PAGE \
            or f'{sel} h2::before{{content:"{n}"}} ' in PAGE, f"{sel} is not {n}"


def test_the_answer_appears_under_the_question():
    """#out sat after the channels, so asking something rendered the
    answer down by the footer with nothing to say it had happened."""
    body = PAGE.split("<body>")[1]
    assert body.index('id="out"') < body.index('id="asked-sect"')
    assert body.index('id="out"') < body.index('id="ranks"')


def test_waiting_looks_like_waiting():
    """#out starts at opacity 0 and rises when the answer lands, so the
    loading line was being rendered invisibly: you asked, and until the
    answer came back nothing on the page changed at all."""
    assert 'classList.add("working")' in PAGE
    assert "#out.working .verdict::before" in PAGE
    # shown is added when the search starts, not only when it finishes
    ask = PAGE.split("function ask(question)")[1].split("function render")[0]
    assert 'classList.add("shown")' in ask


def test_the_stage_rebuilds_its_player_when_one_is_missing():
    """The frame was rebuilt only when the stage had never been opened.
    Starting a search calls stopPlaying(), which removes the frame and
    leaves the stage mounted, so every ranked row clicked after a search
    set src on nothing and silently did nothing."""
    assert 'st.hidden || !st.querySelector("iframe")' in PAGE


def test_the_deferred_swap_cannot_write_to_a_missing_player():
    """The fade defers the swap by 140ms. Anything that clears the player
    inside that window, which starting a search does, left the callback
    writing to null and throwing into the console."""
    assert "var frame = st.querySelector(\"iframe\");" in PAGE
    assert "if (!frame) { st.hidden = true; return; }" in PAGE


def test_nothing_that_must_be_seen_waits_on_an_animation():
    """A browser does not run transitions in a hidden tab, so anything
    whose visibility depends on one arrives stuck at its start value."""
    assert "#out.instant{transition:none}" in PAGE
    assert 'classList.toggle("instant", document.hidden)' in PAGE


def test_a_question_card_plays_underneath_rather_than_inside():
    """Inside its card the video was a third of the row wide, and the
    grid stretched the other two cards to its height, so two of three
    became tall empty boxes."""
    assert 'id="askstage"' in PAGE
    cards = PAGE.split("MOMENTS.forEach")[1].split("RANKS")[0]
    assert "play(el, m.vid, m.at)" not in cards
    assert 'getElementById("askstage")' in cards


def test_the_page_counts_the_archives_it_searches():
    """Five channels, five rooms in the fan out, and the copy said four.
    Six now, with rasmr, and the copy has to move with them."""
    assert len(_ROOMS) == 6
    assert "all six archives" in PAGE
    assert '<b id="sc-count">6</b><span>archives</span>' in PAGE
    assert "all four archives" not in PAGE and "all five archives" not in PAGE
    assert "six archives, one question" in PAGE.split("</title>")[0]


def test_the_figures_share_one_baseline():
    """The lead figure is set larger than the rest, and aligned to the top
    its label dropped below every other label in the row."""
    row = PAGE.split("  .scale{display:flex;")[1].split("}")[0]
    assert "align-items:flex-end" in row


def test_threadguy_is_everywhere_the_other_archives_are():
    """ThreadGuy went in as a channel card and nowhere else: not in the
    example questions, not among the question cards, not in the footer,
    not in the description and not on the share card, whose channel list
    stopped at four while the page said five."""
    assert 'k:"threadguy", q:' in PAGE                      # an example question
    assert 'vid:"2tMMfjBqgvo", at:563' in PAGE              # a question card
    assert 'href="/threadguy">ThreadGuy</a>' in PAGE         # the footer
    assert "ThreadGuy" in PAGE.split('name="description" content="')[1].split('"')[0]
    # The share card is the universal one now and names no archives, so
    # adding one never leaves it out of date. See test_universal_cards.


def test_rasmr_is_everywhere_the_other_archives_are():
    """Everywhere ThreadGuy went in: a channel card, an example question,
    a question card, the footer and the description, in his own colour."""
    assert re.search(r'k:"rasmr",\s+q:', PAGE)              # an example question
    assert 'vid:"A8Zo5iXul_8", at:39' in PAGE               # a question card
    assert 'href="/rasmr">rasmr</a>' in PAGE                 # the footer
    assert "rasmr" in PAGE.split('name="description" content="')[1].split('"')[0]
    assert "--rasmr:#d6ae63" in PAGE and 'rasmr:"--rasmr"' in PAGE


def test_five_question_cards_are_never_four_and_one():
    """auto-fit took four 320px columns on a wide screen and left the fifth
    alone on a row. Measured at 1500, 1024, 780 and 375 wide: five across,
    three and two, two and two with the fifth across the row, one each."""
    cards = re.findall(r'vid:"([\w-]{11})", at:(\d+)', PAGE)
    assert len(cards) == 5
    for rule in (
            "@media(min-width:860px){.moments{grid-template-columns:repeat(3,minmax(0,1fr))}}",
            "@media(min-width:1400px){.moments{grid-template-columns:repeat(5,minmax(0,1fr))}}",
            "@media(max-width:859px){.moment:last-child:nth-child(odd){grid-column:1/-1}}"):
        assert rule in PAGE, rule
    assert "<h2>Five questions, five answers</h2>" in PAGE


def test_a_redrawn_card_gets_a_new_url():
    """X caches a card image by its URL, so a new picture under the old
    name is the old picture to anybody who has already shared the page."""
    assert "og-home.png?v=6" in PAGE and "home?v=6" in PAGE


def test_the_threadguy_example_actually_routes_to_threadguy():
    """Picked on the live fan out. The Hyperliquid question also lands on
    ThreadGuy, but by 0.025 over Market Bubble, which is a coin toss, so
    it is not the one on the page."""
    tries = PAGE.split("var TRIES = [")[1].split("];")[0]
    assert "Sweetgreen chud wrap" in tries
    assert "ThreadGuy think of Hyperliquid" not in tries


def test_the_answer_starts_on_the_pages_left_edge():
    """Centred at 900px it hung 40px outside the search column on both
    sides and sat on the stats row with no gap."""
    out = PAGE.split("  #out{")[1].split("}")[0]
    assert "max-width" not in out and "auto" not in out
    assert "margin:64px 0 54px" in out


def test_every_question_card_has_the_frame_it_quotes():
    """Each card shows the picture at the second it cites, served from
    here. A card whose frame is missing would fall back to no picture,
    which is safe and still wrong, so the files are checked too."""
    cards = re.findall(r'vid:"([\w-]{11})", at:(\d+)', PAGE)
    assert len(cards) >= 4
    for vid, at in cards:
        frame = ROOT / "demo" / "moments" / f"{vid}-{at}.webp"
        assert frame.is_file(), frame
        assert frame.read_bytes()[8:12] == b"WEBP"
        assert frame.stat().st_size < 120_000, f"{frame.name} is heavy for a card"
    assert '"/demo/moments/" + m.vid + "-" + m.at + ".webp"' in PAGE


def test_what_the_site_does_besides_search_is_on_the_front_door():
    """The calls board, the token pages, clips, the bot and the API were
    all live and none of them was reachable from the page people land on."""
    more = PAGE.split('id="more"')[1].split("</section>")[0]
    for href in ("/calls", "/demo/assets.html", "/mcg/assets", "/threadguy/tokens",
                 "/early", "https://x.com/mbubbleSearch", "/llms.txt"):
        assert f'href="{href}"' in more, href
    assert 'target="_blank" rel="noopener"' in more
    assert '<a href="/calls">Calls board</a><a href="/early">Who was early</a>' in PAGE.split("<footer>")[1]
    assert "\u2014" not in more and "\u2013" not in more


def test_the_record_says_it_is_our_own_collection():
    """It reads like a show next to four shows, and it is not one."""
    assert "in a collection of our own rather than one show" in PAGE



def test_a_question_in_the_address_is_asked_and_asking_puts_it_there():
    """Copying the address shares the answer, and an episode's page sends a
    question here. A crawler gets the page without a model being asked."""
    assert 'new URLSearchParams(location.search).get("q")' in PAGE
    assert 'history.replaceState(null, "", "?q=" + encodeURIComponent(question))' in PAGE
    assert re.search(r"bot\|crawl\|spider.*test\(navigator\.userAgent\)\) ask\(shared\)", PAGE)


def test_a_shared_question_heads_its_own_card():
    from fastapi.testclient import TestClient

    from app.main import app
    page = TestClient(app).get('/demo/home.html?q=why "sell" <eth>').text
    assert page.count("/og/search.png?q=") == 2
    assert "&quot;sell&quot; &lt;eth&gt;" in page and "<eth>" not in page.split("<body")[0]
    assert page.count("Answered from six archives of transcripts") == 2
    plain = TestClient(app).get("/demo/home.html").text
    assert "/og/search.png" not in plain and "og-home.png" in plain


def test_market_bubble_is_never_linked_at_the_front_doors_own_address():
    demo = ROOT / "demo"
    for name in ("home.html", "mcg.html", "rasmr.html", "threadguy.html", "nav.js"):
        text = (demo / name).read_text()
        assert '<a href="/">Market Bubble</a>' not in text and 'href: "/",' not in text, name
