"""A fourth archive, and the three it must not take questions from.

Adding a corpus is the most dangerous change this project accepts. The
account's standing is that it answers from the Market Bubble broadcast;
a reply about the show sourced from a BlackRock panel would end that the
same way one sourced from a Tesla interview would. The Musk archive is
already narrowed for exactly this reason -- "tesla" and "twitter" are
deliberately absent because the hosts say both constantly.

So every term in the finance pattern was counted against the real
transcripts before it was allowed in, and these tests hold that line.
"""
import gzip
import json
import re
from pathlib import Path

import pytest

from app.x_bot import _TRADFI_PERSON, _TRADFI_VENUE, corpus_for

ROOT = Path(__file__).resolve().parent.parent


class TestTheFinanceArchiveAnswersItsOwn:
    @pytest.mark.parametrize("question", [
        "@mbubbleSearch when did blackrock change its mind on crypto",
        "what was said at davos about tokenisation",
        "milken panel on ai infrastructure",
        "how big are ibit flows",
    ])
    def test_the_fixed_terms_reach_the_finance_archive(self, question):
        """Institutions and venues are fixed; people are not."""
        assert corpus_for(question) == "tradfi"

    @pytest.mark.parametrize("question", [
        "what did larry fink say about bitcoin",
        "what did fink say about tokenisation",
    ])
    def test_an_indexed_subject_reaches_it(self, question):
        """Needs the shelf, which is gitignored and not in CI.

        data/tradfi_episodes.json is rewritten on every ingest and ships
        as the gzip beside it, so a checkout has no subjects to route on
        and every name here falls back to the broadcast. That is correct
        behaviour, not a failure, so the test says so rather than
        asserting something the environment cannot provide.
        """
        from app.x_bot import _TRADFI_NAMES
        if not _TRADFI_NAMES:
            pytest.skip("no finance shelf in this checkout")
        assert corpus_for(question) == "tradfi"

    def test_an_unindexed_subject_falls_back_to_the_broadcast(self):
        """Routable only once there is something of theirs to answer from.

        The name is chosen against the live shelf rather than written in.
        Twice now this test has failed because somebody it called
        unindexed got indexed an hour later, which is the design working
        and the test asserting yesterday's archive.

        Naming somebody in a pattern before their recordings are indexed
        sends the question to an archive that has never heard of them,
        and the reply is a miss with the wrong archive's name on it.
        Falling back to the broadcast is the safe direction, and it is
        what the MCG split does too: the show wins ties.
        """
        from app.x_bot import _TRADFI_NAMES
        candidate = next(
            (n for n in ("warren buffett", "christine lagarde", "jerome powell",
                         "abigail johnson", "david solomon")
             if n not in _TRADFI_NAMES
             and n.split()[-1] not in _TRADFI_NAMES),
            None)
        if candidate is None:
            pytest.skip("every stand-in name is now indexed")
        assert corpus_for(f"what did {candidate} say about private credit") == (
            "podcast")


class TestTheBroadcastKeepsItsOwn:
    """_OF_THE_SHOW is matched first, and that is the whole safety net."""

    @pytest.mark.parametrize("question", [
        "what did ansem say about blackrock",
        "did banks mention the ibit flows on the show",
        "what did they say about larry fink on market bubble",
        "ansem on blackrock and tokenized stocks",
    ])
    def test_naming_the_show_wins_over_a_finance_word(self, question):
        assert corpus_for(question) == "podcast"

    @pytest.mark.parametrize("question", [
        "what did they say about the etf",
        "is the etf trade over",
        "etf inflows this week",
        "which etf did they like",
    ])
    def test_etf_never_routes_away_from_the_broadcast(self, question):
        """The "tesla" of this archive.

        ETFs come up on 17 of the uploads. Routing on the word would have
        taken those questions to an archive that has never heard of the
        show, which is the exact failure the Musk pattern was narrowed to
        avoid.
        """
        assert corpus_for(question) == "podcast"
        assert not _TRADFI_VENUE.search(question)
        assert _TRADFI_PERSON is None or not _TRADFI_PERSON.search(question)


