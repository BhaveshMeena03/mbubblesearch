"""Write a streamer's transcript lines for the exact scan on their page.

    .venv/bin/python scripts/build_streamer_lines.py zach

Reads the timed lines the ingest kept on this Mac (app/local_cache.py) for
every stream on the streamer's shelf and writes data/<name>_lines.json.gz:
{stream id: [[second, line], ...]}. Nothing is read from the index. A
stream on the shelf with no lines kept here is named and left out, and the
run fails, because a list that says "every line" must not be missing one.

Run it after scripts/ingest_mcg.py --archive <name> adds streams. See
app/said.py for what reads the file.
"""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import local_cache, said  # noqa: E402
from scripts import ingest_mcg  # noqa: E402


def build(who: str) -> tuple[dict[str, list], list[str]]:
    shelf = json.loads(ingest_mcg.ARCHIVES[who]["shelf"].read_text())
    out, missing = {}, []
    for row in shelf:
        lines = local_cache.load_lines(who, row["id"])
        if not lines:
            missing.append(row["id"])
            continue
        out[row["id"]] = [[int(line["t"]), line["text"].strip()]
                          for line in lines if line.get("text", "").strip()]
    return out, missing


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ingest_mcg.ARCHIVES:
        print(__doc__)
        return 2
    who = sys.argv[1]
    out, missing = build(who)
    path = said.path_for(who)
    # mtime=0 so the same lines write the same bytes and a rebuild with
    # nothing new is not a change to commit.
    with open(path, "wb") as fh:
        with gzip.GzipFile(fileobj=fh, mode="wb", mtime=0) as gz:
            gz.write(json.dumps(out, separators=(",", ":"),
                                ensure_ascii=False).encode())
    total = sum(len(rows) for rows in out.values())
    print(f"{path.relative_to(ROOT)}: {len(out)} streams, {total:,} lines, "
          f"{path.stat().st_size / 1024:.0f} KB")
    if missing:
        print(f"no lines kept for: {', '.join(missing)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
