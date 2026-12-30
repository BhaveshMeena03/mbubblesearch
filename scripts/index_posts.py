"""Index what somebody wrote on X, in a namespace of its own.

What he said on a show and what he wrote are different claims, and the
arguments happen in the second one. "Ansem is starting to see it" answered
with "in May btw" is a question about his timeline, and the archive could
not touch it.

The namespaces are separate. @mbubbleSearch's whole standing is that it
answers from the broadcast; a reply about the show sourced from a tweet
would end that as surely as one sourced from a Tesla interview would. The
posts have pages of their own (app/posts.py: /posts for Ansem's,
/elon/posts for Elon Musk's), and the bot answers from them only when it is
asked what he posted. The front door does not read them.

Each vector carries the day as a number, so "this week" can be a filter,
and whether the post is his own, a reply or a quote, because the other
half of a reply is not stored and the model has to be told. It also
writes how many posts there are and between which days
(data/posts_index.json, data/elon_posts_index.json). That file ships, and
is how the page says what it covers. So does the list, by number, of the
posts that name a coin, a company or a rare word (app/post_words.py): a
search by meaning cannot say which post came first.

That list is also the record of what is loaded, so a run embeds only the
posts that are not in it yet. --all does every post again, which is what a
change to how a post is written out (a new ticker in CASHTAGS) needs.
--words writes the two files again and embeds nothing.

Reads only from disk: data/ansem_posts.json and data/elon_posts.json, which
are never committed. Nothing here touches the X API.

    python scripts/index_posts.py --dry-run
    python scripts/index_posts.py
    python scripts/index_posts.py --who elon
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

# The coins and companies the shows talk about for Ansem. Elon Musk has a
# list of his own: rockets, cars, and the two things he calls doge.
SUBJECTS = {"ansem": ROOT / "data" / "first_subjects.json",
            "elon": ROOT / "data" / "elon_subjects.json"}
UPSERT_BATCH = 100

# A post shorter than this is "gm", "yes", a bare handle, an emoji. It
# embeds to noise and can only dilute a search.
MIN_CHARS = 25


def his_words(post: dict) -> str:
    """The post less anybody else's pasted into it."""
    return posts_page.his_part(posts_page.readable(post.get("text")))


def worth_indexing(post: dict) -> bool:
    text = posts_page.his_part(post.get("text") or "").strip()
    if len(text) < MIN_CHARS:
        return False
    # A reply that is only handles and a link says nothing on its own.
    without = " ".join(w for w in text.split()
                       if not w.startswith("@") and not w.startswith("http"))
    return len(without.strip()) >= MIN_CHARS


def names_a_subject(post: dict, names: list) -> bool:
    """A post too short to say much that still names a coin or a company.

    "zcash season" is twelve characters, and it is from May 2025, four
    months before the next time he wrote the word. Left out, the answer to
    "when did he first tweet about zcash" is wrong.
    """
    text = re.sub(r"https?://\S+|@\w+", " ", his_words(post))
    day = post_words.day_of(post["id"])
    return any(named(text, day) for named in names)


def words_in(post: dict) -> int:
    """Words of his own, once the handles, links and tickers are gone."""
    text = re.sub(r"https?://\S+|@\w+|\$\w+", " ", his_words(post))
    return len(re.findall(r"[^\W_][\w'’%.+-]*", text))


# Ansem's shortest posts are "gm" and "lfg". Elon Musk's are "the bird is
# freed" and "Pronouns suck", and a search of his posts without them would
# be missing the ones everybody remembers.
SHORT_ONES_COUNT = {"elon"}


def short_and_whole(post: dict) -> bool:
    """A short post that still says something: four words, or two when it
    stands on its own and answers nobody."""
    alone = not (post.get("is_reply") or post.get("is_quote"))
    return words_in(post) >= (2 if alone else 4)


def not_for_meaning(post: dict) -> bool:
    """Kept to be found by a word in it or by its day, and left out of the
    search by meaning. "That is exactly his goal", an answer to somebody
    not shown, is close to every question and an answer to none."""
    if says_little(post):
        return True
    return not worth_indexing(post) and bool(post.get("is_reply") or post.get("is_quote"))


def says_little(post: dict) -> bool:
    """Fewer than four words of his own once the handles, the links and the
    tickers are gone. "good morning bulls $ANSEM" is the nearest post there
    is to a question about $ANSEM and answers nothing about it: ten like it
    were all the model was shown on 30 December 2026."""
    return words_in(post) < 4


