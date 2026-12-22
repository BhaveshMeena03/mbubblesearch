#!/bin/bash
# Index new MCG Live, ThreadGuy and rasmr episodes every morning, on this Mac.
#
# Install (a LaunchAgent that runs daily at 09:00 local time):
#
#   scripts/daily_channels_check.sh --install
#
# Remove:
#
#   scripts/daily_channels_check.sh --uninstall
#
# Run it by hand any time:
#
#   scripts/daily_channels_check.sh --run
#
# Just the X steps (new recordings and clips on X, our link posts), which
# a second agent runs at 23:00 so a video posted in the day gets the
# extension's button that night instead of the next morning:
#
#   scripts/daily_channels_check.sh --run-x
#
# Why here and not on GitHub. The sync workflow can list a channel from a
# runner but YouTube refuses the download from a datacentre IP, so for MCG
# it has only ever been able to say "there are new episodes" in a warning
# nobody acted on. This laptop can fetch them. Market Bubble has its own
# Friday watcher (daily_broadcast_check.sh); this is the others.
#
# 09:00 IST, from the shows: ThreadGuy's market open runs about 19:00 to
# 22:00 IST and its upload follows, and MCG's uploads land in the US day.
# rasmr streams in the US afternoon and evening, so his are up by then too.
# A morning run picks up everything from the day before. launchd runs a
# missed job when the Mac next wakes, so a closed lid delays it, it does
# not skip it.
#
# What it does: transcribes on this Mac, embeds, adds each finished episode
# to its shelf (written only after the vectors are in, see ingest_mcg.py),
# writes notes for ThreadGuy's newest, then commits and pushes the shelf
# files and the notes and nothing else, so the site lists what can be
# searched. rasmr gets his shelf and nothing more: no notes or tokens yet,
# and his X-only broadcasts are read off X by hand, because that costs the
# bot's X credit (scripts/index_rasmr_x_broadcasts.py). It never posts anywhere. The headline
# totals on the front door and the link cards are not touched; those are
# redrawn by hand.

set -uo pipefail
# launchd starts this with a bare PATH (/usr/bin:/bin:/usr/sbin:/sbin), so
# Homebrew's ffmpeg and ffprobe were invisible to yt-dlp. On 2026-10-02 the
# morning run found 3 ThreadGuy and 6 MCG episodes and downloaded none of
# them: "ffprobe and ffmpeg not found". It had never worked from launchd.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.mbubblesearch.channelsync"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
X_LABEL="com.mbubblesearch.xcheck"
X_PLIST="$HOME/Library/LaunchAgents/$X_LABEL.plist"
LOG="$ROOT/.channels-check.log"
LOCK="$ROOT/.channels-check.lock"

# write_plist PATH LABEL FLAG HOUR
write_plist() {
  cat > "$1" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$2</string>
  <key>ProgramArguments</key>
  <array>
    <string>$ROOT/scripts/daily_channels_check.sh</string>
    <string>$3</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key><integer>$4</integer>
    <key>Minute</key><integer>0</integer>
  </dict>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLISTEOF
  launchctl unload "$1" 2>/dev/null || true
  launchctl load "$1"
}

case "${1:-}" in
  --install)
    mkdir -p "$HOME/Library/LaunchAgents"
    write_plist "$PLIST" "$LABEL" --run 9
    write_plist "$X_PLIST" "$X_LABEL" --run-x 23
    echo "  installed: everything daily at 09:00, the X steps again at 23:00"
    echo "  log: $LOG"
    exit 0
    ;;
  --uninstall)
    for plist in "$PLIST" "$X_PLIST"; do
      launchctl unload "$plist" 2>/dev/null || true
      rm -f "$plist"
    done
    echo "  removed"
    exit 0
    ;;
  --run)
    mode=all
    ;;
  --run-x)
    mode=x
    ;;
  *)
    echo "usage: $0 --install | --uninstall | --run | --run-x" >&2
    exit 2
    ;;
esac

