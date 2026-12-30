"""Index Ansem's own posts, in a namespace of their own.

What he said on a show and what he wrote are different claims, and the
arguments happen in the second one. "Ansem is starting to see it" answered
with "in May btw" is a question about his timeline, and the archive could
not touch it.

The namespace is separate. @mbubbleSearch's whole standing is that it
answers from the broadcast; a reply about the show sourced from a tweet
would end that as surely as one sourced from a Tesla interview would. The
posts have a page of their own (app/posts.py, /posts), and since 30
December 2026 the bot answers from them too, only when it is asked what he
posted. The front door still does not read them.

Each vector carries the day as a number, so "this week" can be a filter,
and whether the post is his own, a reply or a quote, because the other
half of a reply is not stored and the model has to be told. It also
writes data/posts_index.json: how many posts, first day, last day. That
file ships, and is how the page says what it covers. So does
data/terms_ansem_posts.json.gz, which lists by number the posts that name a
coin, a company or a rare word (app/post_words.py): a search by meaning
cannot say which post came first.

That list is also the record of what is loaded, so a run embeds only the
posts that are not in it yet. --all does every post again, which is what a
change to how a post is written out (a new ticker in CASHTAGS) needs.

Reads only from disk -- fetch_ansem_posts.py already paid for the posts,
and nothing here touches the X API.

    python scripts/index_ansem_posts.py --dry-run
    python scripts/index_ansem_posts.py
    python scripts/index_ansem_posts.py --all
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import re
import sys
from pathlib import Path

import voyageai
from pinecone import Pinecone

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import post_words  # noqa: E402
from app import posts as posts_page  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.embeddings import embed_texts  # noqa: E402
from app.terms import read  # noqa: E402
from scripts.build_term_index import STOP  # noqa: E402

POSTS = ROOT / "data" / "ansem_posts.json"
SUBJECTS = ROOT / "data" / "first_subjects.json"
NAMESPACE = posts_page.NAMESPACE
UPSERT_BATCH = 100

# A post shorter than this is "gm", "yes", a bare handle, an emoji. It
# embeds to noise and can only dilute a search.
MIN_CHARS = 25


def worth_indexing(post: dict) -> bool:
    text = (post.get("text") or "").strip()
    if len(text) < MIN_CHARS:
        return False
    # A reply that is only handles and a link says nothing on its own.
    without = " ".join(w for w in text.split()
                       if not w.startswith("@") and not w.startswith("http"))
    return len(without.strip()) >= MIN_CHARS


def names_a_subject(post: dict, names: list[re.Pattern]) -> bool:
    """A post too short to say much that still names a coin or a company.

    "zcash season" is twelve characters, and it is from May 2025, four
    months before the next time he wrote the word. Left out, the answer to
    "when did he first tweet about zcash" is wrong.
    """
    text = re.sub(r"https?://\S+|@\w+", " ", posts_page.readable(post.get("text")))
    return any(rx.search(text) for rx in names)


def says_little(post: dict) -> bool:
    """Fewer than four words of his own once the handles, the links and the
    tickers are gone. "good morning bulls $ANSEM" is the nearest post there
    is to a question about $ANSEM and answers nothing about it: ten like it
    were all the model was shown on 30 December 2026."""
    text = re.sub(r"https?://\S+|@\w+|\$\w+", " ", posts_page.readable(post.get("text")))
    return len(re.findall(r"[^\W_][\w'%.+-]*", text)) < 4


def write_words(rows: list[dict], subjects: list[dict]) -> None:
    """The word file, from the posts that are in the index."""
    body = json.dumps(post_words.build(rows, subjects, STOP), separators=(",", ":"))
    # mtime=0 so an unchanged list writes identical bytes.
    posts_page.WORDS.write_bytes(gzip.compress(body.encode(), mtime=0))


def loaded() -> set[str]:
    """The numbers of the posts the last run left in the index."""
    try:
        return {i.removeprefix("ansem-") for i in read(posts_page.WORDS).get("ids") or []}
    except (OSError, EOFError, ValueError):
        return set()


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="count what would be indexed and stop")
    ap.add_argument("--all", action="store_true",
                    help="embed every post again, not only the new ones")
    args = ap.parse_args()

    posts = json.loads(POSTS.read_text())
    subjects = json.loads(SUBJECTS.read_text())
    names = [post_words.in_a_post(s) for s in subjects]
    keep = [p for p in posts if posts_page.day_number(p["created_at"]) is not None
            and (worth_indexing(p) or names_a_subject(p, names))]
    there = set() if args.all else loaded()
    # Settled on what X stores, before the text is made readable below.
    bare = {str(p["id"]) for p in keep if not worth_indexing(p) or says_little(p)}
    new = [p for p in keep if str(p["id"]) not in there]
    dates = sorted(p["created_at"][:10] for p in keep)
    print(f"  {len(posts)} posts on disk, {len(keep)} worth indexing")
    print(f"  span {dates[0]} .. {dates[-1]}")
    chars = sum(len(p["text"]) for p in new)
    print(f"  {len(new)} not loaded yet: {chars:,} characters (~{chars // 4:,} tokens to embed)")
    if args.dry_run:
        print("  dry run — nothing written")
        return 0

    s = get_settings()
    voyage = voyageai.AsyncClient(api_key=s.voyage_api_key)
    index = Pinecone(api_key=s.pinecone_api_key).Index(s.pinecone_index)

    # Embedded as he typed it: "$ANSEM" means something to a search and
    # the forty-four characters X stores in its place do not.
    for p in keep:
        p["text"] = posts_page.readable(p["text"])
    unknown = sorted({t for p in keep for t in posts_page.unknown_tokens(p["text"])})
    if unknown:
        print(f"  {len(unknown)} token address(es) with no ticker on file, left as "
              f"they came. Look each up by address and add it to CASHTAGS in "
              f"app/posts.py: {unknown[:6]}")
    vectors = await embed_texts(
        voyage, [p["text"] for p in new],
        model=s.voyage_model,
        dimension=s.embedding_dimension,
        input_type="document",
    ) if new else []
    print(f"  embedded {len(vectors)} posts")

    rows = [{
        "id": f"ansem-{p['id']}",
        "values": v,
        "metadata": {
            "post_id": p["id"],
            "text": p["text"][:4000],
            "url": p["url"],
            "created_at": p["created_at"],
            "day": posts_page.day_number(p["created_at"]),
            "kind": posts_page.kind_of(p),
            "likes": p.get("likes", 0),
            "is_reply": bool(p.get("is_reply")),
            "author": posts_page.AUTHOR,
            # Kept out of the search by meaning (PostsIndex._retrieve).
            **({"bare": True} if str(p["id"]) in bare else {}),
        },
    } for p, v in zip(new, vectors, strict=True)]

    for i in range(0, len(rows), UPSERT_BATCH):
        batch = rows[i:i + UPSERT_BATCH]
        await asyncio.to_thread(index.upsert, vectors=batch,
                                namespace=NAMESPACE)
        print(f"  upserted {i + len(batch)}/{len(rows)}", flush=True)

    print(f"\n  {len(rows)} added, {len(keep)} posts in namespace {NAMESPACE!r}")
    # Written last, after the index has them: the page reads this to say
    # what it covers and to know which day "the newest post" is.
    write_words(keep, subjects)
    posts_page.COVERAGE.write_text(json.dumps({
        "author": posts_page.AUTHOR, "handle": posts_page.HANDLE,
        "count": len(keep), "first": dates[0], "last": dates[-1],
        "kinds": {k: sum(1 for p in keep if posts_page.kind_of(p) == k)
                  for k in posts_page.KINDS},
    }, indent=1) + "\n")
    print(f"  wrote {posts_page.COVERAGE.name}: {dates[0]} .. {dates[-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
