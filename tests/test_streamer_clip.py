"""Clips from a streamer's own archive (/zach).

Zach's tweet promised "the timestamp and clip", and his page only had the
timestamp. Same queue, same renderer, same limits as every other archive.
The captions come from the lines file the "every line that says it" list
is read from, so a clip never reads the index back.

Cut from the X replay: on 9 Dec 2026 YouTube refused every section fetch,
from the Mac and through the server's proxy, and X did not.
"""

import inspect
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from tests.test_mcg_clip import FakeService

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "demo" / "streamer.html").read_text()
WHO = sorted(main_module.STREAMERS)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main_module, "ffmpeg_available", lambda: True)

    def no_index(*args, **kwargs):
        raise AssertionError("a streamer clip read the index back")
    monkeypatch.setattr(main_module.mcg_transcript, "rebuild", no_index)
    main_module.clip_rate_limit._buckets.clear()
    with TestClient(main_module.app) as c:
        c.app.state.clips = FakeService()
        yield c
    main_module.clip_rate_limit._buckets.clear()


def test_the_48k_playbook_is_cut_from_the_x_replay_at_the_x_second(client):
    """17 Nov 2026, 40:02 on YouTube: the line the whole archive was built
    to find. X runs a second earlier on that stream."""
    body = client.post("/v1/streamer/zach/clip", json={
        "episode_id": "6rJ0Bb0kAAs", "start": 2399, "end": 2429}).json()
    assert body["status"] == "queued" and body["seconds"] == 30.0
    episode, start, end = client.app.state.clips.submitted[0]
    assert episode["url"] == "https://x.com/i/broadcasts/2KoeLlZOaQrNYe"
    assert (start, end) == (2398.0, 2428.0)
    assert episode["title"] == "GET YOURS FUNDS OFF BINANCE"
    # The captions moved with it, so they still sit under the words.
    near = " ".join(s["text"] for s in episode["segments"] if start <= s["t"] < end)
    assert "48,000" in near
    assert all(isinstance(s["t"], float) for s in episode["segments"])


def test_a_stream_that_was_never_on_x_is_cut_from_youtube(client):
    """15 Aug 2026 is from before he streamed on X. The page offers it no
    button while YouTube refuses the server; the route still tries."""
    client.post("/v1/streamer/zach/clip", json={
        "episode_id": "p35cuMncFA4", "start": 100, "end": 130})
    episode, start, end = client.app.state.clips.submitted[0]
    assert episode["url"] == "https://www.youtube.com/watch?v=p35cuMncFA4"
    assert (start, end) == (100.0, 130.0)


def test_a_clip_from_the_start_never_asks_x_for_a_negative_second(client):
    """31 Oct 2026: X runs four seconds earlier than YouTube."""
    client.post("/v1/streamer/zach/clip", json={
        "episode_id": "hxAigjqqF50", "start": 0, "end": 30})
    _, start, end = client.app.state.clips.submitted[0]
    assert (start, end) == (0.0, 30.0)


@pytest.mark.parametrize("who", WHO)
def test_every_stream_on_the_shelf_can_be_clipped(client, who):
    for row in main_module._streamer_episodes(who):
        main_module.clip_rate_limit._buckets.clear()
        r = client.post(f"/v1/streamer/{who}/clip", json={
            "episode_id": row["id"], "start": 60, "end": 90})
        assert r.status_code == 200, row["id"]


def test_a_stream_that_is_not_on_the_shelf_is_a_404(client):
    r = client.post("/v1/streamer/zach/clip", json={
        "episode_id": "nope", "start": 0, "end": 30})
    assert r.status_code == 404 and r.json()["detail"] == "No such episode."


def test_an_upload_kept_out_as_a_copy_is_a_404(client):
    """The shelf decides, not the lines file: km2hYrNcBzs is the second
    upload of the 6 Oct stream and is listed only as a copy."""
    r = client.post("/v1/streamer/zach/clip", json={
        "episode_id": "km2hYrNcBzs", "start": 0, "end": 30})
    assert r.status_code == 404


def test_a_streamer_that_is_not_here_is_a_404(client):
    r = client.post("/v1/streamer/nobody/clip", json={
        "episode_id": "6rJ0Bb0kAAs", "start": 0, "end": 30})
    assert r.status_code == 404 and r.json()["detail"] == "No such archive."
    assert client.get("/v1/streamer/nobody/clip/job123").status_code == 404
    assert client.get("/v1/streamer/nobody/clip/job123/file").status_code == 404


