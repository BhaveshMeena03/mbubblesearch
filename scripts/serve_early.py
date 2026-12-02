"""Run the who-was-early page on its own, with no API keys.

    python scripts/serve_early.py            # http://localhost:8151/early
    python scripts/serve_early.py --port 9000

The full site needs keys for search. This page does not: it reads the board
and the charts that are committed in data/, so this serves just those and
the page. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import longtail, longtail_prices  # noqa: E402

DEMO = ROOT / "demo"
BOARD = ROOT / "data" / "early.json"
CHARTS = ROOT / "data" / "early_charts.json"


def board() -> dict:
    shipped = json.loads(BOARD.read_text())
    tokens = shipped.get("tokens") or []
    return {
        "built_at": shipped.get("built_at"),
        "checked": shipped.get("checked") or {},
        "summary": longtail_prices.summary(tokens),
        "shows": longtail_prices.by_show(tokens, list(longtail.SHOWS)),
        "tokens": tokens,
    }


def chart(symbol: str) -> dict | None:
    ticker = longtail.clean_symbol(symbol)
    points = (json.loads(CHARTS.read_text()).get("charts") or {}).get(ticker) if ticker else None
    return {"symbol": ticker, "chart": points} if points else None


def answer(path: str) -> tuple[int, str, bytes]:
    """status, content type and body for one request path."""
    path = unquote(urlparse(path).path)
    if path in ("/", "/early", "/home"):
        return 200, "text/html; charset=utf-8", (DEMO / "early.html").read_bytes()
    if path == "/v1/early":
        return 200, "application/json", json.dumps(board()).encode()
    if path == "/v1/early/charts":
        return 200, "application/json", json.dumps({"charts": json.loads(CHARTS.read_text()).get("charts") or {}}).encode()
    parts = path.strip("/").split("/")
    if len(parts) == 4 and parts[:2] == ["v1", "early"] and parts[3] == "chart":
        found = chart(parts[2])
        if found:
            return 200, "application/json", json.dumps(found).encode()
        return 404, "application/json", b'{"detail":"no chart for that ticker"}'
    if path.startswith("/demo/"):
        # only files that really are inside demo/, whatever the path says
        target = (DEMO / path[len("/demo/"):]).resolve()
        if target.is_file() and DEMO.resolve() in target.parents:
            kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            return 200, kind, target.read_bytes()
    return 404, "text/plain; charset=utf-8", b"not found"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        status, kind, body = answer(self.path)
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8151)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"who was early: http://localhost:{args.port}/early  (ctrl-c to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
