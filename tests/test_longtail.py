"""Who was early: lining tokens up across the shows."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import longtail  # noqa: E402

DATES = {
    "ep1": {"date": "2026-02-16", "format": "stream"},
    "ep2": {"date": "2026-03-02", "format": "stream"},
    "ep3": {"date": "2026-02-16", "format": "interview"},
}


def moment(ep: str, seconds: float, note: str = "") -> dict:
    return {
        "episode_id": ep,
        "episode_title": f"title {ep}",
        "start_seconds": seconds,
        "deep_link": f"https://www.youtube.com/watch?v={ep}&t={int(seconds)}s",
        "kind": "mention",
        "note": note,
    }


def asset(symbol: str, moments: list[dict], cls: str = "crypto", name: str = "") -> dict:
    return {"symbol": symbol, "name": name or symbol.title(), "asset_class": cls, "moments": moments}


def test_all_four_shows_are_lined_up():
    assert set(longtail.SHOWS) == {"podcast", "mcg", "threadguy", "rasmr"}
    for mentions, dates in longtail.SHOWS.values():
        assert (ROOT / "data" / mentions).is_file()
        # the raw episode file stays off the repo, its packed copy is in
        assert (ROOT / "data" / dates).is_file() or (ROOT / "data" / f"{dates}.gz").is_file()


def test_the_line_up_builds_from_what_is_in_the_repo(tmp_path, monkeypatch):
    # a fresh clone has episodes.json.gz and no episodes.json
    from scripts import build_longtail

    data = tmp_path / "data"
    data.mkdir()
    for mentions, dates in longtail.SHOWS.values():
        (data / mentions).write_text((ROOT / "data" / mentions).read_text())
        packed = ROOT / "data" / f"{dates}.gz"
        if packed.is_file():
            (data / f"{dates}.gz").write_bytes(packed.read_bytes())
        else:
            (data / dates).write_text((ROOT / "data" / dates).read_text())
    monkeypatch.setattr(build_longtail, "DATA", data)
    tokens = build_longtail.build()
    assert len(tokens) > 2000
    assert any("podcast" in t["shows"] for t in tokens)


def test_clean_symbol():
    assert longtail.clean_symbol("$wif ") == "WIF"
    assert longtail.clean_symbol("VVV") == "VVV"
    # one letter, spaces and punctuation are not tickers
    assert longtail.clean_symbol("X") == ""
    assert longtail.clean_symbol("pump fun") == ""
    assert longtail.clean_symbol("PUMP.FUN") == ""
    assert longtail.clean_symbol(None) == ""


def test_episode_dates_reads_both_shapes():
    rows = [
        {"id": "a", "published_at": "2026-11-30", "format": "interview"},
        {"episode_id": "b", "published_at": "2026-11-10T00:00:00Z"},
        {"id": "c", "published_at": ""},
        {"published_at": "2026-11-10"},
    ]
    assert longtail.episode_dates(rows) == {
        "a": {"date": "2026-11-30", "format": "interview"},
        "b": {"date": "2026-11-10", "format": ""},
    }


def test_first_mention_is_earliest_date_then_second():
    assets = [asset("VVV", [moment("ep2", 30), moment("ep1", 900), moment("ep1", 200)])]
    row = longtail.first_mentions(assets, DATES)["VVV"]
    assert row["mentions"] == 3
    assert row["episodes"] == 2
    assert row["first"]["episode_id"] == "ep1"
    assert row["first"]["start_seconds"] == 200
    assert row["first"]["date"] == "2026-02-16"
    assert row["first"]["format"] == "stream"


def test_undated_episodes_and_non_tokens_are_left_out():
    assets = [
        asset("NVDA", [moment("ep1", 10)], cls="stock"),
        asset("GHOST", [moment("nowhere", 10)]),
        asset("pump fun", [moment("ep1", 10)]),
        asset("WIF", [moment("nowhere", 5), moment("ep2", 50)]),
    ]
    rows = longtail.first_mentions(assets, DATES)
    assert list(rows) == ["WIF"]
    assert rows["WIF"]["mentions"] == 1


def test_same_symbol_twice_on_one_show_is_one_row():
    # the extractor sometimes files one token under two names
    assets = [
        asset("PUMP", [moment("ep2", 10)], name="Pump"),
        asset("$pump", [moment("ep1", 700)], name="Pump.fun"),
    ]
    row = longtail.first_mentions(assets, DATES)["PUMP"]
    assert row["names"] == ["Pump", "Pump.fun"]
    assert row["mentions"] == 2
    assert row["first"]["episode_id"] == "ep1"


def test_note_is_cut_short():
    assets = [asset("VVV", [moment("ep1", 1, note="x" * 1000)])]
    assert len(longtail.first_mentions(assets, DATES)["VVV"]["first"]["note"]) == longtail.NOTE_CHARS


def test_line_up_orders_shows_by_who_was_first():
    mcg = longtail.first_mentions([asset("VVV", [moment("ep1", 12000)])], DATES)
    threadguy = longtail.first_mentions(
        [asset("VVV", [moment("ep2", 400), moment("ep2", 900)]), asset("WIF", [moment("ep2", 5)])], DATES
    )
    tokens = longtail.line_up({"threadguy": threadguy, "mcg": mcg})
    assert [t["symbol"] for t in tokens] == ["VVV", "WIF"]
    vvv = tokens[0]
    assert vvv["order"] == ["mcg", "threadguy"]
    assert vvv["first_show"] == "mcg"
    assert vvv["first_date"] == "2026-02-16"
    assert vvv["mentions"] == 3
    assert vvv["shows"]["threadguy"]["mentions"] == 2


def test_same_day_on_two_shows_is_a_tie_not_a_winner():
    # 100s into one stream is not earlier than 500s into another
    a = longtail.first_mentions([asset("VVV", [moment("ep1", 500)])], DATES)
    b = longtail.first_mentions([asset("VVV", [moment("ep3", 100)])], DATES)
    token = longtail.line_up({"mcg": a, "threadguy": b})[0]
    assert token["first_show"] == ""
    assert token["tied_first"] == ["mcg", "threadguy"]
    assert token["first_date"] == "2026-02-16"


def test_no_tie_when_one_show_is_a_day_ahead():
    a = longtail.first_mentions([asset("VVV", [moment("ep1", 500)])], DATES)
    b = longtail.first_mentions([asset("VVV", [moment("ep2", 100)])], DATES)
    token = longtail.line_up({"mcg": b, "threadguy": a})[0]
    assert token["first_show"] == "threadguy"
    assert token["tied_first"] == []


# --- rasmr's mentions: read from the lines on this Mac, not the index ------

from app import local_cache  # noqa: E402
from scripts import extract_mcg_assets as extractor  # noqa: E402


def test_timed_lines_uses_the_copy_on_this_mac(tmp_path, monkeypatch):
    monkeypatch.setattr(local_cache, "LINES", tmp_path)
    local_cache.put_lines("rasmr", "abc", [{"t": 1.0, "text": "hi"}])

    def boom(*args):
        raise AssertionError("read the index")

    monkeypatch.setattr(extractor, "rebuild", boom)
    assert extractor.timed_lines("rasmr", None, "rasmr", 8, "abc", False) == [{"t": 1.0, "text": "hi"}]


def test_cached_only_never_reads_the_index(tmp_path, monkeypatch):
    monkeypatch.setattr(local_cache, "LINES", tmp_path)

    def boom(*args):
        raise AssertionError("read the index")

    monkeypatch.setattr(extractor, "rebuild", boom)
    assert extractor.timed_lines("rasmr", None, "rasmr", 8, "abc", True) is None


def test_a_read_from_the_index_is_kept_so_it_happens_once(tmp_path, monkeypatch):
    monkeypatch.setattr(local_cache, "LINES", tmp_path)
    reads = []

    def rebuild(index, namespace, dimension, video_id):
        reads.append((namespace, video_id))
        return [{"t": 5.0, "text": "from the index"}]

    monkeypatch.setattr(extractor, "rebuild", rebuild)
    first = extractor.timed_lines("rasmr", None, "rasmr", 8, "abc", False)
    second = extractor.timed_lines("rasmr", None, "rasmr", 8, "abc", False)
    assert first == second == [{"t": 5.0, "text": "from the index"}]
    assert reads == [("rasmr", "abc")]


def test_an_empty_read_is_not_kept(tmp_path, monkeypatch):
    # an episode the index does not have yet must be asked for again later
    monkeypatch.setattr(local_cache, "LINES", tmp_path)
    monkeypatch.setattr(extractor, "rebuild", lambda *args: [])
    assert extractor.timed_lines("rasmr", None, "rasmr", 8, "abc", False) == []
    assert local_cache.load_lines("rasmr", "abc") is None


def test_rasmr_mentions_get_their_own_file_and_namespace():
    spec = extractor.ARCHIVES["rasmr"]
    assert spec["out"].name == "rasmr_assets.json"
    assert spec["shelf"].name == "rasmr_index.json"
    others = {v["assets"] for k, v in extractor.ARCHIVES.items() if k != "rasmr"}
    assert spec["assets"] not in others


# --- which coin a ticker means ---------------------------------------------

import httpx  # noqa: E402
import pytest  # noqa: E402

from app import coingecko, longtail_identity  # noqa: E402


def coin(cid: str, symbol: str, name: str, **platforms) -> dict:
    return {"id": cid, "symbol": symbol, "name": name, "platforms": platforms}


def test_norm_name_drops_words_that_say_nothing():
    assert longtail_identity.norm_name("Venice Token") == "venice"
    assert longtail_identity.norm_name("The Graph") == "graph"
    assert longtail_identity.norm_name("Pump.fun") == "pumpfun"
    # a name made only of filler keeps its words
    assert longtail_identity.norm_name("Token") == "token"
    assert longtail_identity.norm_name(None) == ""


def test_a_ticker_repeated_is_not_a_name():
    assert longtail_identity.said_names(["VVV", "Venice", "venice token"], "VVV") == ["venice"]


def test_one_listing_whose_name_matches():
    listings = [coin("venice-token", "vvv", "Venice Token", base="0xabc")]
    got, why, basis = longtail_identity.pick_listing("VVV", ["Venice"], listings, {})
    assert got["id"] == "venice-token"
    assert (why, basis) == ("name said on air matches", "name")


def test_the_only_listing_is_refused_when_the_name_disagrees():
    # MCG's CPT was not CoinPilot. One listing with the ticker proves nothing.
    listings = [coin("coinpilot", "cpt", "CoinPilot")]
    got, why, basis = longtail_identity.pick_listing("CPT", ["Captain"], listings, {"coinpilot": 900})
    assert got is None
    assert (why, basis) == ("name said on air matches no listing", "")


def test_copies_with_the_same_name_go_to_the_ranked_one():
    listings = [
        coin("bitcoin", "btc", "Bitcoin"),
        coin("bitcoin-avalanche-bridged-btc-b", "btc", "Bitcoin Avalanche Bridged (BTC.b)"),
        coin("batcat", "btc", "batcat"),
    ]
    got, why, basis = longtail_identity.pick_listing("BTC", ["Bitcoin"], listings, {"bitcoin": 1})
    assert got["id"] == "bitcoin"
    assert (why, basis) == ("name said on air matches", "name")


def test_two_listings_with_the_said_name_need_a_rank_to_choose():
    listings = [coin("orgo-1", "orgo", "Orgo AI"), coin("orgo-2", "orgo", "Orgo AI")]
    got, why, basis = longtail_identity.pick_listing("ORGO", ["Orgo AI"], listings, {})
    assert got is None
    assert why == "2 listings match the name"
    got, why, basis = longtail_identity.pick_listing("ORGO", ["Orgo AI"], listings, {"orgo-2": 640})
    assert got["id"] == "orgo-2"
    assert basis == "name"


def test_the_ticker_alone_is_enough_only_for_a_big_coin_that_owns_it():
    listings = [coin("bonk", "bonk", "Bonk"), coin("bonk-2", "bonk", "Bonk 2.0"), coin("b3", "bonk", "BONK")]
    got, why, basis = longtail_identity.pick_listing("BONK", ["Bonk"], listings, {"bonk": 155})
    assert got["id"] == "bonk"
    assert (why, basis) == ("the one top 300 coin with this ticker", "rank")
    # ranked, but too small for the ticker to decide it
    assert longtail_identity.pick_listing("BONK", ["Bonk"], listings, {"bonk": 640})[0] is None
    # two ranked coins share it
    assert longtail_identity.pick_listing("BONK", [], listings, {"bonk": 155, "bonk-2": 200})[0] is None


def test_the_only_listing_with_nothing_else_to_go_on_is_only_likely():
    listings = [coin("kledai", "kled", "KLEDAI")]
    got, why, basis = longtail_identity.pick_listing("KLED", ["Kled"], listings, {})
    assert got["id"] == "kledai"
    assert (why, basis) == ("only listing for the ticker", "weak")
    tokens = [{"symbol": "KLED", "names": ["Kled"]}]
    assert longtail_identity.identify(tokens, listings, {})[0]["status"] == "likely"


def test_a_listing_named_after_its_own_ticker_is_not_a_name_match():
    # "Cash Cat" was filed under CASH on air. The coin called CASH is another coin.
    listings = [coin("cash", "cash", "CASH", solana="CASHx")]
    got, why, basis = longtail_identity.pick_listing("CASH", ["Cash", "Cash Cat"], listings, {"cash": 195})
    assert got is None
    assert why == "name said on air matches no listing"


def test_a_top_coin_keeps_its_ticker_when_the_host_used_an_old_name():
    listings = [coin("binancecoin", "bnb", "BNB"), coin("fake", "bnb", "BNB Classic")]
    got, why, basis = longtail_identity.pick_listing("BNB", ["Binance Coin"], listings, {"binancecoin": 4})
    assert got["id"] == "binancecoin"
    assert basis == "rank"
    # outside the top 100 the old name is not enough
    assert longtail_identity.pick_listing("BNB", ["Binance Coin"], listings, {"binancecoin": 874})[0] is None


def test_a_sector_is_not_a_coin():
    listings = [coin("memecoin", "meme", "Memecoin")]
    got, why, basis = longtail_identity.pick_listing(
        "MEME", ["Meme coins (general category)", "Meme"], listings, {"memecoin": 772})
    assert got is None
    assert why == "said as a sector, not a coin"


def test_a_short_name_is_never_matched_as_a_part():
    # "sol" sits inside "solidus", which is not Solana
    listings = [coin("solidus", "sol", "Solidus"), coin("solar", "sol", "Solar")]
    assert longtail_identity.pick_listing("SOL", ["Sol"], listings, {})[0] is None


def test_no_listing():
    assert longtail_identity.pick_listing("ZERA", ["Zera"], [], {}) == (None, "no coingecko listing", "")


def test_identify_keeps_the_solana_address():
    tokens = [{"symbol": "PENGU", "names": ["Pudgy Penguins"]}, {"symbol": "ZERA", "names": ["Zera"]}]
    coins = [coin("pudgy-penguins", "pengu", "Pudgy Penguins", solana="2zMM", ethereum="")]
    rows = longtail_identity.identify(tokens, coins, {"pudgy-penguins": 80})
    assert rows[0] == {
        "symbol": "PENGU", "status": "listed", "why": "name said on air matches",
        "coingecko_id": "pudgy-penguins", "name": "Pudgy Penguins", "rank": 80,
        "solana": "2zMM", "platforms": {"solana": "2zMM"},
    }
    assert rows[1] == {"symbol": "ZERA", "status": "unresolved", "why": "no coingecko listing"}


def fake_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_the_key_goes_in_the_header_and_picks_the_pro_address():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    coingecko.Coingecko("k123", client=fake_client(handler)).coins_list()
    assert str(seen[0].url).startswith("https://pro-api.coingecko.com/api/v3/coins/list")
    assert seen[0].headers["x-cg-pro-api-key"] == "k123"
    assert "k123" not in str(seen[0].url)

    coingecko.Coingecko(client=fake_client(handler)).coins_list()
    assert str(seen[1].url).startswith("https://api.coingecko.com/api/v3/coins/list")
    assert "x-cg-pro-api-key" not in seen[1].headers


def test_onchain_without_a_key_stops_before_any_request():
    def handler(request):
        raise AssertionError("made a request")

    with pytest.raises(coingecko.NeedsKeyError):
        coingecko.Coingecko(client=fake_client(handler)).get("/onchain/networks")


def test_an_error_never_shows_the_key():
    api = coingecko.Coingecko("k123", client=fake_client(lambda r: httpx.Response(401, json={})))
    with pytest.raises(RuntimeError) as err:
        api.coins_list()
    assert "k123" not in str(err.value)
    assert "401" in str(err.value)


def test_a_rate_limit_is_waited_out(monkeypatch):
    waits = []
    monkeypatch.setattr(coingecko.time, "sleep", waits.append)
    replies = [httpx.Response(429, headers={"retry-after": "2"}), httpx.Response(200, json=[{"id": "a"}])]
    api = coingecko.Coingecko(client=fake_client(lambda r: replies.pop(0)))
    assert api.markets_page(1) == [{"id": "a"}]
    assert waits == [2.0]
    assert api.calls == 1


# --- the same question asked on Solana --------------------------------------

from app import longtail_onchain  # noqa: E402


def pool(token_id: str, created: str, reserve: str = "1000") -> dict:
    return {
        "attributes": {"pool_created_at": created, "reserve_in_usd": reserve},
        "relationships": {"base_token": {"data": {"id": token_id, "type": "token"}}},
    }


def included(token_id: str, address: str, symbol: str, name: str, cg: str | None = None) -> dict:
    return {"id": token_id, "type": "token",
            "attributes": {"address": address, "symbol": symbol, "name": name, "coingecko_coin_id": cg}}


SEARCH = {
    "data": [
        pool("solana_REAL", "2025-07-21T10:00:00Z", "21500.5"),
        pool("solana_REAL", "2025-07-20T09:00:00Z", "500"),
        pool("solana_COPY", "2025-11-02T00:00:00Z", "0"),
        pool("solana_OTHER", "2025-01-01T00:00:00Z", "999999"),
        pool("solana_GONE", "2025-01-01T00:00:00Z"),
    ],
    "included": [
        included("solana_REAL", "REAL", "ORGO", "Orgo", "orgo"),
        included("solana_COPY", "COPY", "$orgo", "Orgo"),
        included("solana_OTHER", "OTHER", "ORGOX", "Orgo X"),
    ],
}


def test_candidates_are_one_row_per_token_with_the_exact_ticker():
    rows = longtail_onchain.candidates(SEARCH, "ORGO")
    assert [r["address"] for r in rows] == ["REAL", "COPY"]
    real = rows[0]
    assert real["first_pool"] == "2025-07-20T09:00:00Z"
    assert real["liquidity_usd"] == 22000.5
    assert real["pools"] == 2
    assert real["coingecko_id"] == "orgo"
    assert rows[1]["coingecko_id"] == ""


def test_was_trading_allows_one_day_for_the_time_zone():
    assert longtail_onchain.was_trading("2025-10-22T23:00:00Z", "2025-10-22")
    assert longtail_onchain.was_trading("2025-10-23T01:00:00Z", "2025-10-22")
    assert not longtail_onchain.was_trading("2025-10-24T00:00:00Z", "2025-10-22")
    assert not longtail_onchain.was_trading("", "2025-10-22")


def test_a_copy_minted_after_the_show_cannot_be_the_token():
    cands = longtail_onchain.candidates(SEARCH, "ORGO")
    got, why = longtail_onchain.pick_onchain("ORGO", ["Orgo"], "2025-10-22", cands)
    assert got["address"] == "REAL"
    assert why == "the one coingecko listed solana token with this ticker trading when named"


def test_nothing_is_picked_when_no_token_was_trading_yet():
    cands = longtail_onchain.candidates(SEARCH, "ORGO")
    got, why = longtail_onchain.pick_onchain("ORGO", ["Orgo"], "2025-06-01", cands)
    assert got is None
    assert why == "no solana token with this ticker was trading when it was named"


def cand(address: str, name: str, first: str, cg: str = "") -> dict:
    return {"address": address, "name": name, "coingecko_id": cg, "first_pool": first, "liquidity_usd": 1.0, "pools": 1}


def test_the_name_said_on_air_picks_among_tokens_sharing_a_ticker():
    cands = [cand("A", "Cash Cat", "2026-06-10T00:00:00Z"), cand("B", "Cash Money", "2026-01-01T00:00:00Z", "cash-money")]
    got, why = longtail_onchain.pick_onchain("CASH", ["Cash", "Cash Cat"], "2026-07-01", cands)
    assert got["address"] == "A"
    assert why == "name said on air matches, and it was trading when named"


def test_a_name_said_on_air_is_not_overruled_by_the_ticker():
    # "Cash Cat" was filed under CASH. The listed Solana coin called CASH is another coin.
    cands = [cand("A", "CASH", "2025-10-05T00:00:00Z", "cash")]
    assert longtail_onchain.pick_onchain("CASH", ["Cash", "Cash Cat"], "2026-07-01", cands) == (
        None, "name said on air matches no solana token")


def test_the_ticker_alone_needs_a_token_named_after_it():
    # on air "Circle" was the company. The only CIRCLE token on Solana is called You Looked.
    cands = [cand("A", "You Looked", "2024-01-05T00:00:00Z", "you-looked")]
    assert longtail_onchain.pick_onchain("CIRCLE", ["Circle"], "2025-07-07", cands) == (
        None, "one listed solana token, but it is not named after the ticker")
    cands = [cand("A", "Goatseus Maximus", "2024-10-10T00:00:00Z", "goatseus-maximus")]
    assert longtail_onchain.pick_onchain("GOAT", ["Goat"], "2024-11-14", cands)[0]["address"] == "A"


def test_named_after():
    assert longtail_identity.named_after("KLED", "Kled AI")
    assert longtail_identity.named_after("IO", "io.net")
    assert not longtail_identity.named_after("MASK", "catwifmask")
    assert not longtail_identity.named_after("CIRCLE", None)


def test_two_unlisted_tokens_with_the_ticker_are_a_guess():
    cands = [cand("A", "Togi", "2026-01-01T00:00:00Z"), cand("B", "Togi", "2026-02-01T00:00:00Z")]
    assert longtail_onchain.pick_onchain("TOGI", ["Togi"], "2026-07-01", cands) == (
        None, "2 unlisted solana tokens share the ticker")


def test_one_unlisted_token_is_not_enough_on_its_own():
    cands = [cand("A", "Togi", "2026-01-01T00:00:00Z")]
    assert longtail_onchain.pick_onchain("TOGI", ["Togi"], "2026-07-01", cands) == (
        None, "one unlisted solana token, nothing to confirm it")


def test_two_listed_tokens_with_the_ticker_are_a_guess():
    cands = [cand("A", "Star", "2026-01-01T00:00:00Z", "star-1"), cand("B", "Star", "2026-02-01T00:00:00Z", "star-2")]
    assert longtail_onchain.pick_onchain("STAR", [], "2026-07-01", cands)[0] is None


def test_first_pool_and_liquidity_of_a_pool_list():
    pools = {"data": [pool("t", "2026-10-26T00:00:00Z", "10.5"), pool("t", "2026-10-25T16:43:15Z", "20")]}
    assert longtail_onchain.first_pool(pools) == "2026-10-25T16:43:15Z"
    assert longtail_onchain.liquidity(pools) == 30.5
    assert longtail_onchain.first_pool({"data": []}) == ""


def test_facts_reads_what_the_page_needs():
    info = {"data": {"attributes": {
        "name": "ni hao cat", "coingecko_coin_id": "ni-hao-cat-2", "gt_verified": True,
        "holders": {"count": 50254}, "twitter_handle": "iAmNihaoCat",
        "launchpad_details": {"completed_at": "2026-10-25T16:43:14Z"},
    }}}
    assert longtail_onchain.facts(info) == {
        "name": "ni hao cat", "coingecko_id": "ni-hao-cat-2", "verified": True,
        "holders": 50254, "twitter": "iAmNihaoCat", "graduated_at": "2026-10-25T16:43:14Z", "image": "",
    }
    assert longtail_onchain.facts({})["verified"] is False


def test_a_logo_is_only_taken_from_coingeckos_own_hosts():
    ok = "https://coin-images.coingecko.com/coins/images/67564/large/new-logo.png?1767815344"
    assert longtail_onchain.image_url(ok) == ok
    assert longtail_onchain.image_url("https://assets.geckoterminal.com/abc.png").startswith("https://assets.")
    assert longtail_onchain.image_url("http://coin-images.coingecko.com/x.png") == ""
    assert longtail_onchain.image_url("https://evil.example/x.png") == ""
    assert longtail_onchain.image_url("javascript:alert(1)") == ""
    assert longtail_onchain.image_url("missing.png") == ""
    assert longtail_onchain.image_url(None) == ""


def test_a_timeout_is_tried_again(monkeypatch):
    waits = []
    monkeypatch.setattr(coingecko.time, "sleep", waits.append)
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) < 3:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json=[{"id": "a"}])

    api = coingecko.Coingecko("k123", client=fake_client(handler))
    assert api.markets_page(1) == [{"id": "a"}]
    assert waits == [5.0, 10.0]


def test_a_dead_line_gives_up_without_showing_the_key(monkeypatch):
    monkeypatch.setattr(coingecko.time, "sleep", lambda s: None)

    def handler(request):
        raise httpx.ConnectError("down", request=request)

    api = coingecko.Coingecko("k123", client=fake_client(handler))
    with pytest.raises(RuntimeError) as err:
        api.coins_list()
    assert "did not answer" in str(err.value)
    assert "k123" not in str(err.value)


# --- when it was said, and the price then and after -------------------------

from app import longtail_prices  # noqa: E402

D = longtail_prices.DAY
JUL1 = longtail_prices.day_start("2026-07-01")


def test_post_time_matches_two_broadcasts_checked_by_hand():
    # X reported 1794589744 and 1792513767 as these broadcasts' start times
    assert int(longtail_prices.post_time("2121289256505135264")) == 1794589745
    assert int(longtail_prices.post_time(2112581977006317587)) == 1792513767


def test_said_at_for_a_show_recorded_off_x():
    start = longtail_prices.post_time("2088002434253922358")
    assert longtail_prices.said_at("x-2088002434253922358", 5600.9, {}) == start + 5600.9


def test_said_at_for_a_youtube_stream_paired_with_its_broadcast():
    links = {"0YjNERA7ayY": {"broadcast": "b", "offset": -2, "post": "2121289256505135264"}}
    start = longtail_prices.post_time("2121289256505135264")
    assert longtail_prices.said_at("0YjNERA7ayY", 100, links) == start + 98


def test_said_at_is_unknown_without_a_broadcast_or_inside_an_unmeasured_gap():
    assert longtail_prices.said_at("abc", 100, {}) is None
    assert longtail_prices.said_at("abc", 100, {"abc": {"broadcast": "b", "offset": 0}}) is None
    sections = {"abc": {"post": "2107450624644423804", "sections": [
        {"from": 0, "offset": 0, "to": 3090}, {"from": 3155, "offset": -5, "to": None}]}}
    start = longtail_prices.post_time("2107450624644423804")
    assert longtail_prices.said_at("abc", 3000, sections) == start + 3000
    assert longtail_prices.said_at("abc", 3100, sections) is None
    assert longtail_prices.said_at("abc", 4000, sections) == start + 3995


def test_first_after_skips_what_was_said_before_the_token_traded():
    # "ansem" in 2024 was not the token that launched in June 2026
    dates = {"old": {"date": "2024-07-29", "format": "stream"},
             "new": {"date": "2026-06-20", "format": "stream"},
             "day": {"date": "2026-06-16", "format": "interview"}}
    moments = [moment("new", 50), moment("old", 10), moment("day", 900), moment("day", 30), moment("nowhere", 1)]
    got = longtail_prices.first_after(moments, dates, "2026-06-16T08:00:00Z")
    assert (got["episode_id"], got["start_seconds"], got["date"]) == ("day", 30.0, "2026-06-16")
    assert longtail_prices.first_after([moment("old", 10)], dates, "2026-06-16T08:00:00Z") is None


def candle(day_offset: int, close: float, high: float | None = None) -> list:
    return [JUL1 + day_offset * D, close, high or close, close, close, 1000.0]


DAYS = [candle(0, 1.0), candle(1, 2.0, high=5.0), candle(7, 3.0), candle(30, 0.5), candle(40, 0.4)]


def test_close_on_a_day_and_none_when_it_did_not_trade():
    assert longtail_prices.close_on(DAYS, "2026-07-02") == 2.0
    assert longtail_prices.close_on(DAYS, "2026-07-04") is None


def test_candle_at_is_the_last_one_open_by_then():
    assert longtail_prices.candle_at(DAYS, JUL1 + 3 * D)[0] == JUL1 + D
    assert longtail_prices.candle_at(DAYS, JUL1 - 1) is None


def test_after_seven_and_thirty_days():
    said = JUL1 + 3600
    assert longtail_prices.after(DAYS, said, 7) == 3.0
    assert longtail_prices.after(DAYS, said, 30) == 0.5
    # day 60 has not happened in this series
    assert longtail_prices.after(DAYS, said, 60) is None


def test_after_is_none_when_the_token_stopped_trading():
    dead = [candle(0, 1.0), candle(1, 0.2), candle(40, 0.1)]
    # nothing in the week up to day 30: no price to report
    assert longtail_prices.after(dead, JUL1, 30) is None


def test_peak_is_the_highest_close_from_the_day_it_was_named():
    # day 1 wicked to 5.0 and closed at 2.0: the wick is not the peak
    assert longtail_prices.peak_since(DAYS, JUL1 + D + 60) == {"price": 3.0, "date": "2026-07-08"}
    assert longtail_prices.peak_since(DAYS, JUL1) == {"price": 3.0, "date": "2026-07-08"}
    assert longtail_prices.peak_since(DAYS, JUL1 + 8 * D) == {"price": 0.5, "date": "2026-07-31"}
    assert longtail_prices.peak_since(DAYS, JUL1 + 90 * D) is None


def test_change_is_a_percent_and_none_without_both_prices():
    assert longtail_prices.change(2.0, 3.0) == 50.0
    assert longtail_prices.change(0.0235, 0.0052) == -77.9
    assert longtail_prices.change(None, 3.0) is None
    assert longtail_prices.change(2.0, None) is None
    assert longtail_prices.change(0, 3.0) is None


def test_outcome_puts_it_together():
    got = longtail_prices.outcome(1.0, JUL1 + 3600, DAYS, 0.4)
    assert got == {"price": 1.0, "d7": 200.0, "d30": -50.0, "now": -60.0, "peak": 200.0, "peak_date": "2026-07-08"}


def test_day_end_is_the_last_second_of_the_day():
    assert longtail_prices.day_end("2026-07-01") == JUL1 + D - 1


def test_watch_link_opens_the_broadcast_at_the_same_moment():
    links = {"abc": {"broadcast": "https://x.com/i/broadcasts/1B", "offset": -2, "post": "1"},
             "cut": {"broadcast": "https://x.com/i/broadcasts/2B", "post": "1",
                     "sections": [{"from": 0, "offset": 0, "to": 100}]}}
    yt = "https://www.youtube.com/watch?v=abc&t=100s"
    assert longtail_prices.watch_link(yt, "abc", 100, links) == "https://x.com/i/broadcasts/1B?t=98"
    assert longtail_prices.watch_link(yt, "abc", 1, links) == "https://x.com/i/broadcasts/1B?t=0"
    # not on X, or in a stretch nobody measured: keep the link it came with
    assert longtail_prices.watch_link(yt, "other", 100, links) == yt
    assert longtail_prices.watch_link(yt, "cut", 500, links) == yt


def test_chart_starts_two_weeks_before_and_is_thinned():
    days = [candle(i, float(i + 1)) for i in range(400)]
    got = longtail_prices.chart(days, JUL1 + 100 * D)
    assert got[0] == [JUL1 + 86 * D, 87.0]
    assert got[-1] == [JUL1 + 399 * D, 400.0]
    assert len(got) == 160
    assert longtail_prices.chart(days[:5], JUL1) == [[JUL1 + i * D, float(i + 1)] for i in range(5)]


def mention(now, peak=None, d7=None, d30=None) -> dict:
    return {"now": now, "peak": peak, "d7": d7, "d30": d30}


BOARD = [
    {"symbol": "AAA", "order": ["mcg", "threadguy"], "first_show": "mcg",
     "shows": {"mcg": mention(-90.0, 200.0, 10.0, -20.0), "threadguy": mention(-95.0, 50.0)}},
    {"symbol": "BBB", "order": ["threadguy"], "first_show": "threadguy",
     "shows": {"threadguy": mention(40.0, 300.0, -5.0, 60.0)}},
    {"symbol": "CCC", "order": ["mcg", "rasmr"], "first_show": "", "tied_first": ["mcg", "rasmr"],
     "shows": {"mcg": mention(None), "rasmr": mention(-10.0, 5.0)}},
]


def test_summary_counts_each_token_once_at_its_first_mention():
    got = longtail_prices.summary(BOARD)
    assert got["tokens"] == 3
    assert got["mentions"] == 5
    # CCC's first mention has no price today, so it is not in the share
    assert (got["priced"], got["below"]) == (2, 1)
    assert got["median_now"] == -25.0
    assert got["median_peak"] == 250.0
    assert got["median_d30"] == 20.0


def test_by_show_is_each_shows_own_record():
    rows = {r["show"]: r for r in longtail_prices.by_show(BOARD, ["mcg", "threadguy", "rasmr", "podcast"])}
    assert rows["mcg"]["tokens"] == 2
    # first only counts where another show also named it, and a tie is nobody's
    assert rows["mcg"]["first"] == 1
    assert rows["threadguy"]["first"] == 0
    assert rows["threadguy"]["median_now"] == -27.5
    assert (rows["threadguy"]["above"], rows["threadguy"]["priced"]) == (1, 2)
    assert rows["podcast"]["tokens"] == 0
    assert rows["podcast"]["median_now"] is None


def test_pools_before_lists_the_pools_that_existed_that_day_deepest_first():
    pools = {"data": [
        {"attributes": {"address": "NEW", "pool_created_at": "2026-05-01T00:00:00Z", "reserve_in_usd": "900000"}},
        {"attributes": {"address": "OLD", "pool_created_at": "2023-01-05T08:16:55Z", "reserve_in_usd": "20094.8"}},
        {"attributes": {"address": "TINY", "pool_created_at": "2023-02-01T00:00:00Z", "reserve_in_usd": "12"}},
    ]}
    assert longtail_onchain.pools_before(pools, "2024-08-29") == ["OLD", "TINY"]
    assert longtail_onchain.pools_before(pools, "2026-06-01") == ["NEW", "OLD", "TINY"]
    assert longtail_onchain.pools_before(pools, "2022-12-31") == []
    assert longtail_onchain.pools_before({}, "2024-08-29") == []


def test_mentions_after_gives_the_next_ones_too():
    dates = {"a": {"date": "2026-06-16", "format": "stream"}, "b": {"date": "2026-06-20", "format": "stream"},
             "old": {"date": "2024-07-29", "format": "stream"}}
    moments = [moment("b", 50), moment("old", 10), moment("a", 900), moment("a", 30)]
    got = longtail_prices.mentions_after(moments, dates, "2026-06-16T08:00:00Z", limit=2)
    assert [(m["episode_id"], m["start_seconds"]) for m in got] == [("a", 30.0), ("a", 900.0)]
    assert len(longtail_prices.mentions_after(moments, dates, "2026-06-16T08:00:00Z")) == 3


def test_verdict_key_names_one_mention():
    m = {"episode_id": "abc", "start_seconds": 3112.7}
    assert longtail_prices.verdict_key("ANSEM", "mcg", m) == "ANSEM|mcg|abc|3112"


def test_first_kept_skips_a_rejected_mention_and_stops_at_an_unread_one():
    ms = [{"episode_id": "a", "start_seconds": 10.0}, {"episode_id": "b", "start_seconds": 20.0},
          {"episode_id": "c", "start_seconds": 30.0}]
    no = {"keep": False, "why": "about the person, not the coin"}
    yes = {"keep": True, "why": "names the coin and its price"}
    assert longtail_prices.first_kept("ANSEM", "mcg", ms, {"ANSEM|mcg|a|10": no, "ANSEM|mcg|b|20": yes}) == ms[1]
    # the first was never read, so nothing later may be called the first
    assert longtail_prices.first_kept("ANSEM", "mcg", ms, {"ANSEM|mcg|b|20": yes}) is None
    # every one read was rejected
    assert longtail_prices.first_kept("ANSEM", "mcg", ms[:1], {"ANSEM|mcg|a|10": no}) is None
    assert longtail_prices.first_kept("ANSEM", "mcg", [], {}) is None
    # a verdict for another show is not this show's verdict
    assert longtail_prices.first_kept("ANSEM", "rasmr", ms, {"ANSEM|mcg|a|10": yes}) is None


def test_passage_shows_the_lines_around_the_moment():
    lines = [{"t": 30.0, "text": "too early"}, {"t": 100.0, "text": "before"}, {"t": 160.0, "text": "the line"},
             {"t": 240.0, "text": "after"}, {"t": 400.0, "text": "too late"}]
    assert longtail_prices.passage(lines, 160.0) == "   [1:40] before\n>> [2:40] the line\n   [4:00] after"
    assert longtail_prices.passage([], 160.0) == ""


def test_a_possessive_is_the_same_name():
    assert longtail_identity.norm_name("Trump's coin") == "trump"
    assert longtail_identity.said_names(["Trump", "Trump Coin", "Trump's coin"], "TRUMP") == []


def test_one_shows_misheard_name_does_not_block_the_others():
    # rasmr's transcript filed "cards" under Cardano
    listings = [coin("collector-crypt", "cards", "Collector Crypt", solana="CARDS")]
    token = {"symbol": "CARDS", "names": ["Cards", "Cardano"],
             "shows": {"mcg": {"names": ["Cards"]}, "rasmr": {"names": ["Cardano"]}}}
    got, why, basis = longtail_identity.pick_for_token(token, listings, {"collector-crypt": 182})
    assert got["id"] == "collector-crypt"
    assert basis == "rank"
    # pooled, the wrong name would have blocked it
    assert longtail_identity.pick_listing("CARDS", token["names"], listings, {"collector-crypt": 182})[0] is None


def test_two_shows_pointing_at_two_coins_is_left_unanswered():
    listings = [coin("mars-a", "mars", "Marscoin"), coin("mars-b", "mars", "Mars Rover")]
    token = {"symbol": "MARS", "names": ["Marscoin", "Mars Rover"],
             "shows": {"mcg": {"names": ["Marscoin"]}, "rasmr": {"names": ["Mars Rover"]}}}
    assert longtail_identity.pick_for_token(token, listings, {}) == (None, "the shows point at different coins", "")


def test_a_token_with_no_per_show_names_uses_the_pooled_ones():
    listings = [coin("venice-token", "vvv", "Venice Token")]
    got, why, basis = longtail_identity.pick_for_token({"symbol": "VVV", "names": ["Venice"]}, listings, {})
    assert got["id"] == "venice-token" and basis == "name"


def test_the_line_up_keeps_each_shows_own_names():
    mcg = longtail.first_mentions([asset("CARDS", [moment("ep1", 10)], name="Cards")], DATES)
    rasmr = longtail.first_mentions([asset("CARDS", [moment("ep2", 10)], name="Cardano")], DATES)
    token = longtail.line_up({"mcg": mcg, "rasmr": rasmr})[0]
    assert token["shows"]["mcg"]["names"] == ["Cards"]
    assert token["shows"]["rasmr"]["names"] == ["Cardano"]
    assert token["names"] == ["Cards", "Cardano"]


def test_wrapped_and_bridged_copies_are_recognised():
    assert longtail_onchain.is_copy("Wrapped Ether (Wormhole)")
    assert longtail_onchain.is_copy("TerraUSD (Wormhole)")
    assert longtail_onchain.is_copy("Bridged MAGA (Wormhole)")
    assert not longtail_onchain.is_copy("Kled AI")
    assert not longtail_onchain.is_copy(None)


def test_only_tokens_that_began_on_solana_belong_on_the_board():
    assert longtail_onchain.not_a_solana_token({"asset_platform_id": "solana", "categories": ["Meme"]}) == ""
    assert longtail_onchain.not_a_solana_token({"asset_platform_id": "ethereum"}) == "native to ethereum"
    # ApeCoin has its own chain now, so Coingecko gives it no platform at all
    assert longtail_onchain.not_a_solana_token({"asset_platform_id": None}) == "the coin of its own chain"
    assert longtail_onchain.not_a_solana_token(
        {"asset_platform_id": "solana", "categories": ["Stablecoins", "USD Stablecoin"]}) == "a stablecoin"


def test_only_matches_the_transcript_can_settle_go_to_reading():
    from scripts import build_longtail

    base = {"solana": "MINT", "first_pool": "2026-08-30T00:00:00Z"}
    assert build_longtail.worth_reading({**base, "status": "listed"})
    # Coingecko's only listing for ZCAT is called Anonymous Cat
    assert build_longtail.worth_reading({**base, "status": "likely", "coingecko_id": "anonymous-cat"})
    # a token with the name but no listing could be any copy
    assert not build_longtail.worth_reading({**base, "status": "likely"})
    assert not build_longtail.worth_reading({**base, "status": "unresolved", "coingecko_id": "x"})
    assert not build_longtail.worth_reading({"status": "listed", "first_pool": "2026-08-30"})
    assert not build_longtail.worth_reading({"status": "listed", "solana": "MINT"})


def test_a_token_named_at_its_top_peaks_at_zero_not_below():
    # named at 1.0 in the minute, every close after it was lower
    days = [candle(0, 0.99), candle(1, 0.8), candle(7, 0.5), candle(30, 0.2)]
    got = longtail_prices.outcome(1.0, JUL1 + 3600, days, 0.2)
    assert got["peak"] == 0.0
    assert got["peak_date"] == "2026-07-01"
    assert got["now"] == -80.0
    # with no price it has no peak either
    assert longtail_prices.outcome(None, JUL1, days, 0.2)["peak"] is None