# One run at a time: after a closed lid launchd starts both agents at
# wake. The X run skips (the full run does the X steps too), the full run
# waits up to three hours. lockf drops the lock when the run ends.
if [[ -z ${CHANNELS_LOCKED:-} ]]; then
  wait=10800
  [[ $mode == x ]] && wait=0
  CHANNELS_LOCKED=1 lockf -k -s -t "$wait" "$LOCK" "$BASH" "$ROOT/scripts/daily_channels_check.sh" "$1"
  code=$?
  [[ $code -ne 75 ]] && exit $code
  echo "== $(date "+%Y-%m-%d %H:%M %Z") ($mode) =="
  echo "  another run held the lock; nothing done"
  [[ $mode == x ]] && exit 0
  exit 1
fi

cd "$ROOT"
echo "== $(date "+%Y-%m-%d %H:%M %Z") ($mode) =="

# Wait for the network. launchd starts this the moment the Mac wakes for
# 09:00, and Wi-Fi is not back yet: on 7 and 8 October every step failed
# with "nodename nor servname provided", nothing was indexed, and the
# archive sat two days behind with nobody told. Up to ten minutes, then
# give up loudly rather than run a whole morning against no network.
online=0
for _ in $(seq 1 30); do
  if curl -s -m 8 -o /dev/null https://www.youtube.com; then online=1; break; fi
  sleep 20
done
if [[ $online -eq 0 ]]; then
  echo "  no network after ten minutes; nothing indexed today"
  exit 1
fi

# One writer per shelf. A long backfill started by hand and this job would
# both append to the same file and both transcribe the same episode.
if pgrep -f "scripts/ingest_mcg.py" >/dev/null; then
  echo "  an ingest is already running; skipping today"
  exit 0
fi

# The shell this runs from exports ANTHROPIC_BASE_URL straight at
# Anthropic, which would override .env and bill it directly. Every model
# call in this project goes through the proxy configured in .env.
unset ANTHROPIC_BASE_URL

# limit MINUTES COMMAND...
#
# Every step has a ceiling, and together they come to less than a day, so
# one bad step costs its own work and never the next morning's run. On 16
# Dec 2026 Groq cut its free tier to 100 requests a day; the ingest and the
# clips waited for it, a run took over forty hours, and the lock kept the
# next one out. Every step here can be stopped at any point: a shelf row is
# written only once its passages are in, and the clips are kept one by one.
limit() {
  local minutes=$1
  shift
  timeout -k 60 "$((minutes * 60))" "$@"
  local code=$?
  [[ $code -eq 124 || $code -eq 137 ]] && echo "  STOPPED after $minutes minutes: $*"
  return $code
}

status=0
if [[ $mode == all ]]; then
  for archive in threadguy mcg rasmr; do
    echo "-- $archive"
    # --max-new bounds a morning after a week away: newest first, the rest
    # tomorrow. caffeinate keeps the Mac awake through the transcription,
    # which is about two minutes for each hour of a show.
    limit 150 caffeinate -i .venv/bin/python -u scripts/ingest_mcg.py \
      --archive "$archive" --transcriber local --workers 2 \
      --limit 20 --max-new 8 || status=1
  done

  # The X broadcast of each MCG Live show, so a citation can open on X at
  # the same second. MCG streams to both at once; this finds which broadcast
  # is which show and measures how far apart the two clocks are. One search
  # on X, about half a cent a morning, and three minutes of audio per show.
  echo "-- mcg on x"
  limit 40 .venv/bin/python -u scripts/pair_mcg_broadcasts.py || status=1

  # Where each new MCG interview sits in the show's video, for the private
  # page over their transcripts. One request to MCG's API for each interview
  # not yet on file, and that show's captions from YouTube.
  echo "-- mcg interviews' clock"
  limit 5 .venv/bin/python -u scripts/pair_mcg_interviews.py || status=1

  # Notes for ThreadGuy's newest uploads. Already-written ones are skipped,
  # so a morning pays for what arrived overnight and nothing else: one model
  # call per episode, through the proxy in .env.
  echo "-- threadguy notes"
  limit 45 .venv/bin/python -u scripts/summarize_threadguy.py --latest 10 || status=1

  # ThreadGuy's X broadcasts, for the browser extension's button on his
  # posts: one search on X for broadcast posts from @notthreadguy since the
  # newest one on file (about one a day, half a cent), then each new one is
  # heard against the show indexed above. After the notes, so a show paired
  # this morning already has its summary.
  echo "-- threadguy on x"
  limit 45 .venv/bin/python -u scripts/pair_threadguy_broadcasts.py --search || status=1

  # rasmr's broadcasts on X, the same way: his new broadcast posts (one a
  # stream), then the last week's unpaired ones heard against his indexed
  # streams, so a stream whose YouTube copy came late is paired tomorrow.
  echo "-- rasmr on x"
  limit 45 .venv/bin/python -u scripts/pair_rasmr_broadcasts.py --search || status=1
