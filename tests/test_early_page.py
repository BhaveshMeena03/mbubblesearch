"""The who-was-early page and the two routes it reads."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PAGE = (ROOT / "demo" / "early.html").read_text()

BOARD = {
    "built_at": "2026-12-02T00:00:00+00:00",
    "tokens": [
        {"symbol": "KLED", "name": "Kled AI", "mint": "1zJX", "order": ["threadguy", "mcg"],
         "first_show": "threadguy", "tied_first": [],
         "shows": {"threadguy": {"date": "2025-06-04", "now": -48.0, "peak": 185.8, "d7": -3.3, "d30": -39.7},
                   "mcg": {"date": "2025-08-16", "now": -15.1, "peak": 366.3, "d7": 34.8, "d30": 7.4}}},
    ],
}
CHARTS = {"built_at": "2026-12-02T00:00:00+00:00", "charts": {"KLED": [[1748995200, 0.0204], [1749081600, 0.021]]}}


def shipped(tmp_path, monkeypatch):
    import app.main as main

    board, charts = tmp_path / "early.json", tmp_path / "early_charts.json"
    board.write_text(json.dumps(BOARD))
    charts.write_text(json.dumps(CHARTS))
    monkeypatch.setattr(main, "_EARLY_BOARD", board)
    monkeypatch.setattr(main, "_EARLY_CHARTS", charts)
    return main


def test_the_board_route_adds_the_headline_numbers(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    main = shipped(tmp_path, monkeypatch)
    with TestClient(main.app) as client:
        reply = client.get("/v1/early")
        assert reply.status_code == 200
        body = reply.json()
        assert [t["symbol"] for t in body["tokens"]] == ["KLED"]
        assert body["summary"]["tokens"] == 1 and body["summary"]["below"] == 1
        assert [r["show"] for r in body["shows"]] == ["podcast", "mcg", "threadguy", "rasmr"]
        assert {r["show"]: r["first"] for r in body["shows"]}["threadguy"] == 1


def test_a_board_that_is_not_there_is_a_503(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main

    monkeypatch.setattr(main, "_EARLY_BOARD", tmp_path / "nothing.json")
    with TestClient(main.app) as client:
        assert client.get("/v1/early").status_code == 503


def test_every_chart_comes_in_one_request(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    main = shipped(tmp_path, monkeypatch)
    with TestClient(main.app) as client:
        reply = client.get("/v1/early/charts")
        assert reply.status_code == 200 and reply.json() == {"charts": CHARTS["charts"]}
    # and the page asks for them that way, not one token at a time
    assert 'fetch(API + "/v1/early/charts")' in PAGE
    assert '"/chart")' not in PAGE


def test_opening_many_tokens_is_never_refused(tmp_path, monkeypatch):
    # a visitor clicking through twenty tokens and reloading a few times
    from fastapi.testclient import TestClient

    main = shipped(tmp_path, monkeypatch)
    main._early_rate_limit._buckets.clear()
    with TestClient(main.app) as client:
        codes = [client.get("/v1/early").status_code for _ in range(4)]
        codes += [client.get("/v1/early/charts").status_code for _ in range(4)]
    assert codes == [200] * 8


def test_a_chart_that_did_not_load_says_so_and_can_be_retried():
    assert "The price history did not load." in PAGE and "data-retry" in PAGE
    assert "CHARTS_FAILED = false;" in PAGE


def test_the_chart_route_knows_only_tickers_on_the_board(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    main = shipped(tmp_path, monkeypatch)
    with TestClient(main.app) as client:
        assert client.get("/v1/early/KLED/chart").json() == {"symbol": "KLED", "chart": CHARTS["charts"]["KLED"]}
        # however it is typed
        assert client.get("/v1/early/kled/chart").json()["symbol"] == "KLED"
        assert client.get("/v1/early/NOPE/chart").status_code == 404
        assert client.get("/v1/early/a%20b/chart").status_code == 404
        assert client.get("/v1/early/..%2F..%2Fenv/chart").status_code == 404


def test_the_page_is_reachable_at_its_short_address():
    from fastapi.testclient import TestClient

    import app.main as main

    with TestClient(main.app) as client:
        moved = client.get("/early", follow_redirects=False)
        assert moved.status_code == 301 and moved.headers["location"] == "/demo/early.html"
        assert client.get("/demo/early.html").status_code == 200


def test_the_page_is_launched_and_reads_only_its_own_board():
    """Out of hiding on 7 Dec 2026: indexed at one address, in the sitemap,
    and on the front door with its own numbers."""
    from app import seo

    assert "noindex" not in PAGE.split("</head>")[0]
    assert '<link rel="canonical" href="https://search.lexthedev.com/demo/early.html">' in PAGE
    assert seo.canonical("early.html") == "https://search.lexthedev.com/demo/early.html"
    assert seo.robots_header("/demo/early.html") is None
    assert "<loc>https://search.lexthedev.com/demo/early.html</loc>" in seo.sitemap_xml()
    assert 'fetch(API + "/v1/early")' in PAGE
    assert "/v1/calls" not in PAGE and "/v1/threadguy" not in PAGE


def test_the_front_door_shows_the_board_with_the_boards_own_numbers():
    home = (ROOT / "demo" / "home.html").read_text()
    card = home.split('class="tool t-early"')[1].split('class="tool t-x"')[0]
    assert home.count('href="/early"') == 2 and 'id="eledger"' in card
    assert '<a class="go" href="/early">' in card
    # Coingecko's prices are on the card, so its credit is too, as a link.
    assert 'href="https://www.coingecko.com/en/api?utm_source=marketbubblesearch&utm_medium=referral"' in card
    assert "powered by Coingecko API</a>" in card
    # And in the menu every page carries.
    assert '{ href: "/early",            name: "Who was early" }' in (ROOT / "demo" / "nav.js").read_text()
    # Read from the board when the card is nearly on screen, never typed in.
    filler = home.split('getElementById("eledger")')[1].split("})();")[0]
    assert 'fetch("/v1/early")' in filler and "IntersectionObserver" in filler
    assert "s.below" in filler and "s.priced" in filler and "s.median_now" in filler
    assert not re.search(r"\d{2,}", card), "a number typed into the card goes stale"
    # Text from the board is set as text, never as markup.
    assert "innerHTML = t." not in filler and "innerHTML = m." not in filler


def test_data_is_escaped_and_links_are_checked():
    assert "function esc(" in PAGE and "function safeUrl(" in PAGE
    for value in ("m.note", "t.name", "t.symbol", "t.mint"):
        assert f"esc({value})" in PAGE, value
    assert "safeUrl(m.watch || m.link)" in PAGE
    assert "esc(m.said)" in PAGE
    # The post text is the one place a raw field is joined to a string: it is
    # percent-encoded whole, and the link it becomes is escaped where it is used.
    post = PAGE[PAGE.index("function postUrl(t){"):PAGE.index("function tokenBody(t){")]
    assert 'return "https://x.com/intent/post?text=" + encodeURIComponent(text);' in post
    assert "esc(postUrl(t))" in PAGE
    # nothing else from the board goes into the page without esc()
    rest = PAGE.replace(post, "")
    assert not re.search(r"\+ ?(?:m|t|f|r)\.(?:note|name|title|symbol|twitter|said|image) ?\+", rest)


def test_logos_come_only_from_coingeckos_hosts_and_fail_quietly():
    assert "coin-images\\.coingecko\\.com|assets\\.coingecko\\.com|assets\\.geckoterminal\\.com" in PAGE
    assert "referrerpolicy='no-referrer'" in PAGE
    assert 'document.addEventListener("error"' in PAGE
    # no inline handlers written from data
    assert "onerror=" not in PAGE and "onclick=" not in PAGE


def test_the_tape_stops_for_people_who_asked_for_less_motion():
    text = " ".join(PAGE.split())
    assert "@media(prefers-reduced-motion:reduce){" in text
    assert ".tape .run{animation:none}" in text
    assert "tabindex='-1'" in PAGE and 'id="tape" aria-hidden="true"' in PAGE


def test_coingecko_is_credited_the_way_its_guide_asks():
    text = " ".join(PAGE.split())
    assert "powered by Coingecko API" in text
    assert "Onchain data provided by" in text and "GeckoTerminal</a>" in text
    assert 'href="https://www.coingecko.com/en/api?utm_source=marketbubblesearch&utm_medium=referral"' in text
    assert "/onchain/networks/solana/tokens/{address}/ohlcv" in text
    lowered = text.lower()
    for claim in ("partner", "collaboration", "endorsed", "official data"):
        assert claim not in lowered, claim


def test_the_top_credit_is_coingeckos_own_logo_linked_to_its_api():
    from scripts import serve_early

    link = re.search(r'<a class="by" href="([^"]+)"[^>]*>(.*?)</a>', PAGE, re.S)
    assert link and link.group(1).startswith("https://www.coingecko.com/en/api")
    assert "Price data provided by" in " ".join(link.group(2).split())
    image = re.search(r'<img src="/demo/coingecko-api\.svg" alt="Coingecko API" width="(\d+)"', link.group(2))
    assert image and int(image.group(1)) >= 155  # their smallest size on a screen

    status, kind, logo = serve_early.answer("/demo/coingecko-api.svg")
    assert status == 200 and kind == "image/svg+xml"
    drawing = logo.decode()
    assert drawing.startswith("<svg") and 'viewBox="0 0 1000 182"' in drawing
    for risky in ("<script", "href=", "<image", "<foreignObject", "onload"):
        assert risky not in drawing, risky


def test_a_market_bubble_mention_opens_the_x_player_at_its_second():
    players = json.loads((ROOT / "data" / "broadcast_links.json").read_text())
    board = json.loads((ROOT / "data" / "early.json").read_text())
    seen = 0
    for token in board["tokens"]:
        for m in token["shows"].values():
            if m["episode_id"] in players:
                assert m["watch"] == f"{players[m['episode_id']]}?t={round(m['start_seconds'])}", token["symbol"]
                seen += 1
    assert seen
    # and the link says X, whichever X address it carries
    assert '/^https:\\/\\/(x|twitter)\\.com\\//.test(href) ? "X" : "YouTube"' in PAGE


def test_the_page_says_it_is_not_advice_and_how_a_row_got_there():
    text = " ".join(PAGE.split())
    assert "Not advice" in text
    assert "A ticker alone decides nothing" in text
    assert "that day's close" in text and "to the minute" in text


def test_no_dashes_in_what_a_visitor_reads():
    visible = re.sub(r"<!--.*?-->|/\*.*?\*/|//[^\n]*", "", PAGE, flags=re.S)
    assert "—" not in visible and "–" not in visible


def test_the_shipped_board_matches_what_the_page_reads():
    board = json.loads((ROOT / "data" / "early.json").read_text())
    charts = json.loads((ROOT / "data" / "early_charts.json").read_text())["charts"]
    assert board["tokens"]
    for token in board["tokens"]:
        assert token["order"] and set(token["order"]) == set(token["shows"])
        assert token["symbol"] in charts
        assert not (token["first_show"] and token["tied_first"])
        assert len(charts[token["symbol"]]) >= 2, token["symbol"]
        assert all(p[1] > 0 for p in charts[token["symbol"]]), token["symbol"]
        for mention in token["shows"].values():
            assert mention["precision"] in ("minute", "day")
            assert mention["date"] >= token["first_pool"][:10]
            assert mention["watch"].startswith("https://")
            assert mention["said"], token["symbol"]
            if mention["price"] is None:
                assert all(mention.get(k) is None for k in ("d7", "d30", "peak", "now")), token["symbol"]
            else:
                assert mention["price"] > 0
                # nothing after the mention can be its best day if it was named at the top
                assert mention["peak"] is not None and mention["peak"] >= 0, token["symbol"]
                assert mention["peak_date"] >= mention["date"], token["symbol"]
            if mention["precision"] == "minute":
                assert mention["when"][:10] >= mention["date"], token["symbol"]


def test_the_readme_counts_are_the_boards_counts():
    import re

    board = json.loads((ROOT / "data" / "early.json").read_text())
    readme = (ROOT / "README.md").read_text()
    checked = board["checked"]
    mentions = sum(len(t["shows"]) for t in board["tokens"])
    assert re.search(rf"{checked['mentions_read']} were read and {checked['mentions_rejected']} thrown out", readme)
    # rounded down: the morning job can add a line somebody has read, and it
    # has no business editing the README
    said = re.search(r"That leaves over (\d+) tokens and over (\d+) first mentions", readme)
    assert 0 <= len(board["tokens"]) - int(said[1]) < 30
    assert 0 <= mentions - int(said[2]) < 60


NODE = shutil.which("node")


def run_page(tokens: list[dict], call: str) -> str:
    """The page's own script over these tokens, with just enough of a browser."""
    script = max(re.findall(r"<script>(.*?)</script>", PAGE, re.S), key=len)
    functions = script[script.index("var SHOWS"):]
    names = re.findall(r"^function (\w+)", functions, re.M)
    body = "\n".join(re.search(rf"^function {n}\([^\n]*}}$|^function {n}\(.*?^}}", functions, re.M | re.S)[0]
                     for n in names)
    fixed = "\n".join(re.findall(r"^var (?:SHOWS|MONTHS) = .*?;$", script, re.M | re.S))
    program = f"""{fixed}
var DATA = {{tokens: {json.dumps(tokens)}}}, put = {{}};
var document = {{getElementById: function(id){{ return put[id] = put[id] || {{}}; }}}};
var location = {{origin: "https://x.test", pathname: "/early"}};
{body}
process.stdout.write(String({call}));"""
    done = subprocess.run([NODE, "-e", program], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr[-800:]
    return done.stdout


def coin(symbol: str, now: float | None, peak: float, **more) -> dict:
    return {"symbol": symbol, "name": symbol, "mint": symbol * 8, "coingecko_id": "", "image": "", "price_now": 1.0,
            "first_pool": "2026-07-01T00:00:00Z", "liquidity_usd": 1.0, "holders": 1, "order": ["mcg"],
            "first_show": "mcg", "tied_first": [],
            "shows": {"mcg": {"episode_id": "ep", "date": "2026-07-01", "price": 1.0, "now": now, "peak": peak,
                              "d7": 1.0, "d30": 1.0, "watch": "", "said": "", "title": "t", "start_seconds": 1}}} | more


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_card_names_the_coin_ahead_of_it():
    # 22 Dec 2026: "still up the most" was DREGG at +356% with ANSEM at +3,734%
    ansem, dregg, bully = coin("ANSEM", 3734.0, 100674.0), coin("DREGG", 356.0, 900.0), coin("BULLY", -100.0, 5.0)
    cards = run_page([ansem, dregg, bully], "(finds(), put.finds.innerHTML)")
    assert "Biggest run after being named</span>" in cards
    assert "Still up the most, after ANSEM</span>" in cards
    assert "Fell the furthest</span>" in cards
    # when the first card's coin is not ahead, nothing is added
    fell = run_page([coin("ANSEM", -5.0, 100674.0), dregg, bully], "(finds(), put.finds.innerHTML)")
    assert "Still up the most</span>" in fell


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_coin_with_no_answer_says_so():
    quiet = coin("AICC", None, 5.0, price_now=None)
    assert "no trades in the last 3 days" in run_page([quiet], "tokenBody(DATA.tokens[0])")
    missed = run_page([quiet | {"missed_since": "2026-12-22"}], "tokenBody(DATA.tokens[0])")
    assert "no price from Coingecko today" in missed and "no trades" not in missed
    assert "NaN" not in missed and "undefined" not in missed and "null" not in missed


# --- the page on its own, for someone with no API keys ----------------------

def test_the_standalone_server_answers_the_same_routes_with_no_keys():
    from scripts import serve_early

    status, kind, body = serve_early.answer("/early")
    assert status == 200 and kind.startswith("text/html") and b"Who said it first" in body

    status, kind, body = serve_early.answer("/v1/early")
    got = json.loads(body)
    assert status == 200 and got["tokens"] and set(got) == {"built_at", "checked", "summary", "shows", "tokens"}

    symbol = got["tokens"][0]["symbol"]
    status, _, body = serve_early.answer("/v1/early/charts")
    assert status == 200 and symbol in json.loads(body)["charts"]
    status, _, body = serve_early.answer(f"/v1/early/{symbol.lower()}/chart")
    assert status == 200 and json.loads(body)["symbol"] == symbol
    assert serve_early.answer("/v1/early/NOPE/chart")[0] == 404

    status, kind, _ = serve_early.answer("/demo/ui.css")
    assert status == 200 and kind == "text/css"


def test_the_standalone_server_serves_nothing_outside_demo():
    from scripts import serve_early

    for path in ("/demo/../.env", "/demo/%2e%2e/.env", "/demo/../app/config.py", "/.env", "/data/early.json"):
        assert serve_early.answer(path)[0] == 404, path


def test_the_standalone_server_matches_the_real_route(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    from scripts import serve_early

    with TestClient(main.app) as client:
        real = client.get("/v1/early").json()
    assert json.loads(serve_early.answer("/v1/early")[2]) == real
