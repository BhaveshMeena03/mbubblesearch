"""MCG and ThreadGuy clips cut from the X replay.

On 9 Dec 2026 YouTube refused every section fetch, from the Mac and
through CLIP_PROXY, while X served the same seconds. Where a recording
also went out on X, the clip is cut there: the page asks in YouTube
seconds and the url, the captions and the times move to X's clock.
"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app import mcg_on_x
from tests.test_mcg_clip import FakeIndexHolder, FakeService

ROOT = Path(__file__).resolve().parent.parent
LIVE = "https://x.com/i/broadcasts/1rGmqpQNRrwGy"


def _pairs(monkeypatch, pairs):
    monkeypatch.setattr(mcg_on_x, "_clip_pairs", lambda: pairs)


# ─── which stretch, which offset ──────────────────────────────────────────

def test_one_offset_holds_for_the_whole_show(monkeypatch):
    _pairs(monkeypatch, {"vid": {"broadcast": LIVE, "offset": -4}})
    assert mcg_on_x.twin("vid", 100, 130) == (LIVE, -4)
    assert mcg_on_x.has_twin("vid")


def test_a_clip_inside_one_stretch_gets_that_stretch(monkeypatch):
    _pairs(monkeypatch, {"vid": {"broadcast": LIVE, "sections": [
        {"from": 0, "to": 3090, "offset": 0},
        {"from": 3155, "to": None, "offset": -5}]}})
    assert mcg_on_x.twin("vid", 100, 130) == (LIVE, 0)
    assert mcg_on_x.twin("vid", 3060, 3090) == (LIVE, 0)
    assert mcg_on_x.twin("vid", 3200, 3230) == (LIVE, -5), "open last stretch"


def test_a_clip_across_the_jump_or_in_the_gap_has_no_twin(monkeypatch):
    _pairs(monkeypatch, {"vid": {"broadcast": LIVE, "sections": [
        {"from": 0, "to": 3090, "offset": 0},
        {"from": 3155, "to": None, "offset": -5}]}})
    assert mcg_on_x.twin("vid", 3080, 3110) is None
    assert mcg_on_x.twin("vid", 3100, 3130) is None


@pytest.mark.parametrize("pair", [
    {"broadcast": "https://x.com/i/status/1", "offset": 0},
    {"broadcast": LIVE + "/../evil", "offset": 0},
    {"broadcast": LIVE},
    {"broadcast": LIVE, "offset": None},
    {"broadcast": LIVE, "offset": True},
    {"broadcast": LIVE, "offset": "4"},
    {"broadcast": LIVE, "sections": [{"from": 0, "offset": "x"}]},
    {"broadcast": LIVE, "sections": [{"offset": 0}]},
    {"broadcast": LIVE, "sections": "nonsense"},
])
def test_a_broken_pair_is_no_twin(monkeypatch, pair):
    _pairs(monkeypatch, {"vid": pair})
    assert mcg_on_x.twin("vid", 10, 40) is None
    assert mcg_on_x.twin("nope", 10, 40) is None


def test_a_broken_pair_is_not_offered_a_button(monkeypatch):
    for pair in ({"broadcast": "https://x.com/i/status/1", "offset": 0},
                 {"broadcast": LIVE}, {"broadcast": LIVE, "offset": True},
                 {"broadcast": LIVE, "offset": None}):
        _pairs(monkeypatch, {"vid": pair})
        assert not mcg_on_x.has_twin("vid")


def test_threadguy_and_mcg_pairs_are_both_read():
    for name in ("mcg", "threadguy"):
        path = ROOT / "data" / f"{name}_broadcast_links.json"
        if not path.exists():
            pytest.skip(f"no {path.name} in this checkout")
        some = next(iter(json.loads(path.read_text())))
        assert mcg_on_x.has_twin(some), name


def test_replies_still_do_not_link_threadguy_through_on_x():
    """The ThreadGuy table is for clips. on_x reads its own files, so this
    change moves no reply link."""
    path = ROOT / "data" / "threadguy_broadcast_links.json"
    if not path.exists():
        pytest.skip("no ThreadGuy pairs in this checkout")
    some = next(iter(json.loads(path.read_text())))
    link = f"https://www.youtube.com/watch?v={some}&t=100s"
    assert mcg_on_x.on_x(link) == link


# ─── the routes ───────────────────────────────────────────────────────────

SEGMENTS = [{"t": 10.0, "text": "a line"}, {"t": 14.0, "text": "another"},
            {"t": 3200.0, "text": "after the jump"}]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main_module, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(main_module.mcg_transcript, "rebuild",
                        lambda *a, **kw: [dict(s) for s in SEGMENTS])
    main_module._mcg_clip_episodes.clear()
    main_module.clip_rate_limit._buckets.clear()
    with TestClient(main_module.app) as c:
        c.app.state.clips = FakeService()
        c.app.state.mcg = FakeIndexHolder()
        c.app.state.threadguy = FakeIndexHolder()
        yield c
    main_module.clip_rate_limit._buckets.clear()
    main_module._mcg_clip_episodes.clear()


def _first(shelf):
    rows = shelf()
    if not rows:
        pytest.skip("no shelf in this checkout")
    return rows[0]


@pytest.mark.parametrize("archive,shelf", [
    ("mcg", main_module._mcg_episodes),
    ("threadguy", main_module._threadguy_episodes),
])
def test_a_paired_recording_is_cut_from_x(client, monkeypatch, archive, shelf):
    row = _first(shelf)
    _pairs(monkeypatch, {row["id"]: {"broadcast": LIVE, "offset": -4}})
    body = client.post(f"/v1/{archive}/clip", json={
        "episode_id": row["id"], "start": 10, "end": 40}).json()
    assert body["status"] == "queued" and body["seconds"] == 30.0

    episode, start, end = client.app.state.clips.submitted[0]
    assert (start, end) == (6.0, 36.0)
    assert episode["url"] == LIVE and episode["platform"] == "x"
    assert [s["t"] for s in episode["segments"]] == [6.0, 10.0, 3196.0]
    assert episode["segments"][1]["text"] == "another", "the words go with it"
    # The rebuilt captions are cached in YouTube seconds; the cut is a copy.
    cached = main_module._mcg_clip_episodes[(archive, row["id"])][1]
    assert cached["url"] == row.get("url", "") and cached["segments"][0]["t"] == 10.0


def test_a_clip_from_the_start_does_not_ask_x_for_a_second_before_zero(
        client, monkeypatch):
    row = _first(main_module._mcg_episodes)
    _pairs(monkeypatch, {row["id"]: {"broadcast": LIVE, "offset": -4}})
    client.post("/v1/mcg/clip", json={"episode_id": row["id"], "start": 0, "end": 30})
    _, start, end = client.app.state.clips.submitted[0]
    assert (start, end) == (0.0, 30.0), "same length, never negative"


def test_a_clip_across_the_clock_jump_stays_on_youtube(client, monkeypatch):
    row = _first(main_module._threadguy_episodes)
    _pairs(monkeypatch, {row["id"]: {"broadcast": LIVE, "sections": [
        {"from": 0, "to": 3090, "offset": 0},
        {"from": 3155, "to": None, "offset": -5}]}})
    client.post("/v1/threadguy/clip", json={
        "episode_id": row["id"], "start": 3080, "end": 3110})
    episode, start, end = client.app.state.clips.submitted[0]
    assert (start, end) == (3080.0, 3110.0)
    assert episode["url"] == row.get("url", "") and episode["platform"] == "youtube"


def test_inside_the_second_stretch_it_takes_that_offset(client, monkeypatch):
    row = _first(main_module._threadguy_episodes)
    _pairs(monkeypatch, {row["id"]: {"broadcast": LIVE, "sections": [
        {"from": 0, "to": 3090, "offset": 0},
        {"from": 3155, "to": None, "offset": -5}]}})
    client.post("/v1/threadguy/clip", json={
        "episode_id": row["id"], "start": 3200, "end": 3230})
    episode, start, end = client.app.state.clips.submitted[0]
    assert (start, end) == (3195.0, 3225.0) and episode["url"] == LIVE


def test_an_unpaired_recording_is_left_as_it_was(client, monkeypatch):
    row = _first(main_module._mcg_episodes)
    _pairs(monkeypatch, {})
    client.post("/v1/mcg/clip", json={"episode_id": row["id"], "start": 10, "end": 40})
    episode, start, end = client.app.state.clips.submitted[0]
    assert (start, end) == (10.0, 40.0) and episode["platform"] == "youtube"


def test_the_length_limits_are_checked_in_either_clock(client, monkeypatch):
    row = _first(main_module._mcg_episodes)
    _pairs(monkeypatch, {row["id"]: {"broadcast": LIVE, "offset": 300}})
    r = client.post("/v1/mcg/clip", json={"episode_id": row["id"], "start": 0, "end": 600})
    assert r.status_code == 400


# ─── the shelves and the pages ────────────────────────────────────────────

@pytest.mark.parametrize("archive,shelf", [
    ("mcg", main_module._mcg_episodes),
    ("threadguy", main_module._threadguy_episodes),
])
def test_the_shelf_says_which_recordings_can_be_clipped(client, archive, shelf):
    if not shelf():
        pytest.skip("no shelf in this checkout")
    rows = client.get(f"/v1/{archive}/episodes").json()
    assert all(isinstance(r["on_x"], bool) for r in rows)
    assert {r["episode_id"] for r in rows if r["on_x"]} == \
        {r["id"] for r in shelf() if mcg_on_x.has_twin(r["id"])}


@pytest.mark.parametrize("name", ["mcg", "threadguy"])
def test_the_page_offers_a_clip_only_where_x_has_the_replay(name):
    page = (ROOT / "demo" / f"{name}.html").read_text()
    card = page.split("function cardFor(h){")[1].split("\n  function lay(")[0]
    assert "cb.hidden = !(ON_X && ON_X[h.episode_id]);" in card
    # Built from the shelf, and every card already drawn is told.
    loaded = page.split(f'fetch("/v1/{name}/episodes")')[1]
    assert "if (e.on_x) ON_X[e.episode_id] = true;" in loaded
    assert loaded.index("clipsShown();") < loaded.index("drawDays(list);")