fi

# From here down to the summaries, both runs.

# What Market Bubble and Ansem post on X that the archive doesn't hold:
# his own videos, and the broadcasts and uploads that aren't the Thursday
# show the Friday watcher indexes. One X search (half a cent a post, a few a
# day); a cut of a show already held is left to the clips below, and each
# new recording goes through add_broadcast.py on Groq, minutes apiece.
# Before the clips, so a clip of one indexed now finds it this morning.
echo "-- recordings on x"
limit 120 caffeinate -i .venv/bin/python -u scripts/add_x_recordings.py --search || status=1

# Clips of the shows posted on X by Ansem, Market Bubble, MCG Live,
# ThreadGuy, us and the clippers in x_posts.CLIP_ACCOUNTS,
# placed in the archive so the extension can say where each is from and
# what was said after it. One X search for their new video posts (about
# half a cent each, around 35 a day), then X's own captions, or the clip
# heard on this Mac, both free. After the MCG and ThreadGuy ingests above, so a clip of this
# morning's show finds it; each new show's lines are read back from
# Pinecone once, about half a megabyte.
echo "-- clips on x"
limit 100 caffeinate -i .venv/bin/python -u scripts/place_x_clips.py --search --minutes 90 || status=1

# Our own posts that link a show at a second, on X or YouTube, so the
# extension can name the moment on them. Our timeline since yesterday's
# newest post, replies included (about twenty a day, a tenth of a cent
# each); the second is read off each link.
echo "-- our link posts"
limit 20 .venv/bin/python -u scripts/place_x_links.py --search || status=1

# Market Bubble's summaries, which the site serves from this file rather
# than reading them back from Pinecone. A show added since yesterday has its
# summary in the index first; this fetches just that one.
echo "-- market bubble summaries"
limit 20 .venv/bin/python -u scripts/pack_summaries.py || status=1

# The video file behind each video Ansem posted, so the page can play one
# from a second: X has no link that does. After the summaries, which say
# which rows are his. One free lookup for each video not yet on file.
echo "-- his videos' files"
limit 20 .venv/bin/python -u scripts/find_x_videos.py || status=1

