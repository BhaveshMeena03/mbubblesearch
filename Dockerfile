FROM python:3.12-slim

WORKDIR /srv

# ffmpeg and the DejaVu fonts, for the clip renderer. The slim image has
# neither: without ffmpeg the clip endpoints answer 503, and without a
# TrueType font Pillow silently falls back to a bitmap default and the
# burned-in captions come out looking broken rather than plain.
# --no-install-recommends keeps this to what is actually needed.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
       ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*

# A JavaScript runtime, for YouTube and nothing else.
#
# YouTube answers a download request with a JavaScript challenge, and
# yt-dlp has to execute it to derive the signature on the media URL. With
# no runtime present it cannot, and every attempt fails with "The page
# needs to be reloaded" -- a message that names neither JavaScript nor the
# missing dependency, which is why this took four rounds of chasing
# proxies and player clients to find.
#
# It is also exactly why every client worked on a laptop and none worked
# here: a developer machine has node or deno installed for other reasons,
# and this image had neither. The environments differed in a way nothing
# in the logs pointed at.
#
# Deno rather than node because it is the runtime yt-dlp supports for this,
# it is a single static binary, and it needs no package manager at
# runtime. Pinned, because "latest" makes the image non-reproducible and
# hands a third party the ability to change what ships here.
ENV DENO_VERSION=v2.9.6
RUN curl -fsSL --retry 3 \
      "https://github.com/denoland/deno/releases/download/${DENO_VERSION}/deno-x86_64-unknown-linux-gnu.zip" \
      -o /tmp/deno.zip \
    && unzip -q /tmp/deno.zip -d /usr/local/bin \
    && rm /tmp/deno.zip \
    && chmod +x /usr/local/bin/deno \
    && deno --version

