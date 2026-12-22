"""A show's search as a box on that show's own site. app/main.py serves it
at /embed/<show>, and it is the one page here another site may frame."""

import re

import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app)


@pytest.mark.parametrize("show", sorted(main._EMBEDS))
def test_every_show_has_one_and_it_asks_that_show_only(client, show):
    r = client.get(f"/embed/{show}")
    assert r.status_code == client.head(f"/embed/{show}").status_code == 200
    name, page, endpoint, example, _ = main._EMBEDS[show]
    assert "{{" not in r.text and "}}" not in r.text
    assert f'var ENDPOINT = "{endpoint}"' in r.text and f"Ask {name} anything" in r.text
    assert f'href="https://search.lexthedev.com{page}"' in r.text and example in r.text
    # Both the question and the page behind it are addresses that exist.
    routes = {getattr(route, "path", "") for route in main.app.routes}
    assert endpoint in routes and page in routes


def test_any_site_may_frame_it_and_no_site_may_frame_anything_else(client):
    assert "frame-ancestors *;" in client.get("/embed/mcg").headers["content-security-policy"]
    for path in ("/home", "/demo/mcg.html", "/first", "/demo/embed.html"):
        policy = client.get(path).headers["content-security-policy"]
        assert "frame-ancestors 'self'" in policy and "*;" not in policy, path


def test_nothing_from_the_address_reaches_the_page(client):
    r = client.get("/embed/mcg", params={"theme": '"><script>alert(1)</script>'})
    assert 'data-theme="dark"' in r.text and "alert(1)" not in r.text
    assert 'data-theme="light"' in client.get("/embed/mcg?theme=light").text
    assert client.get("/embed/nothing").status_code == 404


def test_it_is_kept_out_of_search(client):
    assert re.search(r'<meta name="robots" content="noindex">', client.get("/embed/mcg").text)
