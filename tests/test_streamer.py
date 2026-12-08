"""A streamer's own archive: the shelf, the routes, the one page, the prompt.

CryptoZachLA asked for it on stream on 8 December 2026: "when did I mention
bitcoin at 48k?". His is the first. The page and the routes are shared, so
every test that can runs once per streamer in STREAMERS.
"""

import json
import re
from pathlib import Path

import pytest

from app import main, podcast, said
from app.schemas import PodcastHit, PodcastSearchResponse

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "demo" / "streamer.html").read_text()
WHO = sorted(main.STREAMERS)

HIT = PodcastHit(episode_id="", title="a stream", start_seconds=1675,
                 timestamp="27:55", deep_link="https://example.com/?t=1675",
                 text="I think 49 to 48k is bottom", score=0.7)


def shelf(who):
    return json.loads(main.STREAMERS[who]["shelf"].read_text())


class StubIndex:
    """Stands in for the engine: no model, no index."""

    def __init__(self, episode_id):
        self.hit = HIT.model_copy(update={"episode_id": episode_id})
        self.asked = []

    async def search(self, query, top_k=None):
        self.asked.append(query)
        return PodcastSearchResponse(answer="You said it at [27:55].",
                                     hits=[self.hit], model="stub")

    async def retrieve(self, query, top_k=None):
        self.asked.append(query)
        return [self.hit]

    async def answer_stream(self, query, hits):
        for token in ("You said it", " at [27:55]."):
            yield token


@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient
    with TestClient(main.app) as found:
        yield found


@pytest.fixture(autouse=True)
def _fresh_allowance():
    """The page's reads have a limiter of their own, which conftest does
    not know to clear, and every test client is the one address."""
    main._streamer_reads._buckets.clear()
    yield


@pytest.fixture
def stub(client):
    """Each streamer's engine swapped for a stub, and put back after."""
    before = dict(client.app.state.streamers)
    stubs = {who: StubIndex(shelf(who)[0]["id"]) for who in WHO}
    client.app.state.streamers = dict(stubs)
    yield stubs
    client.app.state.streamers = before


def frames(text):
    out = []
    for chunk in (f for f in text.split("\n\n") if f.strip()):
        event, data = "message", ""
        for line in chunk.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        out.append((event, json.loads(data) if data else None))
    return out


# --- the files ---------------------------------------------------------------------

@pytest.mark.parametrize("who", WHO)
def test_the_shelf_has_no_stream_twice_and_every_row_is_whole(who):
    rows = shelf(who)
    assert rows, "an archive with nothing on the shelf should not be listed"
    ids = [r["id"] for r in rows]
    assert len(ids) == len(set(ids))
    for row in rows:
        assert row["title"].strip(), row["id"]
        assert row["url"].startswith("https://"), row["id"]
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", row["published_at"]), row["id"]
        assert row["seconds"] > 0, row["id"]