# Install dependencies first so this layer caches across code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# The highlight pool the bot offers when someone says something nice
# rather than asking a question. Without it that path silently does
# nothing — which is exactly what happened: compliments got silence in
# production while working locally, because data/ was never copied.
COPY data/highlights.json ./data/highlights.json
# episodes.json IS read at runtime now, by the clipper: it is the only
# place the source URL and the per-second segments live, and captions are
# built from those rather than from a fresh transcription. 7MB, parsed
# lazily on the first clip anyone asks for. Retrieval still goes to
# Pinecone and does not touch this.
# Gzipped: the raw file is 7.3MB and every ingest rewrites it, so it stays
# out of git and this 2.3MB copy ships instead. Regenerate it after an
# ingest with scripts/pack_episodes.py, or newly added episodes cannot be
# clipped (they 404 — nothing else is affected).
COPY data/episodes.json.gz ./data/episodes.json.gz
# The Musk archive, same treatment. Without this line the /v1/elon
# routes deploy complete and answer from nothing.
COPY data/elon_episodes.json.gz ./data/elon_episodes.json.gz
# The finance archive. Without this the tradfi namespace is wired,
# the routing points at it, and _tradfi_episodes() returns [] — so
# the index is never built and every finance question quietly falls
# back to the broadcast. Third time this line has been the bug.
COPY data/tradfi_episodes.json.gz ./data/tradfi_episodes.json.gz
# The MCG listing. 97KB, not the 31MB of transcripts: the passages
# come back from Pinecone with their text, and only the shelf is
# served from disk. Forgetting this line is what made /v1/mcg/archive
# deploy complete and answer "unavailable" -- twice now, once per
# archive, because .dockerignore excludes data/ and lets a named few
# back in.
COPY data/mcg_index.json ./data/mcg_index.json
COPY data/threadguy_index.json ./data/threadguy_index.json
# Market Bubble's summaries. The site serves this and asks Pinecone only which
# episodes have one, instead of reading every summary back at 0.6 MB a time.
COPY data/summaries.json.gz ./data/summaries.json.gz
# 404 episode summaries, gzipped: 873KB of JSON down to a fifth.
COPY data/mcg_summaries.json.gz ./data/mcg_summaries.json.gz
# ThreadGuy's, for the newest episodes; the page draws them as notes.
COPY data/threadguy_summaries.json.gz ./data/threadguy_summaries.json.gz
COPY data/episode_questions.json ./data/episode_questions.json
# The exact-token index. Without it every lookup returns nothing and
# search silently loses the names and numbers it was built for.
COPY data/term_index.json ./data/term_index.json
# The same for every other archive, read off Pinecone and gzipped.
COPY data/terms_threadguy.json.gz ./data/terms_threadguy.json.gz
COPY data/terms_mcg.json.gz ./data/terms_mcg.json.gz
COPY data/terms_elon.json.gz ./data/terms_elon.json.gz
COPY data/terms_tradfi.json.gz ./data/terms_tradfi.json.gz
# Which broadcast player each X citation points at. Without it every
# broadcast falls back to its status url, which X renders as a card that
# cannot seek — the deploy succeeds and the timestamps quietly stop working.
COPY data/broadcast_links.json ./data/broadcast_links.json
COPY data/youtube_map.json ./data/youtube_map.json
# The video file behind each video Ansem posted on X. Without it the
# page has nothing to play, and every time in those summaries is text.
COPY data/x_videos.json ./data/x_videos.json
COPY data/mcg_broadcast_links.json ./data/mcg_broadcast_links.json
COPY data/guest_windows.json ./data/guest_windows.json
# The three token dashboards, as the morning job aggregated and committed
# them. The site serves these and asks the asset store only which episodes
# it holds; rebuilding them from the store was 32 MB of Pinecone reads at
# every boot and every half hour, most of a month's cap in nineteen days.
COPY data/assets.json ./data/assets.json
COPY data/mcg_assets.json ./data/mcg_assets.json
COPY data/threadguy_assets.json ./data/threadguy_assets.json
COPY data/speaker_map.json ./data/speaker_map.json
COPY data/elon_speaker_map.json ./data/elon_speaker_map.json
# The calls board: what the hosts called on air, read row by row by a
# person, with the prices it was built with. Without it /v1/calls
# answers 503 and the page at /calls says it could not load.
COPY data/calls.json ./data/calls.json
# ThreadGuy calls board (/v1/threadguy/calls returns 503 without it)
COPY data/threadguy_calls.json ./data/threadguy_calls.json
# The who-was-early board and its charts (scripts/build_longtail.py).
COPY data/early.json ./data/early.json
COPY data/early_charts.json ./data/early_charts.json
# How many of Ansem's posts are searchable and between which days. The
# posts themselves are in the index; without this file the posts page
# is not started at all and /v1/posts/search answers 503.
COPY data/posts_index.json ./data/posts_index.json
# Which of them name a coin or a rare word, by number. Without it "first",
# "latest" and "how many" are answered from the ten best matches.
COPY data/terms_ansem_posts.json.gz ./data/terms_ansem_posts.json.gz
# The same two for Elon Musk's posts, behind /elon/posts.
COPY data/elon_posts_index.json ./data/elon_posts_index.json
COPY data/terms_elon_posts.json.gz ./data/terms_elon_posts.json.gz
# Who said it first: each show's earliest recording that names a subject.
# Without it /first answers 503 and the front door asks one archive.
COPY data/first_said.json ./data/first_said.json
# The guest pages: who came on and what they said, each quote read by a
# person. Without it /guests and every /guests/<name> answer 503.
COPY data/guests.json ./data/guests.json
# The Polymarket board: what the show's ticker put on screen, matched on a
# GitHub runner, and the verdicts that keep its rows, each read by a
# person. Without them /v1/polymarket answers 503 and /polymarket says the
# board is not published.
COPY data/polymarket_board.json ./data/polymarket_board.json
COPY data/polymarket_verdicts.json ./data/polymarket_verdicts.json
# rasmr's shelf and which of his streams are also on X. Without these
# /rasmr has nothing to show, /v1/archives cannot total the front door,
# and the bot links his paired streams on YouTube instead of on X.
COPY data/rasmr_index.json ./data/rasmr_index.json
COPY data/rasmr_broadcast_links.json ./data/rasmr_broadcast_links.json
# A streamer's own archive (STREAMERS in app/main.py): the shelf is all it
# needs. Without it the archive is not started and its page says there is
# none here.
COPY data/zach_index.json ./data/zach_index.json
# Its exact-word index. "48k" is one token in a three-minute passage, and
# without this the passage that says it is not found by asking for it.
COPY data/terms_zach.json.gz ./data/terms_zach.json.gz
# And its lines, each with its second, for the list under the answer
# (app/said.py). Without them the page shows the answer alone.
COPY data/zach_lines.json.gz ./data/zach_lines.json.gz
# Which of its streams also went out on X, and the offset. Clips are cut
# from the X replay (YouTube refuses the server), and the page links X at
# the second. Without it there is no clip button.
COPY data/zach_broadcast_links.json ./data/zach_broadcast_links.json
# Who was on each MCG episode. Read at runtime by /v1/mcg/episodes, so it
# has to be in the image or every episode deploys with an empty guest list
# and nothing anywhere says why.
COPY data/mcg_guests.json ./data/mcg_guests.json
COPY data/mcg_interview_clock.json ./data/mcg_interview_clock.json
# The clips the browser extension knows, placed by scripts/place_x_clips.py.
# Without it every clip on X has no button, and nothing says why.
COPY data/x_clips.json ./data/x_clips.json
# Our posts that link a show's broadcast at a second.
COPY data/x_links.json ./data/x_links.json
# Ansem's own broadcast of each Market Bubble episode, and its clock.
COPY data/x_copies.json ./data/x_copies.json
# Which of ThreadGuy's X broadcasts is which show, and its clock.
COPY data/threadguy_broadcast_links.json ./data/threadguy_broadcast_links.json
COPY widget ./widget
COPY demo ./demo

# Non-root runtime user.
RUN useradd --create-home appuser
USER appuser

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/healthz')"

# Shell form so $PORT (set by Render/Heroku-style hosts) is honored.
CMD uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