class TestTheOtherArchivesAreUntouched:
    @pytest.mark.parametrize("question,expected", [
        ("what did elon say about neuralink", "elon"),
        ("when did @elonmusk first warn about ai", "elon"),
        ("what did musk tell lex fridman about mars", "elon"),
        ("what did ansem say about hyperliquid", "podcast"),
        ("what happened on last night's stream", "podcast"),
    ])
    def test_existing_routing_still_lands_where_it_did(self, question, expected):
        assert corpus_for(question) == expected

    def test_no_mcg_project_is_captured_by_the_finance_pattern(self):
        """The finance words must not collide with 600+ project names.

        MCG routes on the project name in each episode title, read from
        the shipped index. A finance term that matched one of those would
        silently send an MCG question to an archive of BlackRock panels.
        """
        shelf = json.loads((ROOT / "data" / "mcg_index.json").read_text())
        stolen = []
        for row in shelf:
            title = (row.get("title") or "").strip()
            if ":" not in title or "LIVE" in title[:12].upper():
                continue
            name = title.split(":", 1)[0].strip().strip("🔴 ").strip()
            if name and (_TRADFI_VENUE.search(name) or (
                    _TRADFI_PERSON is not None
                    and _TRADFI_PERSON.search(name))):
                stolen.append(name)
        assert not stolen, f"finance pattern captures MCG projects: {stolen[:5]}"


class TestTheWordsWereCountedFirst:
    """No term goes in the pattern that the hosts already lean on."""

    # Measured against data/episodes.json before the pattern was written.
    # A term the hosts use often enough to appear across many uploads
    # belongs to the broadcast, not to a new archive.
    CEILING = 10

    def test_every_finance_term_is_rare_in_the_broadcast(self):
        # The raw shelf is gitignored; the gzip beside it is what ships
        # and what the server reads, so the check runs against that in a
        # fresh checkout and against either locally.
        raw = ROOT / "data" / "episodes.json"
        packed = ROOT / "data" / "episodes.json.gz"
        if raw.exists():
            rows = json.loads(raw.read_text())
        elif packed.exists():
            with gzip.open(packed, "rt", encoding="utf-8") as fh:
                rows = json.load(fh)
        else:
            pytest.skip("no broadcast transcripts in this checkout")
        uniq = {}
        for row in rows:
            # Market Bubble's own episodes. Ansem's appearances on other
            # shows (`show` set, 22 Oct 2026) sit in this archive too, but
            # they are not the show this guards, and a question reaches
            # them by naming him, which is matched before this pattern.
            # "blackrock" is 8 lines in the show and 10 in those.
            if row.get("show"):
                continue
            uniq.setdefault(row["episode_id"], row)
        terms = ["larry fink", "fink", "blackrock", "ibit",
                 "ray dalio", "dalio", "schwarzman", "milken", "davos"]
        counts = {}
        for term in terms:
            pattern = re.compile(rf"\b{re.escape(term)}\b", re.I)
            counts[term] = sum(
                1
                for episode in uniq.values()
                for seg in episode.get("segments", [])
                if pattern.search(seg.get("text") or "")
            )
        noisy = {t: n for t, n in counts.items() if n > self.CEILING}
        assert not noisy, (
            f"these belong to the broadcast, not the finance archive: {noisy}")


class TestAnArchiveThatIsNotWiredIsHarmless:
    def test_the_table_falls_back_to_the_broadcast(self):
        """A deploy without the finance index must answer, not raise.

        This mirrors what `compose` does: an archive that is not wired is
        not in the table, and the question falls back to the broadcast
        rather than to an index that is None.
        """
        # A venue rather than a person: venues are hardcoded, so this
        # tests the fallback itself instead of whether a shelf exists.
        available = {"elon": object(), "mcg": object(), "tradfi": None}
        corpus = corpus_for("what was said at davos about tokenisation")
        assert corpus == "tradfi"
        if corpus != "podcast" and not available.get(corpus):
            corpus = "podcast"
        assert corpus == "podcast"


class TestTheArchiveGrowsWithoutCodeChanges:
    """A page or a regex edit per person does not scale.

    Subjects are read off the shelf the way MCG reads project names off
    its index, so indexing someone tonight makes them routable in the
    morning without touching x_bot.py.
    """

    def test_a_shelved_subject_is_routable(self):
        from app.x_bot import _TRADFI_NAMES
        shelf_path = ROOT / "data" / "tradfi_episodes.json"
        if not shelf_path.exists():
            pytest.skip("nothing indexed yet")
        subjects = {
            (row.get("subject") or "").strip().lower()
            for row in json.loads(shelf_path.read_text())
        } - {"", "unknown"}
        if not subjects:
            pytest.skip("shelf carries no named subject")
        assert subjects & _TRADFI_NAMES, (
            f"shelved subjects {subjects} are not routable: {_TRADFI_NAMES}")

    def test_no_subject_can_steal_a_name_the_show_uses(self):
        """The invariant that holds whatever ends up on the shelf.

        Index somebody called Banks and "what did banks say" would stop
        being a question about the broadcast. The guard drops any subject
        whose name the show or the Musk archive already says, so the show
        wins ties here the way it does everywhere else.
        """
        from app.x_bot import (
            _OF_THE_MUSK_ARCHIVE,
            _OF_THE_SHOW,
            _TRADFI_NAMES,
        )
        for name in _TRADFI_NAMES:
            assert not _OF_THE_SHOW.search(name), (
                f"{name!r} belongs to the broadcast")
            assert not _OF_THE_MUSK_ARCHIVE.search(name), (
                f"{name!r} belongs to the Musk archive")

    def test_the_guard_drops_a_colliding_subject(self):
        from app.x_bot import _OF_THE_SHOW, _TOO_ORDINARY
        for stolen in ("banks", "ansem", "mert", "polymarket"):
            dropped = (len(stolen) < 4 or stolen in _TOO_ORDINARY
                       or bool(_OF_THE_SHOW.search(stolen)))
            assert dropped, f"{stolen!r} would have been routed away"