@pytest.mark.parametrize("who", WHO)
def test_the_ingest_writes_the_shelf_and_passages_the_site_reads(who):
    """The two lists are kept by hand in two files. A streamer in one and
    not the other is an archive that is served empty or never filled."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "ingest_mcg", ROOT / "scripts" / "ingest_mcg.py")
    ingest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ingest)
    theirs = ingest.ARCHIVES[who]
    assert theirs["shelf"] == main.STREAMERS[who]["shelf"]
    assert theirs["namespace"](None) == main.STREAMERS[who]["namespace"]


def test_no_streamer_takes_an_address_that_is_already_something():
    taken = {"podcast", "mcg", "threadguy", "rasmr", "elon", "record", "tradfi",
             "early", "calls", "posts", "guests", "polymarket", "episodes",
             "home", "demo", "v1", "health", "docs", "streamer"}
    for who, spec in main.STREAMERS.items():
        assert re.fullmatch(r"[a-z0-9-]+", who), who
        assert who not in taken, who
        assert spec["name"].strip()
        assert spec["namespace"] not in {"elon", "mcg", "threadguy", "rasmr"}


# --- the routes --------------------------------------------------------------------

@pytest.mark.parametrize("who", WHO)
def test_the_archive_says_whose_it_is_and_what_it_holds(client, who):
    reply = client.get(f"/v1/streamer/{who}/archive")
    assert reply.status_code == 200
    body = reply.json()
    rows = shelf(who)
    assert body["name"] == main.STREAMERS[who]["name"]
    assert body["episodes"] == len(rows)
    assert body["hours"] == round(sum(r["seconds"] for r in rows) / 3600, 1)
    assert body["first"] == min(r["published_at"] for r in rows)
    assert body["last"] == max(r["published_at"] for r in rows)
    assert body["tries"] == main.STREAMERS[who]["tries"]


@pytest.mark.parametrize("who", WHO)
def test_the_episodes_are_newest_first(client, who):
    rows = client.get(f"/v1/streamer/{who}/episodes").json()
    assert len(rows) == len(shelf(who))
    days = [r["published_at"] for r in rows]
    assert days == sorted(days, reverse=True)
    assert {"episode_id", "title", "url", "seconds"} <= set(rows[0])
    assert all(r["episode_id"] for r in rows)


@pytest.mark.parametrize("who", WHO)
def test_no_notes_are_written_yet_and_the_page_is_told_so(client, who):
    assert client.get(f"/v1/streamer/{who}/summaries").json() == \
        {"count": 0, "summaries": {}}


def test_a_streamer_who_is_not_here_is_a_404_on_every_route(client):
    for path in ("archive", "episodes", "summaries"):
        assert client.get(f"/v1/streamer/nobody/{path}").status_code == 404
    for path in ("search", "search/stream"):
        reply = client.post(f"/v1/streamer/nobody/{path}", json={"query": "hello"})
        assert reply.status_code == 404


def test_the_name_in_the_address_is_only_ever_a_key(client):
    """Never a file, never an attribute: it is looked up in STREAMERS and
    that is all."""
    for name in ("__class__", "..%2Fmcg", "ZACH", "zach%00", "mcg", "rasmr"):
        assert client.get(f"/v1/streamer/{name}/archive").status_code == 404, name


@pytest.mark.parametrize("who", WHO)
def test_a_question_goes_to_that_streamers_own_engine(client, stub, who):
    question = f"when did i call 48k ({who})"
    reply = client.post(f"/v1/streamer/{who}/search", json={"query": question})
    assert reply.status_code == 200
    body = reply.json()
    assert stub[who].asked == [question]
    assert all(not s.asked for w, s in stub.items() if w != who)
    assert body["answer"] == "You said it at [27:55]."
    row = shelf(who)[0]
    hit = body["hits"][0]
    assert hit["timestamp"] == "27:55"
    assert hit["url"] == row["url"]
    assert hit["episode_seconds"] == row["seconds"]


@pytest.mark.parametrize("who", WHO)
def test_the_same_question_twice_is_answered_once(client, stub, who):
    question = f"asked twice of {who}"
    for _ in range(2):
        assert client.post(f"/v1/streamer/{who}/search",
                           json={"query": question}).status_code == 200
    assert stub[who].asked == [question]


@pytest.mark.parametrize("who", WHO)
def test_the_stream_sends_passages_then_the_answer(client, stub, who):
    reply = client.post(f"/v1/streamer/{who}/search/stream",
                        json={"query": f"streamed for {who}"})
    assert reply.status_code == 200
    got = frames(reply.text)
    assert got[0][0] == "hits"
    row = shelf(who)[0]
    assert got[0][1][0]["url"] == row["url"]
    assert got[0][1][0]["episode_seconds"] == row["seconds"]
    assert "".join(d["text"] for e, d in got if e == "message") == \
        "You said it at [27:55]."
    assert got[-1][0] == "done"


@pytest.mark.parametrize("who", WHO)
def test_an_archive_that_did_not_load_says_so(client, who):
    before = client.app.state.streamers
    client.app.state.streamers = {}
    try:
        for path in ("search", "search/stream"):
            reply = client.post(f"/v1/streamer/{who}/{path}",
                                json={"query": "not loaded"})
            assert reply.status_code == 503
    finally:
        client.app.state.streamers = before


@pytest.mark.parametrize("who", WHO)
def test_the_short_address_opens_the_page_and_keeps_a_shared_question(client, who):
    reply = client.get(f"/{who}", follow_redirects=False)
    assert reply.status_code == 301
    assert reply.headers["location"] == f"/demo/streamer.html?s={who}"
    asked = client.get(f"/{who}?q=48k", follow_redirects=False)
    assert asked.headers["location"] == f"/demo/streamer.html?s={who}&q=48k"


def test_the_other_short_addresses_still_join_a_question_with_a_question_mark(client):
    """The shortcut learned to join with & for the streamer page. The ones
    whose target has no query of its own must be exactly as they were."""
    reply = client.get("/rasmr?q=hype", follow_redirects=False)
    assert reply.status_code == 301
    assert reply.headers["location"] == "/demo/rasmr.html?q=hype"
    assert client.get("/rasmr", follow_redirects=False).headers["location"] == \
        "/demo/rasmr.html"


# --- not shown until the streamer says so ------------------------------------------

@pytest.mark.parametrize("who", WHO)
def test_it_is_not_a_room_on_the_front_door(who):
    assert who not in {key for key, _, _ in main._ROOMS}


@pytest.mark.parametrize("who", WHO)
def test_it_is_linked_from_nowhere_and_kept_out_of_search(client, who):
    demo = ROOT / "demo"
    for name in ("nav.js", "home.html", "llms.txt"):
        text = (demo / name).read_text()
        assert f'"/{who}"' not in text and f"/{who} " not in text, name
        assert "streamer.html" not in text, name
    from app import seo
    assert all(who not in str(page) and "streamer" not in str(page)
               for page in seo.PAGES)
    sitemap = client.get("/sitemap.xml").text
    assert f"/{who}<" not in sitemap and "streamer" not in sitemap
    page = client.get(f"/demo/streamer.html?s={who}")
    assert page.status_code == 200
    assert "noindex" in page.headers.get("x-robots-tag", "")


# --- the page ----------------------------------------------------------------------

def test_the_page_tells_search_engines_to_stay_out():
    assert '<meta name="robots" content="noindex">' in PAGE
    assert "og:image" not in PAGE and "twitter:card" not in PAGE


def test_the_page_is_nobodys_until_the_address_says_whose():
    """One file for every streamer: no name, handle or example of anyone's
    is written into it. Whose it is comes from /archive."""
    for who, spec in main.STREAMERS.items():
        assert spec["name"] not in PAGE, who
        assert not re.search(rf"\b{who}\b", PAGE, re.I), who
    assert 'var API = "/v1/streamer/" + WHO;' in PAGE
    for path in ("/archive", "/episodes", "/summaries", "/search/stream"):
        assert f'API + "{path}"' in PAGE, path
    # Nothing of the page it was built on still asks that page's archive.
    for other in ("/v1/rasmr", "/v1/mcg", "/v1/threadguy", "/v1/podcast"):
        assert other not in PAGE, other
    assert 'src="/demo/moments.js"' not in PAGE


def test_the_address_cannot_point_the_page_at_another_route():
    """?s= goes into a fetch address. Anything but a plain name is dropped,
    so ?s=../mcg or ?s=x/../../v1/admin asks for nothing but a streamer."""
    assert '.toLowerCase().replace(/[^a-z0-9-]/g, "")' in PAGE
    assert "location.search).get(\"s\")" in PAGE


def test_a_link_that_carries_a_question_opens_on_its_answer():
    """/zach?q=when did i call 48k is the link he can drop in his chat. The
    page asks it on arrival, and keeps the address in step with whatever
    was asked last so the bar always holds a link to the answer on screen."""
    assert 'location.search).get("q")' in PAGE
    assert 'if (asked) { $("q").value = asked; ask(asked); }' in PAGE
    assert 'history.replaceState(null, "", "/" + WHO + "?q=" + encodeURIComponent(question))' in PAGE


def test_the_page_writes_names_as_text_never_as_markup():
    """The name and the tries come from the server, but a page that builds
    markup out of them is one bad config entry from a script on the page."""
    block = PAGE.split("function drawTries")[1].split("\n  }\n")[0]
    assert "innerHTML" not in block
    assert "textContent" in block


def test_the_page_has_no_long_dashes():
    assert "—" not in PAGE and "–" not in PAGE


# --- the prompt --------------------------------------------------------------------

@pytest.mark.parametrize("who", WHO)
def test_the_prompt_knows_who_i_is(who):
    name = main.STREAMERS[who]["name"]
    prompt = podcast.streamer_prompt(name)
    assert name in prompt
    assert '"I", "me" and "my"' in prompt
    assert 'answer them as "you"' in prompt
    assert "ONLY" in prompt
    assert "—" not in prompt.replace(podcast._NO_EM_DASH, "")
    assert prompt.endswith(podcast._NO_EM_DASH)


def test_the_prompt_gives_every_time_it_was_said_and_reads_numbers_either_way():
    """8 Dec 2026, his own question, "when did i mention bitcoin at 48k":
    three lines of the 17 Nov stream say it ("could go to $48K", "49 to 48k
    is bottom", "48k is a possibility"). The answer named one, called the
    others not a prediction, and a different question got "the 26 November
    stream" out of aired="2026-11-17"."""
    prompt = podcast.streamer_prompt("Somebody")
    assert "EVERY line that says it, oldest first" in prompt
    assert "48k, $48K, 48,000" in prompt
    assert "do not leave one out because it is hedged" in " ".join(prompt.split())
    assert 'aired="2026-11-17" is 17 November 2026' in prompt
    assert "Quote only words that are in the excerpt" in prompt


def test_the_engine_takes_a_prompt_of_its_own(monkeypatch):
    """A streamer's namespace is not one of the built-in four, so without
    its own prompt it would answer as Market Bubble."""
    import inspect
    assert "system_prompt" in inspect.signature(podcast.PodcastIndex.__init__).parameters
    source = inspect.getsource(main)
    assert "system_prompt=streamer_prompt(_spec[\"name\"])" in source


# --- the tries ---------------------------------------------------------------------

@pytest.mark.parametrize("who", WHO)
def test_each_try_is_a_question_and_there_are_at_most_four(who):
    tries = main.STREAMERS[who]["tries"]
    assert len(tries) <= 4
    for line in tries:
        assert 8 <= len(line) <= 60, line
        assert "—" not in line and "–" not in line, line
        assert "<" not in line and ">" not in line, line


# --- every line that says it -------------------------------------------------------

@pytest.mark.parametrize("text, found", [
    ("48k", {48000}), ("$48K.", {48000}), ("48,000", {48000}),
    ("48 thousand", {48000}), ("48 grand", {48000}), ("63.7k", {63700}),
    ("$52,000, $48,000.", {52000, 48000}), ("58k to 49k", {58000, 49000}),
    ("1.2 million", {1200000}), ("$1,000,000", {1000000}),
    # Not levels: a bare number, a time, minutes, and a letter that does
    # not touch its number.
    ("48", set()), ("at 27:55", set()), ("10 m", set()), ("48 k", set()),
    ("480 dollars", set()), ("", set()),
])
def test_a_level_is_read_as_a_number_however_it_is_written(text, found):
    assert said.levels(text) == found


def test_a_level_is_named_the_way_it_is_said():
    assert [said.level_name(v) for v in (48000, 63700, 1200000, 2500000000)] == \
        ["48k", "63.7k", "1.2m", "2.5b"]


@pytest.fixture
def lines(tmp_path):
    import gzip
    streams = {
        "one": [[10, "this honestly looks like it could go to $48K."],
                [14, "bro, bitcoin on the weekly looks bad"],
                [60, "it's still going to go down to like 52,000, 48,000."],
                [90, "I was 48 at the time"],
                [95, "we popped to 480k followers"],
                [120, "the golden rule of investing"],
                [130, "the three-day golden pocket sell zone"],
                [200, "so here's my playbook"]],
        "two": [[5, "48 thousand is where I long it"],
                [300, "nothing here"]] + [[400 + n, "solana again"] for n in range(20)],
    }
    path = tmp_path / "lines.json.gz"
    path.write_bytes(gzip.compress(json.dumps(streams).encode()))
    return said.Lines(path)


def test_a_level_finds_every_way_it_was_said_and_nothing_near_it(lines):
    found = lines.said("when did i mention bitcoin at 48k")
    assert found["looked_for"] == ["48k"]
    assert [(r["episode_id"], r["seconds"]) for r in found["lines"]] == \
        [("one", 10), ("one", 60), ("two", 5)]


def test_a_level_in_the_question_is_all_that_is_looked_for(lines):
    """ "playbook" is rare here, and the question is still about 48k."""
    found = lines.said("what was my playbook at 48k")
    assert found["looked_for"] == ["48k"]
    assert all(r["seconds"] != 200 for r in found["lines"])


def test_a_rare_word_is_looked_for_when_there_is_no_level(lines):
    found = lines.said("what is my playbook for buying solana")
    # "solana" is said on twenty lines: that is how he talks, not a find.
    assert found["looked_for"] == ["playbook"]
    assert [(r["episode_id"], r["seconds"]) for r in found["lines"]] == [("one", 200)]


def test_two_words_asked_together_mean_the_lines_that_say_both(lines):
    found = lines.said("when did i talk about the golden pocket")
    assert [r["seconds"] for r in found["lines"]] == [130]


def test_the_lines_either_side_come_with_it_only_when_they_are_close(lines):
    rows = {r["seconds"]: r for r in lines.said("48k")["lines"]}
    assert rows[10]["before"] == ""                    # the first line of the stream
    assert rows[10]["then"] == "bro, bitcoin on the weekly looks bad"
    assert rows[60]["before"] == "" and rows[60]["then"] == ""   # 46s and 30s away
    assert rows[5]["then"] == ""                       # the next line is 295s on
    near = {r["seconds"]: r for r in lines.said("golden pocket")["lines"]}
    assert near[130]["before"] == "the golden rule of investing"


def test_a_second_the_transcriber_wrote_twice_is_listed_once(tmp_path):
    """6 Oct 2026, 18:39: "Put fucking 50k into Magic Eden" is in the lines
    twice, a word apart, where two pieces of the recording met."""
    import gzip
    path = tmp_path / "lines.json.gz"
    path.write_bytes(gzip.compress(json.dumps({"one": [
        [1119, "put 50k into Magic Eden and this rug the"],
        [1119, "put 50k into Magic Eden and this rugged the"],
        [1300, "50k again, a real second mention"]]}).encode()))
    found = said.Lines(path).said("50k")["lines"]
    assert [r["seconds"] for r in found] == [1119, 1300]


def test_a_question_with_nothing_to_look_for_lists_nothing(lines):
    for question in ("", "what did i say", "when did i talk about bitcoin",
                     "a word that was never said: zzyzx"):
        assert lines.said(question) == {"looked_for": [], "lines": []}


def test_a_missing_or_broken_lines_file_is_an_empty_list_not_an_error(tmp_path):
    assert said.Lines(tmp_path / "nothing.json.gz").said("48k")["lines"] == []
    bad = tmp_path / "bad.json.gz"
    bad.write_bytes(b"not gzip")
    assert said.Lines(bad).said("48k")["lines"] == []


@pytest.mark.parametrize("who", WHO)
def test_the_lines_file_holds_every_stream_on_the_shelf_and_no_other(who):
    """The list is headed "every line". A stream indexed and not in this
    file is a line that list silently does not have."""
    import gzip
    held = json.loads(gzip.decompress(said.path_for(who).read_bytes()))
    rows = {r["id"]: r for r in shelf(who)}
    assert set(held) == set(rows)
    for episode_id, found in held.items():
        assert len(found) > 50, episode_id
        seconds = [t for t, _ in found]
        assert seconds == sorted(seconds), episode_id
        assert seconds[-1] <= rows[episode_id]["seconds"] + 60, episode_id


def _runs_of_six(rows):
    words = re.findall(r"[a-z0-9]+", " ".join(text for _, text in rows).lower())
    return {" ".join(words[i:i + 6]) for i in range(len(words) - 5)}


@pytest.mark.parametrize("who", WHO)
def test_no_recording_is_on_the_shelf_under_two_uploads(who):
    """Zach's channel keeps a live stream up and posts it again as a video
    with its own title. Three were indexed both ways (9 Dec 2026), so "I put
    80K into Jupiter" was listed twice under two names and the hours counted
    4.5 that were not there. Two streams sharing most of their words are one
    recording. Unrelated streams share under 5%, the copies shared 86%."""
    import gzip
    import itertools
    held = json.loads(gzip.decompress(said.path_for(who).read_bytes()))
    spoken = {episode_id: _runs_of_six(rows) for episode_id, rows in held.items()}
    for one, other in itertools.combinations(sorted(spoken), 2):
        shared = len(spoken[one] & spoken[other])
        assert shared < 0.3 * min(len(spoken[one]), len(spoken[other])), (one, other)


@pytest.mark.parametrize("who", WHO)
def test_an_upload_named_as_a_copy_is_not_on_the_shelf_itself(who):
    """The row kept names the other upload, which is what keeps the ingest
    from adding it back on the next run."""
    ids = {r["id"] for r in shelf(who)}
    for row in shelf(who):
        assert not ids & set(row.get("copies", ())), row["id"]


@pytest.mark.parametrize("who", WHO)
def test_the_exact_word_index_was_built_for_the_shelf_as_it_is(who):
    """Built from the same passages, by hand, after each ingest. Fewer
    streams in it than on the shelf means the newest are not found by a
    word."""
    from app.terms import TermIndex, path_for
    assert len(TermIndex(path_for(main.STREAMERS[who]["namespace"]))) > 1000


@pytest.mark.parametrize("who", WHO)
def test_all_three_files_are_in_the_image(who):
    """Two of the names are built at run time, so the check that reads the
    app for file names (test_docker_build_context) cannot see them."""
    spec = main.STREAMERS[who]
    docker = (ROOT / "Dockerfile").read_text()
    ignore = (ROOT / ".dockerignore").read_text()
    for name in (spec["shelf"].name, f"terms_{spec['namespace']}.json.gz",
                 said.path_for(who).name):
        assert (ROOT / "data" / name).is_file(), name
        assert f"COPY data/{name} ./data/{name}" in docker, name
        assert f"!data/{name}" in ignore, name


def test_his_own_question_gets_the_lines_at_their_own_seconds(client):
    """8 Dec 2026. The model's answer put "49 to 48k is bottom" at 32:35.
    The line is at 27:50 of the 17 November stream, and the list says so."""
    if "zach" not in main.STREAMERS:
        pytest.skip("not in this checkout")
    reply = client.get("/v1/streamer/zach/said",
                       params={"q": "when did i mention bitcoin at 48k"})
    assert reply.status_code == 200
    body = reply.json()
    assert body["looked_for"] == ["48k"]
    assert body["count"] == len(body["lines"]) >= 5
    order = [(r["published_at"], r["episode_id"], r["seconds"]) for r in body["lines"]]
    assert order == sorted(order)
    found = {(r["published_at"], r["timestamp"]): r for r in body["lines"]}
    line = found[("2026-11-17", "27:50")]
    assert "49 to 48k is bottom" in line["text"]
    assert line["url"] == "https://www.youtube.com/watch?v=6rJ0Bb0kAAs"
    assert line["seconds"] == 1670
    playbook = found[("2026-11-17", "40:02")]
    assert "52,000, 48,000" in playbook["text"]


@pytest.mark.parametrize("who", WHO)
def test_the_list_refuses_what_it_should(client, who):
    assert client.get("/v1/streamer/nobody/said", params={"q": "48k"}).status_code == 404
    assert client.get(f"/v1/streamer/{who}/said").json() == \
        {"looked_for": [], "count": 0, "lines": []}
    assert client.get(f"/v1/streamer/{who}/said",
                      params={"q": "k" * 301}).status_code == 422
    long = client.get(f"/v1/streamer/{who}/said", params={"q": "100k"}).json()
    assert len(long["lines"]) <= said.LIMIT <= long["count"] or \
        long["count"] == len(long["lines"])


@pytest.mark.parametrize("who", WHO)
def test_a_link_with_a_question_and_the_next_question_are_not_refused(client, who):
    """The page's own reads sat on the limiter the questions use: five at
    once, then one every five seconds. /name?q=... made five in a moment
    (readout, shelf, notes, the list, the question) and the second
    question, two more, was refused."""
    for _ in range(3):
        for path in ("archive", "episodes", "summaries"):
            assert client.get(f"/v1/streamer/{who}/{path}").status_code == 200
        assert client.get(f"/v1/streamer/{who}/said",
                          params={"q": "48k"}).status_code == 200
    source = (ROOT / "app" / "main.py").read_text()
    for path in ("archive", "episodes", "summaries", "said"):
        assert (f'@app.get("/v1/streamer/{{who}}/{path}", '
                "dependencies=[Depends(_streamer_reads)])") in source, path


def test_the_page_asks_for_the_list_beside_the_answer_and_draws_it_as_text():
    assert 'fetch(API + "/said?q=" + encodeURIComponent(question))' in PAGE
    assert "askSaid(question);" in PAGE.split("function ask(question)")[1]
    block = PAGE.split("function drawSaid")[1].split("\n  }\n")[0]
    assert "innerHTML" not in block
    assert "playCite(r, Math.max(0, r.seconds - 1))" in block
    # A slow list for the last question never lands under the next answer.
    assert "if (saidFor === question) drawSaid(d);" in PAGE