def write_files(who: posts_page.Account, rows: list[dict], subjects: list[dict]) -> None:
    """The word file and the coverage, from the posts that are in the index."""
    # Less the handles in front of a reply when who it went to is on file.
    said = [{"id": p["id"], "text": posts_page._ADDRESSED.sub("", his_words(p))
             if p.get("to") else his_words(p)} for p in rows]
    body = json.dumps(post_words.build(said, subjects, STOP, slug=who.slug), separators=(",", ":"))
    # mtime=0 so an unchanged list writes identical bytes.
    who.words.write_bytes(gzip.compress(body.encode(), mtime=0))
    dates = sorted(p["created_at"][:10] for p in rows)
    who.covers.write_text(json.dumps({
        "author": who.name, "handle": who.handle,
        "count": len(rows), "first": dates[0], "last": dates[-1],
        "kinds": {k: sum(1 for p in rows if posts_page.kind_of(p) == k)
                  for k in posts_page.KINDS},
    }, indent=1) + "\n")
    print(f"  wrote {who.words.name} and {who.covers.name}: {dates[0]} .. {dates[-1]}")


def loaded(who: posts_page.Account) -> set[str]:
    """The numbers of the posts the last run left in the index."""
    try:
        return {i.removeprefix(f"{who.slug}-") for i in read(who.words).get("ids") or []}
    except (OSError, EOFError, ValueError):
        return set()


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--who", choices=sorted(posts_page.ACCOUNTS), default="ansem")
    ap.add_argument("--dry-run", action="store_true",
                    help="count what would be indexed and stop")
    ap.add_argument("--all", action="store_true",
                    help="embed every post again, not only the new ones")
    ap.add_argument("--words", action="store_true",
                    help="write the word and coverage files again, embed nothing")
    args = ap.parse_args()

    who = posts_page.ACCOUNTS[args.who]
    posts = json.loads((ROOT / "data" / f"{who.slug}_posts.json").read_text())
    subjects = json.loads(SUBJECTS[who.slug].read_text())
    names = [post_words.naming(s) for s in subjects]
    keep = [p for p in posts if posts_page.day_number(p["created_at"]) is not None
            and (worth_indexing(p) or names_a_subject(p, names)
                 or (who.slug in SHORT_ONES_COUNT and short_and_whole(p)))]
    there = set() if args.all else loaded(who)
    # Settled on what X stores, before the text is made readable below.
    bare = {str(p["id"]) for p in keep if (
        not_for_meaning(p) if who.slug in SHORT_ONES_COUNT
        else not worth_indexing(p) or says_little(p))}
    new = [p for p in keep if str(p["id"]) not in there]
    dates = sorted(p["created_at"][:10] for p in keep)
    print(f"  {len(posts)} posts on disk, {len(keep)} worth indexing")
    print(f"  span {dates[0]} .. {dates[-1]}")
    chars = sum(len(p["text"]) for p in new)
    print(f"  {len(new)} not loaded yet: {chars:,} characters (~{chars // 4:,} tokens to embed)")
    if args.dry_run:
        print("  dry run, nothing written")
        return 0

    if args.words and new:
        print("  not all of these are in the index yet: run it without --words")
        return 1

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
    if args.words:
        write_files(who, keep, subjects)
        return 0
    vectors = await embed_texts(
        voyage, [p["text"] for p in new],
        model=s.voyage_model,
        dimension=s.embedding_dimension,
        input_type="document",
    ) if new else []
    print(f"  embedded {len(vectors)} posts")

    rows = [{
        "id": f"{who.slug}-{p['id']}",
        "values": v,
        "metadata": {
            "post_id": p["id"],
            "text": p["text"][:4000],
            "url": posts_page.address(p["id"], who),
            "created_at": p["created_at"],
            "day": posts_page.day_number(p["created_at"]),
            "kind": posts_page.kind_of(p),
            "likes": p.get("likes", 0),
            "is_reply": bool(p.get("is_reply")),
            "author": who.name,
            # Who a reply was to, when that is on file.
            **({"to": p["to"]} if p.get("to") else {}),
            # Kept out of the search by meaning (PostsIndex._retrieve).
            **({"bare": True} if str(p["id"]) in bare else {}),
        },
    } for p, v in zip(new, vectors, strict=True)]

    for i in range(0, len(rows), UPSERT_BATCH):
        batch = rows[i:i + UPSERT_BATCH]
        await asyncio.to_thread(index.upsert, vectors=batch,
                                namespace=who.namespace)
        print(f"  upserted {i + len(batch)}/{len(rows)}", flush=True)

    print(f"\n  {len(rows)} added, {len(keep)} posts in namespace {who.namespace!r}")
    # Written last, after the index has them: the page reads these to say
    # what it covers and to know which day "the newest post" is.
    write_files(who, keep, subjects)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