terms=(data/terms_threadguy.json.gz data/terms_mcg.json.gz)
if [[ $mode == all ]]; then
  # Notes for MCG's newest, the daily live show included: the extension
  # shows them on MCG Live's posts on X. Already-written ones are skipped.
  echo "-- mcg notes"
  limit 45 .venv/bin/python -u scripts/summarize_mcg.py --latest 5 || status=1

  # The three questions under the search box on each new episode's page,
  # written from the note above: one short call a page, through the proxy.
  echo "-- episode questions"
  limit 20 .venv/bin/python -u scripts/episode_questions.py --limit 40 || status=1

  # Tokens from the newest uploads of both channels, into each dashboard's
  # store. Episodes already extracted are cached and skipped; two at a time,
  # because the proxy is shared with the live site and the bot, and a run
  # that floods it gets rate limited and slows them down.
  for archive in threadguy mcg; do
    echo "-- $archive tokens"
    EXTRACT_CONCURRENCY=4 limit 45 .venv/bin/python -u scripts/extract_mcg_assets.py \
      --archive "$archive" --episodes 10 --store --workers 2 || status=1
  done

  # The who-was-early board: today's prices, liquidity and holders for the
  # rows already on it, and any line a person has read since. --hold writes
  # nothing if an unread line would come or a row would go; a token or two
  # Coingecko has no answer for stays up with no price. Only with a Coingecko key in .env (the hackathon one ends 31 Dec
  # 2026). A morning it fails is said in the log and fails nothing else.
  if grep -q '^COINGECKO_API_KEY=.' .env 2>/dev/null; then
    echo "-- who was early"
    if limit 45 .venv/bin/python -u scripts/build_longtail.py --price --hold --crosscheck | tail -6; then
      if ! git diff --quiet -- data/early.json data/early_charts.json; then
        git commit -q -m "Update the who was early prices" \
          -- data/early.json data/early_charts.json || status=1
      fi
    else
      echo "  not refreshed this morning, the board on file stays"
    fi
  fi

  # Who said it first, and the newest mention of each subject: every
  # recording read off this Mac's own copies, after the token reports
  # above. A show that says a name for the first time is held back and
  # named here until a person has read the line. A morning it fails, the
  # pages on file stay as they are.
  echo "-- who said it first"
  if limit 12 .venv/bin/python -u scripts/build_first.py --find; then
    limit 6 .venv/bin/python -u scripts/build_first.py || status=1
  else
    status=1
  fi

  # Sundays: the exact-word indexes, read back off Pinecone. Weekly, not
  # daily, because each rebuild commits a few megabytes and a daily one would
  # add a gigabyte a year to the repo. Until then a new episode is still
  # found by meaning, just not yet by an exact rare word.
  if [ "$(date +%u)" = "7" ]; then
    for archive in threadguy mcg; do
      echo "-- exact-word index: $archive"
      limit 30 .venv/bin/python -u scripts/build_term_index.py --archive "$archive" || status=1
    done
  fi
fi

# Only the shelves, the indexes and the two token reports, whatever else is
# uncommitted here. The reports are what the dashboards serve: the site
# used to rebuild them from Pinecone at every boot and every half hour,
# which is most of how a month's read cap went in nineteen days.
shelves=(data/threadguy_index.json data/mcg_index.json data/rasmr_index.json
         data/threadguy_summaries.json.gz "${terms[@]}"
         data/mcg_assets.json data/threadguy_assets.json)
# Only once it is in the repo: git will not commit a path it has never
# seen, and the refusal would take the shelves down with it.
# Market Bubble's own files, for what add_x_recordings.py indexed. Not
# data/speaker_map.json: rebuilding it moves other episodes' labels, and
# a person merges the new entry by hand.
for kept in data/mcg_broadcast_links.json data/mcg_interview_clock.json \
            data/threadguy_broadcast_links.json \
            data/threadguy_x_broadcasts.json data/mcg_summaries.json.gz \
            data/episode_questions.json \
            data/first_said.json data/first_mentions.json \
            data/x_clips.json data/x_clips_search.json \
            data/x_links.json data/x_links_search.json \
            data/x_recordings.json data/x_copies.json data/x_videos.json \
            data/episodes.json.gz data/broadcast_links.json \
            data/rasmr_broadcast_links.json data/rasmr_x_broadcasts.json \
            data/term_index.json data/highlights.json; do
  if git ls-files --error-unmatch "$kept" >/dev/null 2>&1; then
    shelves+=("$kept")
  fi
done
if git ls-files --error-unmatch data/summaries.json.gz >/dev/null 2>&1; then
  shelves+=(data/summaries.json.gz)
fi
if git diff --quiet -- "${shelves[@]}"; then
  echo "  no new episodes"
  # the board's prices are committed on their own and still have to go up
  if [ -n "$(git log origin/main..HEAD --oneline 2>/dev/null)" ]; then
    git push -q origin main && echo "  pushed: $(git log --oneline -1)" || status=1
  fi
  exit $status
fi
message="Add the episodes indexed this morning"
[[ $mode == x ]] && message="Add the X posts placed tonight"
git commit -q -m "$message" \
  -- "${shelves[@]}" && git push -q origin main \
  && echo "  pushed: $(git log --oneline -1)" \
  || { echo "  could not commit or push the shelves; they are indexed and will go up with the next push"; status=1; }
exit $status
