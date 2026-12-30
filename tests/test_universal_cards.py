"""One share card per archive page, and nothing on any of them goes stale.

Four of the six cards were wrong when this replaced them: The Record's said
30 recordings with 35 live and no CZ, the Musk card 11 recordings to 2025
with 14 to 2026, the front door 1,832 hours with 1,967. An archive that
grows every morning cannot have a card redrawn every morning, so the cards
carry what a page is and one question it answers, never a count.
"""

import re
import struct
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = (ROOT / "demo" / "og-universal-card.html").read_text()
SITE = "https://search.lexthedev.com"

# page file -> the card image it shares
PAGES = {"home.html": "og-home.png", "podcast.html": "og-broadcast.png",
         "mcg.html": "og-mcg.png", "elon.html": "og-musk.png",
         "finance.html": "og-finance.png", "threadguy.html": "og-threadguy.png",
         "calls.html": "og-calls.png", "posts.html": "og-posts.png",
         "elon-posts.html": "og-elon-posts.png",
         "guests.html": "og-guests.png", "rasmr.html": "og-rasmr.png",
         "early.html": "og-early.png", "firsts.html": "og-first.png",
         "episodes.html": "og-episodes.png", "polymarket.html": "og-polymarket.png",
         "how-it-works.html": "og-how.png"}


def entries():
    block = TEMPLATE.split("var PAGES = {")[1].split("\n  };")[0]
    return dict(re.findall(r"\n    (\w+): \{(.*?)\}(?=,\n    \w+: \{|\s*$)", block, re.S))


def test_every_archive_page_has_an_entry():
    assert set(entries()) == {"home", "podcast", "mcg", "elon", "finance", "threadguy",
                              "calls", "posts", "elonposts", "guests", "rasmr", "early",
                              "first", "episodes", "polymarket", "how"}


@pytest.mark.parametrize("name", ["home", "podcast", "mcg", "elon", "finance", "threadguy",
                                  "calls", "posts", "elonposts", "guests", "rasmr", "early",
                                  "first", "episodes", "polymarket", "how"])
def test_no_card_carries_a_number_that_can_go_stale(name):
    body = entries()[name]
    words = " ".join(re.findall(r'(?:room|head|sub): "([^"]*)"', body))
    assert not re.search(r"\d", words), f"{name}: {words}"


def test_the_posts_card_does_not_promise_a_second():
    # A post has a date. There is no second in it to jump to.
    assert 'promise: "quoted and dated"' in entries()["posts"]
    assert 'promise: "quoted and dated"' in entries()["elonposts"]


def test_no_em_dashes_in_the_copy():
    assert "—" not in TEMPLATE


@pytest.mark.parametrize("page, png", PAGES.items())
def test_every_page_shares_its_own_card_with_both_tags_together(page, png):
    html = (ROOT / "demo" / page).read_text()
    og = re.search(r'property="og:image" content="([^"]+)"', html).group(1)
    tw = re.search(r'name="twitter:image" content="([^"]+)"', html).group(1)
    assert og == tw, "twitter:image left behind shows the old card on X"
    assert og.startswith(f"{SITE}/demo/{png}?v="), og


@pytest.mark.parametrize("png", sorted(set(PAGES.values())))
def test_every_card_is_rendered_at_twice_the_scraper_size(png):
    head = (ROOT / "demo" / png).read_bytes()[:24]
    width, height = struct.unpack(">II", head[16:24])
    assert (width, height) == (2400, 1260), png


def test_the_renderer_draws_every_page_from_the_one_template():
    renderer = (ROOT / "scripts" / "make_og_image.mjs").read_text()
    for name, png in [("home", "og-home.png"), ("podcast", "og-broadcast.png"),
                      ("mcg", "og-mcg.png"), ("elon", "og-musk.png"),
                      ("finance", "og-finance.png"), ("threadguy", "og-threadguy.png"),
                      ("calls", "og-calls.png"), ("posts", "og-posts.png"),
                      ("elonposts", "og-elon-posts.png"),
                      ("guests", "og-guests.png"), ("rasmr", "og-rasmr.png"),
                      ("early", "og-early.png"), ("first", "og-first.png"),
                      ("episodes", "og-episodes.png"), ("polymarket", "og-polymarket.png"),
                      ("how", "og-how.png")]:
        assert f'universal("{name}", "{png}")' in renderer


def shared_pages() -> list[str]:
    """Every address somebody might post: what the sitemap lists, the search
    boxes, and the pages that are up but not linked yet."""
    from app import main, seo

    return sorted({*(f"/demo/{file}" for file, _ in seo.PAGES), *(f"/embed/{show}" for show in main._EMBEDS),
                   "/", "/home", "/marketbubble", "/first", "/first/hyperliquid", "/episodes",
                   "/polymarket", "/early", "/calls", "/threadguy/calls", "/guests"})


@pytest.mark.parametrize("path", shared_pages())
def test_a_link_posted_on_x_has_an_image(path):
    """22 Dec 2026: the /embed boxes and /polymarket went out with none, and
    X shows a bare address for those."""
    import html as text

    from fastapi.testclient import TestClient

    from app import main

    client = TestClient(main.app)
    page = client.get(path, headers={"host": "search.lexthedev.com"})
    assert page.status_code == 200, path
    tags = dict(re.findall(r'<meta (?:property|name)="((?:og|twitter):[^"]+)" content="([^"]*)"', page.text))
    assert tags.get("twitter:card") == "summary_large_image", path
    assert tags.get("og:title") and tags.get("og:description"), path
    image = text.unescape(tags["twitter:image"])
    assert image == text.unescape(tags["og:image"]) and image.startswith(SITE + "/"), path
    picture = client.get(image.removeprefix(SITE))
    assert picture.status_code == 200 and picture.headers["content-type"] == "image/png", image
    width, height = struct.unpack(">II", picture.content[16:24])
    assert (width, height) in {(2400, 1260), (1200, 630)} and len(picture.content) < 5_000_000, image