def test_the_same_limits_as_every_other_archive(client):
    r = client.post("/v1/streamer/zach/clip", json={
        "episode_id": "6rJ0Bb0kAAs", "start": 0, "end": 600})
    assert r.status_code == 400 and "between" in r.json()["detail"]
    r = client.post("/v1/streamer/zach/clip", json={
        "episode_id": "6rJ0Bb0kAAs", "start": 10, "end": 12})
    assert r.status_code == 400


def test_a_full_queue_says_so(client):
    client.app.state.clips = FakeService(depth=4)
    r = client.post("/v1/streamer/zach/clip", json={
        "episode_id": "6rJ0Bb0kAAs", "start": 2399, "end": 2429})
    assert r.status_code == 429 and r.headers["Retry-After"] == "120"


def test_without_a_renderer_the_route_is_honest(client, monkeypatch):
    monkeypatch.setattr(main_module, "ffmpeg_available", lambda: False)
    r = client.post("/v1/streamer/zach/clip", json={
        "episode_id": "6rJ0Bb0kAAs", "start": 2399, "end": 2429})
    assert r.status_code == 503


def test_it_is_on_the_clip_limiter_not_the_page_one(client):
    """A render costs minutes of CPU. The page's cheap reads have a roomy
    limiter of their own; a clip has the tight one every archive shares."""
    route = next(r for r in main_module.app.routes
                 if getattr(r, "path", "") == "/v1/streamer/{who}/clip")
    calls = [d.call for d in route.dependant.dependencies]
    assert main_module.clip_rate_limit in calls
    assert main_module._streamer_reads not in calls


def test_the_status_points_back_at_this_archive(client):
    client.app.state.clips.job.status = "done"
    assert client.get("/v1/streamer/zach/clip/job123").json()["url"] == \
        "/v1/streamer/zach/clip/job123/file"


def test_an_unknown_job_is_a_404(client):
    assert client.get("/v1/streamer/zach/clip/nojob").status_code == 404


def test_the_file_is_named_after_the_streamer(client, tmp_path):
    clip = tmp_path / "out.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    job = client.app.state.clips.job
    job.status, job.path = "done", clip
    r = client.get("/v1/streamer/zach/clip/job123/file")
    assert r.status_code == 200
    assert 'filename="zach-job123.mp4"' in r.headers["content-disposition"]


def test_the_download_name_cannot_be_set_by_the_caller():
    """The name comes from the address, and the address has to be one of
    ours. A free-form parameter would let anyone pick the file name."""
    assert set(inspect.signature(main_module.streamer_clip_file).parameters) == \
        {"who", "job_id", "request"}
    source = inspect.getsource(main_module.streamer_clip_file)
    assert source.index("    _streamer(who)") < source.index("return _clip_file(")


# --- the page ------------------------------------------------------------

def _function(name):
    return PAGE.split(f"function {name}(")[1].split("\n  function ")[0]


def test_the_list_and_the_cards_both_have_the_button():
    said = _function("drawSaid")
    assert "clipButton(" in said and 'box.className = "clipbox"' in said
    card = _function("cardFor")
    assert "clipButton(" in card and '<div class="clipbox"></div>' in card


def test_the_page_posts_to_its_own_archive():
    picker = _function("clipPicker")
    assert 'fetch(API + "/clip"' in picker
    assert "/v1/threadguy/clip" not in PAGE and "/v1/mcg/clip" not in PAGE


def test_the_finished_clip_is_built_as_elements_from_this_archive_only():
    picker = _function("clipPicker")
    assert 'document.createElement("video")' in picker
    assert "<video" not in picker
    assert 'd.url.indexOf(API + "/clip/") === 0' in picker


def test_a_lost_render_stops_polling():
    picker = _function("clipPicker")
    assert "if (!r.ok) throw" in picker
    assert "if (!st.isConnected) return;" in picker


def test_the_picker_markup_carries_nothing_from_the_server():
    """Its innerHTML is fixed text and numbers this page owns. The title,
    times and errors go in as text."""
    picker = _function("clipPicker")
    markup = picker.split("box.innerHTML =")[1].split(";\n")[0]
    for name in ("at.", "d.", "r.", "title", "error"):
        assert not re.search(rf"\+\s*{re.escape(name)}", markup), name