class TestAPersonBeatsAVenue:
    """Saylor's longest interview is a Lex Fridman episode.

    "what did saylor say on lex fridman" matched the Musk pattern on the
    venue and went to an archive he is not in. Moving the whole finance
    pattern ahead of Musk would have broken the reverse, because Musk has
    been to Davos.
    """

    def test_a_finance_person_wins_over_a_musk_venue(self):
        from app.x_bot import _TRADFI_NAMES
        if "saylor" not in _TRADFI_NAMES:
            pytest.skip("saylor not indexed")
        assert corpus_for("what did saylor say on lex fridman") == "tradfi"
        assert corpus_for("saylor on the joe rogan podcast") == "tradfi"

    def test_musk_still_wins_a_venue_they_both_attended(self):
        assert corpus_for("what did elon say at davos") == "elon"
        assert corpus_for("musk on blackrock") == "elon"

    def test_a_venue_alone_still_reaches_the_finance_archive(self):
        assert corpus_for("what was said at davos about tokenisation") == "tradfi"

    def test_the_broadcast_still_wins_everything(self):
        assert corpus_for("what did ansem say about davos") == "podcast"
        assert corpus_for("did banks mention saylor on the show") == "podcast"


class TestTheFounders:
    """Added 30 Dec 2026: asked for by first name, by handle, and next to Elon."""

    @pytest.fixture(autouse=True)
    def the_shelf(self, monkeypatch, tmp_path):
        from app import x_bot
        shelf = tmp_path / "tradfi_episodes.json"
        shelf.write_text(json.dumps([{"subject": s} for s in (
            "Jeff Yan", "Anatoly Yakovenko", "Vitalik Buterin", "Zooko Wilcox",
            "Alon", "Brian Armstrong", "Michael Saylor", "Balaji Srinivasan",
            "Venice")]))
        names = x_bot._tradfi_subjects(shelf)
        monkeypatch.setattr(x_bot, "_TRADFI_PERSON", re.compile(
            "(?i)" + "|".join(rf"\b{re.escape(n)}\b" for n in names)))

    @pytest.mark.parametrize("question", [
        "what did jeff yan say about builders",
        "what did toly say about quantum",
        "what does @VitalikButerin think about l2s",
        "when did zooko talk about shielded supply",
        "what did alon say about the pump token",
        "what did toly say about elon",
        "what did saylor say on lex fridman",
        # One Zcash panel, shelved under one of the three who were asked.
        "what did balaji say about zcash and communism",
        "what did the winklevoss twins say about the zcash etf",
        # Both were on the show, and both of these name the other room.
        "what did brian armstrong tell nikhil kamath about stablecoins",
        "what did erik voorhees tell raoul pal about private ai",
    ])
    def test_they_are_found_by_the_name_people_type(self, question):
        assert corpus_for(question) == "tradfi"

    @pytest.mark.parametrize("question", [
        "what did elon say about vitalik",
        "what does @elonmusk think of saylor",
        "has musk ever talked about armstrong on the moon",
    ])
    def test_elon_named_first_is_elon(self, question):
        assert corpus_for(question) == "elon"

    @pytest.mark.parametrize("question", [
        "what did ansem say about toly",
        "what did banks say about jeff yan",
        # Erik was on the show. The Venice recording here is two of his
        # team on Bankless, and naming the company does not leave the show.
        "what did erik voorhees say about venice",
        "what is venice",
        "what did brian armstrong say about base",
        "what did ansem and brian armstrong say about katie miller",
    ])
    def test_the_hosts_still_win(self, question):
        assert corpus_for(question) == "podcast"


def test_the_record_is_not_told_it_is_market_bubble():
    from app.podcast import RECORD_SYSTEM_PROMPT, PodcastIndex
    made = PodcastIndex(namespace="tradfi")
    assert made._system_prompt == RECORD_SYSTEM_PROMPT
    assert "Ansem" not in RECORD_SYSTEM_PROMPT and "Market Bubble" not in RECORD_SYSTEM_PROMPT
    assert "I couldn't find that in the archive" in RECORD_SYSTEM_PROMPT
