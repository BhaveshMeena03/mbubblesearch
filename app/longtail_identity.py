"""Which coin a ticker said on air really is.

Several coins share most tickers, and the small ones are named to collide.
So a ticker alone never decides it. The name the host said has to agree
with the listing, and when nothing agrees the answer is "not known yet".
"""

from __future__ import annotations

import re

# Words that say nothing about which coin it is.
FILLER = {
    "the", "token", "coin", "protocol", "network", "finance", "official",
    "dao", "labs", "app", "chain", "on", "of",
}

MIN_PART = 4


def norm_name(name: str | None) -> str:
    """'Venice Token' -> 'venice'. Lower case, letters and digits only."""
    # "Trump's coin" is the same name as "Trump coin"
    text = re.sub(r"['\u2019]s\b", "", (name or "").lower())
    words = re.findall(r"[a-z0-9]+", text)
    kept = [w for w in words if w not in FILLER]
    return "".join(kept or words)


# A host using a ticker for a whole sector is not naming a coin.
NOT_A_COIN = ("category", "narrative", "sector", "ecosystem", "general")

# How big a coin has to be before its ticker alone is enough.
TICKER_ALONE = 300
NAME_DIFFERS = 100


def said_names(names: list[str], symbol: str) -> list[str]:
    """The names heard on air that are more than the ticker repeated."""
    out = []
    for name in names:
        n = norm_name(name)
        if n and n != symbol.lower() and n not in out:
            out.append(n)
    return out


def named_after(symbol: str, name: str | None) -> bool:
    """Is the coin plainly named after its ticker? KLED and 'Kled AI', yes.
    CIRCLE and 'You Looked', no."""
    return norm_name(name).startswith(symbol.lower())


def same_name(said: list[str], listed: str) -> bool:
    return listed in said


def part_of_name(said: list[str], listed: str) -> bool:
    for s in said:
        short, long = sorted((s, listed), key=len)
        if len(short) >= MIN_PART and short in long:
            return True
    return False


def _ranked(coins: list[dict], rank: dict[str, int]) -> list[dict]:
    return sorted((c for c in coins if c["id"] in rank), key=lambda c: rank[c["id"]])


def pick_listing(symbol: str, names: list[str], listings: list[dict],
                 rank: dict[str, int]) -> tuple[dict | None, str, str]:
    """The listing this ticker means, why, and on what basis.

    listings: every coin on Coingecko with this ticker.
    rank: coin id -> market cap rank, for the biggest coins only.
    Basis is "name" (the name said on air agrees), "rank" (a big coin that
    owns the ticker), "weak" (the only listing, nothing else to go on) or
    "" when choosing would be a guess.
    """
    if not listings:
        return None, "no coingecko listing", ""
    if any(word in (name or "").lower() for name in names for word in NOT_A_COIN):
        return None, "said as a sector, not a coin", ""
    said = said_names(names, symbol)
    ranked = _ranked(listings, rank)

    if not said:
        # Only the ticker was said. Enough for a big coin that owns it.
        if len(ranked) == 1 and rank[ranked[0]["id"]] <= TICKER_ALONE:
            return ranked[0], f"the one top {TICKER_ALONE} coin with this ticker", "rank"
        if len(listings) == 1:
            return listings[0], "only listing for the ticker", "weak"
        return None, "only the ticker was said", ""

    # A listing whose own name is just the ticker says nothing either way.
    named = [(c, norm_name(c["name"])) for c in listings]
    named = [(c, n) for c, n in named if n and n != symbol.lower()]
    for label, test in (("name said on air matches", same_name),
                        ("name said on air is part of the listing", part_of_name)):
        agree = [c for c, n in named if test(said, n)]
        if len(agree) == 1:
            return agree[0], label, "name"
        if len(agree) > 1:
            top = _ranked(agree, rank)
            if top:
                return top[0], f"{label}, biggest of {len(agree)}", "name"
            return None, f"{len(agree)} listings match the name", ""
    if len(ranked) == 1 and rank[ranked[0]["id"]] <= NAME_DIFFERS:
        return ranked[0], f"the one top {NAME_DIFFERS} coin with this ticker, named differently", "rank"
    return None, "name said on air matches no listing", ""


STATUS = {"name": "listed", "rank": "listed", "weak": "likely", "": "unresolved"}

STRENGTH = {"name": 3, "rank": 2, "weak": 1, "": 0}


def pick_for_token(token: dict, listings: list[dict], rank: dict[str, int]) -> tuple[dict | None, str, str]:
    """Ask each show's own names first, then all of them pooled.

    One show's transcript mishearing a name ("Cardano" for "cards") must
    not block a match the other shows agree on. Two shows pointing at two
    different coins is a real conflict and stays unanswered.
    """
    picks = []
    for show in (token.get("shows") or {}).values():
        names = show.get("names")
        if names is None:
            continue
        coin, why, basis = pick_listing(token["symbol"], names, listings, rank)
        if coin is not None:
            picks.append((coin, why, basis))
    if len({coin["id"] for coin, _, _ in picks}) > 1:
        return None, "the shows point at different coins", ""
    if picks:
        return max(picks, key=lambda p: STRENGTH[p[2]])
    return pick_listing(token["symbol"], token.get("names") or [], listings, rank)


def identify(tokens: list[dict], coins: list[dict], rank: dict[str, int]) -> list[dict]:
    """One identity row per token from the line-up."""
    by_symbol: dict[str, list[dict]] = {}
    for coin in coins:
        by_symbol.setdefault((coin.get("symbol") or "").upper(), []).append(coin)
    out = []
    for token in tokens:
        symbol = token["symbol"]
        coin, why, basis = pick_for_token(token, by_symbol.get(symbol, []), rank)
        row = {"symbol": symbol, "status": STATUS[basis], "why": why}
        if coin:
            platforms = {k: v for k, v in (coin.get("platforms") or {}).items() if k and v}
            row.update({
                "coingecko_id": coin["id"],
                "name": coin["name"],
                "rank": rank.get(coin["id"]),
                "solana": platforms.get("solana", ""),
                "platforms": platforms,
            })
        out.append(row)
    return out