# --- the X pairs ---------------------------------------------------------

def _pairs(who):
    path = main_module.STREAMERS[who].get("links")
    return json.loads(path.read_text()) if path else {}


@pytest.mark.parametrize("who", WHO)
def test_every_pair_is_a_stream_on_the_shelf_with_a_whole_second_offset(who):
    shelf = {r["id"] for r in main_module._streamer_episodes(who)}
    for youtube, pair in _pairs(who).items():
        assert youtube in shelf, youtube
        assert re.fullmatch(r"https://x\.com/i/broadcasts/[A-Za-z0-9]+", pair["broadcast"])
        # Measured, not guessed: the two copies of one stream run within
        # seconds of each other. Minutes apart is a wrong match.
        assert isinstance(pair["offset"], int) and abs(pair["offset"]) <= 30, youtube
    broadcasts = [p["broadcast"] for p in _pairs(who).values()]
    assert len(broadcasts) == len(set(broadcasts))


@pytest.mark.parametrize("who", WHO)
def test_the_pairs_are_in_the_image(who):
    name = main_module.STREAMERS[who]["links"].name
    assert f"COPY data/{name} ./data/{name}" in (ROOT / "Dockerfile").read_text()
    assert f"!data/{name}" in (ROOT / ".dockerignore").read_text()


def test_his_x_streams_are_the_ones_from_october_on():
    """He started streaming on X around 6 Oct 2026. Everything after that
    on the shelf has its replay; nothing before it does."""
    shelf = {r["id"]: r for r in main_module._streamer_episodes("zach")}
    paired = set(_pairs("zach"))
    for vid, row in shelf.items():
        if row["published_at"] >= "2026-10-06":
            assert vid in paired, vid
        else:
            assert vid not in paired, vid


def test_the_shelf_the_list_and_the_hits_carry_the_x_second(monkeypatch):
    with TestClient(main_module.app) as c:
        main_module._streamer_reads._buckets.clear()
        rows = {e["episode_id"]: e for e in c.get("/v1/streamer/zach/episodes").json()}
        assert rows["6rJ0Bb0kAAs"]["x_broadcast"].endswith("/2KoeLlZOaQrNYe")
        assert rows["6rJ0Bb0kAAs"]["x_offset"] == -1
        assert "x_broadcast" not in rows["p35cuMncFA4"]
        said = c.get("/v1/streamer/zach/said", params={"q": "48k"}).json()["lines"]
        nov17 = [r for r in said if r["episode_id"] == "6rJ0Bb0kAAs"]
        assert nov17 and all(r["x_offset"] == -1 for r in nov17)
    hit = {"episode_id": "OsRxyy3ll-c", "text": "x", "start_seconds": 10}

    class Result:
        answer = "a"
        hits = [hit]
    payload = main_module._streamer_payload("zach", "q", Result())
    assert payload["hits"][0]["x_broadcast"].endswith("/2QneOAedPVednJ")


def test_a_broken_pair_is_not_used(monkeypatch, tmp_path):
    """A pair with no whole-second offset would open X at the wrong second
    and cut the wrong clip. It is read as no pair at all."""
    bad = tmp_path / "pairs.json"
    bad.write_text(json.dumps({
        "a": {"broadcast": "https://x.com/i/broadcasts/abc"},
        "b": {"broadcast": "https://x.com/i/broadcasts/abc", "offset": "3"},
        "c": {"broadcast": "https://evil.example/abc", "offset": 0},
        "d": {"broadcast": "https://x.com/i/broadcasts/abc", "offset": True},
        "e": {"broadcast": "https://x.com/i/broadcasts/abc", "offset": -2}}))
    monkeypatch.setitem(main_module.STREAMERS["zach"], "links", bad)
    monkeypatch.setattr(main_module, "_STREAMER_LINKS", {})
    got = {k: main_module._streamer_on_x("zach", k) for k in "abcde"}
    assert got == {"a": {}, "b": {}, "c": {}, "d": {},
                   "e": {"x_broadcast": "https://x.com/i/broadcasts/abc", "x_offset": -2}}


def test_the_page_offers_clips_only_where_there_is_an_x_replay():
    said = _function("drawSaid")
    assert said.index("var twin = onX(r.episode_id, r);") < said.index("clipButton(")
    card = _function("cardFor")
    assert card.index("if (twin) {") < card.index("clipButton(")
