"""Three questions for each episode's page, written once and shipped.

    .venv/bin/python scripts/episode_questions.py --dry-run --limit 5
    .venv/bin/python scripts/episode_questions.py            # every page without them
    .venv/bin/python scripts/episode_questions.py --limit 40 # the morning job

An episode page has a box that asks that one recording. An empty box asks
the visitor to think of something about a show they have not watched, so
under it are three questions the episode answers.

They are written from the summary the page already shows, and only from
it: a question naming somebody or a figure the summary does not have is
thrown away (summarize_threadguy.unsupported, the check the notes
themselves pass). Two calls at a time, because the proxy is shared with
the live site. Kept after every page, so stopping it loses nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from anthropic import AsyncAnthropic  # noqa: E402

from app.config import anthropic_client_kwargs, get_settings  # noqa: E402
from scripts import summarize_threadguy as held  # noqa: E402

OUT = ROOT / "data" / "episode_questions.json"
AT_ONCE = 2
SHORTEST, LONGEST = 15, 95
# Words that need the page around them. The question is also sent to the
# search over every show, where "this episode" means nothing.
_POINTS_AT_THE_PAGE = re.compile(
    r"\b(?:this|the)\s+(?:episode|show|stream|podcast|video|interview|summary|recording"
    r"|hosts?|guests?|speakers?)\b", re.I)

SYSTEM = """\
You write the three example questions shown beside a search box that \
searches one recording of a crypto or finance show. You are given the \
recording's title and a summary of it.

Return ONLY a JSON array of three strings.

Each question:
- is answered by something specific in the summary, and each by a \
different part of it
- is what somebody curious about that subject would type: plain words, \
under 80 characters, ending in a question mark
- names the person, project or coin it is about, spelled as the summary \
spells it, and says nothing the summary does not
- starts with what, why, how, who, when or which, and cannot be answered \
yes or no
- never says "this episode", "the show" or "the host"
"""


def tidy(question: object) -> str:
    text = held.plain(" ".join(str(question or "").split()))
    return text.strip().strip('"').strip()


def fits(question: str, said: str) -> bool:
    """A question that can go on the page as it is. `said` in lowercase."""
    return (SHORTEST <= len(question) <= LONGEST and question.endswith("?")
            and question.count("?") == 1 and "—" not in question and "–" not in question
            and not re.search(r"[<>{}\[\]*]", question)
            and not _POINTS_AT_THE_PAGE.search(question)
            and not held.unsupported(question, said))


def read(raw: str, said: str) -> list[str]:
    """The questions worth keeping out of a model's reply, in its order."""
    found = re.search(r"\[.*\]", raw or "", re.S)
    try:
        rows = json.loads(found.group(0)) if found else []
    except ValueError:
        return []
    kept: list[str] = []
    for row in rows:
        question = tidy(row) if isinstance(row, str) else ""
        if fits(question, said) and question.lower() not in {k.lower() for k in kept}:
            kept.append(question)
    return kept[:3]


def source(episode: dict) -> str:
    """What a page says, as the text its questions are written from."""
    lines = [f"Title: {episode['title']}", f"Show: {episode['show']}", "",
             episode["tldr"].replace("**", "")]
    lines += [f"- {b['text'].replace('**', '')}" for b in episode["blocks"] if b["kind"] != "h"]
    return "\n".join(lines)


async def write(client, model: str, episode: dict) -> list[str]:
    said = source(episode)
    best: list[str] = []
    for _ in range(2):
        message = await client.messages.create(
            model=model, max_tokens=300, system=SYSTEM,
            messages=[{"role": "user", "content": said[:12_000]}])
        text = "".join(b.text for b in message.content if b.type == "text")
        kept = read(text, said.lower())
        if len(kept) > len(best):
            best = kept
        if len(best) == 3:
            break
    return best


def load() -> dict[str, list[str]]:
    try:
        return json.loads(OUT.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save(store: dict[str, list[str]]) -> None:
    fresh = OUT.with_suffix(".new")
    fresh.write_text(json.dumps(dict(sorted(store.items())), ensure_ascii=False, indent=0) + "\n",
                     encoding="utf-8")
    fresh.replace(OUT)


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--limit", type=int, default=0, help="at most this many pages, newest first")
    ap.add_argument("--only", help="one episode id")
    ap.add_argument("--force", action="store_true", help="write again what is on file")
    ap.add_argument("--dry-run", action="store_true", help="print, save nothing")
    args = ap.parse_args()

    logging.disable(logging.INFO)
    from app.main import _episode_catalog
    store = load()
    todo = [e for e in _episode_catalog()
            if (not args.only or e["id"] == args.only)
            and (args.force or args.only or e["id"] not in store)]
    if args.limit:
        todo = todo[:args.limit]
    print(f"  {len(todo)} pages to write questions for, {len(store)} on file")

    model = get_settings().search_model
    client = AsyncAnthropic(**anthropic_client_kwargs(get_settings()))
    gate = asyncio.Semaphore(AT_ONCE)
    short = failed = 0

    async def one(episode: dict) -> None:
        nonlocal short, failed
        async with gate:
            try:
                kept = await write(client, model, episode)
            except Exception as exc:                            # noqa: BLE001
                failed += 1             # the type only: the message can carry the proxy's address
                print(f"  {episode['id']}: {type(exc).__name__}")
                return
        short += len(kept) < 3
        if args.dry_run:
            print(f"  {episode['id']}  {episode['title'][:60]}")
            for question in kept:
                print(f"      {question}")
            return
        store[episode["id"]] = kept
        save(store)

    await asyncio.gather(*(one(e) for e in todo))
    print(f"  done: {len(todo) - failed} written, {short} with fewer than three, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
