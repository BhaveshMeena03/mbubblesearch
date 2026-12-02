"""A small Coingecko API client for the who-was-early board.

With COINGECKO_API_KEY set it talks to the Pro API, onchain endpoints
included. Without it only the keyless public endpoints work.

    https://docs.coingecko.com/reference/authentication
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent

PRO = "https://pro-api.coingecko.com/api/v3"
PUBLIC = "https://api.coingecko.com/api/v3"
KEY_HEADER = "x-cg-pro-api-key"

TIMEOUT = 30.0
TRIES = 4


def api_key() -> str:
    """COINGECKO_API_KEY from the environment, else from .env. '' if unset."""
    key = os.environ.get("COINGECKO_API_KEY", "")
    env = ROOT / ".env"
    if not key and env.is_file():
        for line in env.read_text().splitlines():
            if line.startswith("COINGECKO_API_KEY="):
                key = line.split("=", 1)[1].strip().strip("\"'")
    # pasted keys pick up spaces and newlines, a real one is plain ASCII
    return "".join(ch for ch in key if 0x21 <= ord(ch) <= 0x7E)


class NeedsKeyError(RuntimeError):
    """An onchain endpoint was asked for with no key set."""


class Coingecko:
    def __init__(self, api_key: str | None = None, client: httpx.Client | None = None):
        self.api_key = api_key or ""
        self.base = PRO if self.api_key else PUBLIC
        self._client = client or httpx.Client(timeout=TIMEOUT)
        self.calls = 0

    def get(self, path: str, **params):
        """GET one endpoint. Waits and tries again when rate limited."""
        if path.startswith("/onchain") and not self.api_key:
            raise NeedsKeyError("set COINGECKO_API_KEY to use the onchain endpoints")
        headers = {"accept": "application/json"}
        if self.api_key:
            headers[KEY_HEADER] = self.api_key
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(TRIES):
            try:
                resp = self._client.get(self.base + path, params=params, headers=headers)
            except httpx.TransportError:
                # a timeout or a dropped connection, not an answer
                if attempt + 1 == TRIES:
                    raise RuntimeError(f"coingecko did not answer on {path}") from None
                time.sleep(5.0 * (attempt + 1))
                continue
            if resp.status_code == 429 and attempt + 1 < TRIES:
                wait = float(resp.headers.get("retry-after") or 0) or 15.0 * (attempt + 1)
                time.sleep(min(wait, 90.0))
                continue
            if resp.status_code >= 400:
                # the key rides in a header, so the URL is safe to show
                raise RuntimeError(f"coingecko {resp.status_code} on {path}")
            self.calls += 1
            return resp.json()
        raise RuntimeError(f"coingecko kept rate limiting {path}")

    def coins_list(self, inactive: bool = False) -> list[dict]:
        """Every coin with its id, symbol, name and contract addresses."""
        return self.get(
            "/coins/list",
            include_platform="true",
            status="inactive" if inactive else None,
        )

    def markets_page(self, page: int, per_page: int = 250) -> list[dict]:
        """One page of coins by market cap, biggest first."""
        return self.get(
            "/coins/markets",
            vs_currency="usd",
            order="market_cap_desc",
            per_page=per_page,
            page=page,
        )
