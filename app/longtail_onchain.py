"""Find a ticker's token on Solana, and check it was trading when it was named.

Copies of a token are minted after the real one gets attention, so the
first test is the date: a token that had no pool on the day a host said its
ticker cannot be the one the host meant.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.longtail_identity import (
    named_after,
    norm_name,
    part_of_name,
    said_names,
    same_name,
)

NETWORK = "solana"

# An upload dated the 5th can be a stream that ran into the 6th in UTC.
SLACK_DAYS = 1


def _ticker(raw: str | None) -> str:
    return (raw or "").strip().lstrip("$").upper()


def candidates(search: dict, symbol: str) -> list[dict]:
    """Every token in a pool search whose ticker is exactly this one.

    One row per token address: its pools are added up and the earliest
    one kept.
    """
    tokens = {t["id"]: t["attributes"] for t in search.get("included") or [] if t.get("type") == "token"}
    out: dict[str, dict] = {}
    for pool in search.get("data") or []:
        ref = ((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}
        token = tokens.get(ref.get("id"))
        if not token or _ticker(token.get("symbol")) != symbol:
            continue
        attrs = pool.get("attributes") or {}
        row = out.setdefault(token["address"], {
            "address": token["address"],
            "name": token.get("name") or "",
            "coingecko_id": token.get("coingecko_coin_id") or "",
            "first_pool": "",
            "liquidity_usd": 0.0,
            "pools": 0,
        })
        row["pools"] += 1
        row["liquidity_usd"] += float(attrs.get("reserve_in_usd") or 0)
        created = attrs.get("pool_created_at") or ""
        if created and (not row["first_pool"] or created < row["first_pool"]):
            row["first_pool"] = created
    return list(out.values())


def first_pool(pools: dict) -> str:
    """The earliest pool in a token's pool list, '' when it has none."""
    made = [(p.get("attributes") or {}).get("pool_created_at") or "" for p in pools.get("data") or []]
    made = [m for m in made if m]
    return min(made) if made else ""


def liquidity(pools: dict) -> float:
    return sum(float((p.get("attributes") or {}).get("reserve_in_usd") or 0) for p in pools.get("data") or [])


def was_trading(first: str, said: str) -> bool:
    """Did the token have a pool by the day it was named? said is YYYY-MM-DD."""
    if not first or not said:
        return False
    limit = date.fromisoformat(said) + timedelta(days=SLACK_DAYS)
    return date.fromisoformat(first[:10]) <= limit


def pick_onchain(symbol: str, names: list[str], said: str,
                 cands: list[dict]) -> tuple[dict | None, str]:
    """The Solana token this ticker meant on that day, and why. None for a guess."""
    if not cands:
        return None, "no solana token with this ticker"
    alive = [c for c in cands if was_trading(c["first_pool"], said)]
    if not alive:
        return None, "no solana token with this ticker was trading when it was named"

    heard = said_names(names, symbol)
    if heard:
        named = [(c, norm_name(c["name"])) for c in alive]
        named = [(c, n) for c, n in named if n and n != symbol.lower()]
        for test in (same_name, part_of_name):
            agree = [c for c, n in named if test(heard, n)]
            if len(agree) == 1:
                return agree[0], "name said on air matches, and it was trading when named"
            if len(agree) > 1:
                listed = [c for c in agree if c["coingecko_id"]]
                if len(listed) == 1:
                    return listed[0], "name matches, the one of them listed on coingecko"
                return None, f"{len(agree)} solana tokens match the name"

        # A name was said and no token here carries it. The ticker alone
        # must not overrule that: "Cash Cat" is not the coin called CASH.
        return None, "name said on air matches no solana token"

    listed = [c for c in alive if c["coingecko_id"]]
    if len(listed) > 1:
        return None, f"{len(listed)} listed solana tokens share the ticker"
    if len(listed) == 1:
        if named_after(symbol, listed[0]["name"]):
            return listed[0], "the one coingecko listed solana token with this ticker trading when named"
        return None, "one listed solana token, but it is not named after the ticker"
    if len(alive) > 1:
        return None, f"{len(alive)} unlisted solana tokens share the ticker"
    return None, "one unlisted solana token, nothing to confirm it"


def facts(info: dict) -> dict:
    """What Coingecko says about one token, for the hand check and the page."""
    a = (info.get("data") or {}).get("attributes") or {}
    launch = a.get("launchpad_details") or {}
    return {
        "name": a.get("name") or "",
        "coingecko_id": a.get("coingecko_coin_id") or "",
        "verified": bool(a.get("gt_verified")),
        "holders": (a.get("holders") or {}).get("count"),
        "twitter": a.get("twitter_handle") or "",
        "graduated_at": launch.get("completed_at") or "",
        "image": image_url(a.get("image_url")),
    }


def image_url(raw: str | None) -> str:
    """A token's logo, only when it is an https address on Coingecko's own hosts."""
    url = (raw or "").strip()
    for host in ("https://coin-images.coingecko.com/", "https://assets.coingecko.com/",
                 "https://assets.geckoterminal.com/"):
        if url.startswith(host):
            return url
    return ""


def pools_before(pools: dict, day: str) -> list[str]:
    """A token's pools that already existed on this day, deepest first.

    A token's own price history follows its busiest pool today, and that
    pool is often younger than the day a show named the token. The deepest
    old pool is tried first, but its history can have holes, so the caller
    gets all of them to work through.
    """
    old = []
    for p in pools.get("data") or []:
        a = p.get("attributes") or {}
        made = (a.get("pool_created_at") or "")[:10]
        if made and made <= day and a.get("address"):
            old.append((float(a.get("reserve_in_usd") or 0), a["address"]))
    return [address for _, address in sorted(old, reverse=True)]


def is_copy(name: str | None) -> bool:
    """A wrapped or bridged copy of a coin that lives on another chain."""
    lowered = (name or "").lower()
    return any(word in lowered for word in ("wormhole", "bridged", "wrapped", "portal"))


def not_a_solana_token(coin: dict) -> str:
    """Why a Coingecko coin is not a token that began on Solana, '' if it is.

    coin is the answer from /coins/{id}. A coin with no platform of its own
    is the native coin of some chain, and a stablecoin was never "early".
    """
    if any("stablecoin" in (c or "").lower() for c in coin.get("categories") or []):
        return "a stablecoin"
    home = coin.get("asset_platform_id")
    if home is None:
        return "the coin of its own chain"
    if home != NETWORK:
        return f"native to {home}"
    return ""
