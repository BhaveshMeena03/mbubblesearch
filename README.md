# Market Bubble Search

![Market Bubble Search](demo/og-home.png)

Ask crypto shows a question in plain English and land on the exact second
it was said.

**Live: https://search.lexthedev.com/home** · free, no login

Over 2,000 hours across six archives, transcribed and searchable by
meaning:

| Archive | What is in it |
|---|---|
| [Market Bubble](https://search.lexthedev.com/marketbubble) | Every live X broadcast with Ansem and FaZe Banks. About a quarter of each show never reaches the YouTube upload, so for those minutes this is the only searchable copy. |
| [MCG Live](https://search.lexthedev.com/mcg) | Every episode, one project per episode, with the founder on the call. |
| [ThreadGuy](https://search.lexthedev.com/threadguy) | The daily market open streams and the interviews. |
| [rasmr](https://search.lexthedev.com/rasmr) | His daily streams on X and YouTube, and his interviews. Most streams are paired with their X broadcast, so a moment opens on either at the same second. |
| [Elon Musk](https://search.lexthedev.com/elon) | His long-form interviews, 2018 to 2026: Rogan, Lex Fridman, Dwarkesh Patel, All-In, the Economist. |
| [The Record](https://search.lexthedev.com/finance) | Our own collection, not a show: interviews and press conferences from the people who run the money and the people who built crypto, 2014 to 2026. Fink, Dalio, Powell, Warsh, Dimon, Cathie Wood, Schwarzman, Saylor, Raoul Pal, CZ, Jeff Yan, Toly, Vitalik, Zooko, Alon, Brian Armstrong, Erik Voorhees. |

The front door sends one question to all six and the archive that knows
answers, with the sentence and a link that plays the recording at that
second. The archives never mix: a claim about the broadcast can never be
sourced from a Tesla interview.

## Who was early

**Live: https://search.lexthedev.com/early**

Built for the Long Tail hackathon (Coingecko API and Superteam, 1 to 15
December 2026), in the Analytics, Data and Media track.

Every Solana token named on Market Bubble, MCG, ThreadGuy and rasmr: which
show said it first, the price at that moment, and what it did 7 days
later, 30 days later, at its peak and today. Every row is the exact words
said, linked to the second they were said.

![The board](docs/early/board.jpg)

![One token, opened](docs/early/token.jpg)

![Show by show, and how a row gets on the board](docs/early/shows.jpg)

<img src="docs/early/phone.jpg" alt="On a phone" width="320">

### What was built from 1 December

The search engine, the transcripts and the lists of coins mentioned on
MCG, ThreadGuy and Market Bubble existed before. Everything below was
written from 1 December 2026 on, and the commit history shows it.

| File | What it does |
|---|---|
| `app/longtail.py` | Lines up every token across the four shows by who said it first. |
| `app/longtail_identity.py` | Decides which coin a ticker means, and refuses to guess. |
| `app/longtail_onchain.py` | Finds the token on Solana and checks it was trading that day. |
| `app/longtail_prices.py` | Works out when a line was said and the price then and after. |
| `app/coingecko.py` | The Coingecko API client. |
| `scripts/build_longtail.py` | Builds the board from start to finish. |
| `scripts/serve_early.py` | Runs the page on its own, with no API keys. |
| `demo/early.html` | The page. |
| `data/early.json`, `data/early_charts.json` | The board and each token's price history. |
| `data/early_verdicts.json` | Every first mention, kept or thrown out, with the reason. |
| `data/rasmr_assets.json` | The coins named on rasmr's streams, which had never been pulled. |
| `tests/test_longtail.py`, `tests/test_early_page.py` | The tests for all of it. |

Three routes were added to the site: `/v1/early`, `/v1/early/charts` and
`/v1/early/{symbol}/chart`.

### How Coingecko API is used

The Coingecko API is the only source of prices and token data on the
board. Nothing is priced from anywhere else.

| Endpoint | Used for |
|---|---|
| `/coins/list` | Every coin with its ticker and contract addresses, to see which coins share a ticker. |
| `/coins/markets` | The top 1,000 by market cap. A ticker alone only decides it for a big coin. |
| `/coins/{id}` | The chain a coin is native to and its categories, to leave off stablecoins and coins from other chains. |
| `/onchain/search/pools` | Every Solana token using a ticker, copies included. |
| `/onchain/networks/solana/tokens/{address}/pools` | The token's first pool, to check it was trading the day it was named. |
| `/onchain/networks/solana/tokens/{address}/info` | The verified mark, holders, logo and X handle. |
| `/onchain/networks/solana/tokens/{address}/ohlcv/day` | The price that day, 7 and 30 days later, at the peak and now. |
| `/onchain/networks/solana/tokens/{address}/ohlcv/minute` | The price in the minute it was said, for shows that also aired on X. |
| `/onchain/networks/solana/pools/{address}/ohlcv/day` and `/minute` | An older pool's history, when the token's busiest pool is younger than the mention. |
| `/coins/{id}/market_chart/range` | Coingecko's own price for the coin on the day it was named, as a second source. |
| `/simple/price` | Coingecko's own price for every listed coin today, in one call. |

### How Solana is used

Every token on the board is a Solana token, known by its mint address.
The board is built on Solana onchain data: when each token's first pool
was created (a copy minted after the show cannot be the token the host
meant), its DEX pool prices by the day and by the minute, its liquidity
today and its holders. Coins native to other chains, wrapped copies and
stablecoins are left off.

Liquidity is what sits in a token's pools today, counting only pools
priced within three times of its busiest one. A pool nobody trades keeps
the price of its last trade and values what it holds at that price: one
dead pool showed 2.2 billion dollars for a token worth 1.5 million.

### How a row is checked

1. The name the host said has to match the token. A ticker alone decides
   nothing, because copies share it.
2. The token must already have had a Solana pool that day.
3. A token that is neither listed nor verified by Coingecko is not taken
   on its name alone.
4. Every first mention is read against the transcript, with the minute
   around it. 865 were read and 290 thrown out: lines about a
   person, a company, an app, or another coin with the same name.
5. The change since each token was first named is worked out a second
   time from Coingecko's own price for the coin, which is drawn from every
   market it trades on, and shown beside the pool's. A token where the two
   differ says so on its row. On 7 December 2026, 150 of the 151 listed
   tokens agreed.

That leaves over 170 tokens and over 250 first mentions on the board.

### Run it

The page runs on the data in this repo with no keys and nothing to
install. It needs Python 3.11 or newer:

```bash
python scripts/serve_early.py
```

Then open http://localhost:8151/early.

To rebuild the board you need a Coingecko API key in `.env`
(`COINGECKO_API_KEY=`, see `.env.example`):

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
python scripts/build_longtail.py --write --identify --onchain --min-shows 1
python scripts/build_longtail.py --review
python scripts/build_longtail.py --price --crosscheck
```

The first command lines up the tokens and matches each to a coin. The
second lays out every first mention nobody has read yet, with the minute
around it, to be kept or thrown out in `data/early_verdicts.json`. It
needs the transcripts, which are too big for this repo, and every mention
on the board has already been read. The third prices every mention that was read and kept, and checks each
against the second price. Answers from the API are kept in
`data/.longtail_cache/`, so a second run asks for very little.

The prices are refreshed every morning by `scripts/daily_channels_check.sh`:

```bash
python scripts/build_longtail.py --price --hold --crosscheck
```

With `--hold` a run nobody is watching may only move prices. If a row
would appear or vanish, or several tokens lose today's price at once,
nothing is written and the board on file stays.

## What else is on the site

- **Calls board** ([/calls](https://search.lexthedev.com/calls)). Every time
  Ansem or FaZe Banks said on air that they own something, named a pick or
  put a number on it, plus the same from Ansem's posts. Quoted word for
  word, linked to the second, priced from that day to today. Misses
  included; hedges and short-term trades are left off on purpose.
- **Their posts** ([/posts](https://search.lexthedev.com/posts),
  [/elon/posts](https://search.lexthedev.com/elon/posts)). What Ansem and
  Elon Musk wrote on X, searched apart from what they said out loud. The
  first, the latest and how many are read off the posts' own numbers, not
  guessed from the nearest matches, and every answer quotes a post and
  links to it.
- **Who said it first** ([/first](https://search.lexthedev.com/first)). For
  each coin, stock and idea on the list, every show's earliest recording
  that names it, in one dated line: the words, the second, the price that
  day and since. `scripts/build_first.py` reads every transcript for the
  names in `data/first_subjects.json`, and a person reads each first
  mention before it ships. The front door answers "who first talked about
  Hyperliquid" from the same file, with no search and no model.
- **Token dashboards** for
  [Market Bubble](https://search.lexthedev.com/demo/assets.html),
  [MCG Live](https://search.lexthedev.com/mcg/assets) and
  [ThreadGuy](https://search.lexthedev.com/threadguy/tokens). Every token,
  stock and index each show discussed, ranked by how deeply it was covered.
- **Clips.** On Market Bubble, MCG Live and ThreadGuy, any moment can be cut
  into a video of up to two minutes, 1080p, with the words burned in from
  the transcript.
- **The X bot.** Tag [@mbubbleSearch](https://x.com/mbubbleSearch) with a
  question and it answers in public, with the quote and a link to the
  moment.
- **On X itself.** The
  [MarketBubbleSearch for X](https://chromewebstore.google.com/detail/marketbubblesearch-for-x/jhimkclbaiekgidpjiaggganflddejke)
  Chrome extension puts a summary button under the shows' posts on X: the
  summary, a box to ask about the recording, and every time plays at that
  second in X's own player. On a clip it says which episode it is from.
  The code is in [extension/](extension/).
- **A box for a show's own site.** The same search as an iframe, for
  Market Bubble, MCG Live, ThreadGuy and rasmr (`marketbubble`, `mcg`,
  `threadguy`, `rasmr`). It asks that show only, and its times open the
  show's own recordings. Add `?theme=light` for a light page.

  ```html
  <iframe src="https://search.lexthedev.com/embed/mcg" title="Search MCG Live"
          width="100%" height="560" style="border:0" loading="lazy"></iframe>
  ```
- **An open API.** JSON, no key, answers streamed as they are written.
  [llms.txt](https://search.lexthedev.com/llms.txt) says what is indexed and
  how to ask.
- **Support bots** on the same engine, answering from a company's own docs
  with sources: [Bullpen Concierge](https://concierge.lexthedev.com) for the
  BullpenFi terminal, and one for ClawPump.

Not affiliated with any show or its hosts. Informational only, not
financial advice.

## How it works

It is a RAG pipeline: pull the relevant passages from the transcripts
first, then answer only from those. If the archive does not have it, the
answer says so instead of guessing.

**Getting a recording in**

1. Transcribe it with Whisper (hosted on Groq, or locally with MLX). This
   works on X broadcasts, which have no captions at all.
2. Split it into ~2,400 character passages that keep their start time.
3. Embed each passage with Voyage AI and store it in Pinecone, one
   namespace per archive.
4. Fingerprint the voices so an answer knows who said a line, and refuse
   to name a speaker rather than guess.
5. Check it landed: the last step asks the live index about the new
   recording, and it does not count as ingested until it can be found.

MCG Live, ThreadGuy and rasmr are picked up every morning by a scheduled job;
Market Bubble shows are added after they air.

**Answering a question**

1. Embed the question (cached, so a repeated question costs nothing).
2. Search by meaning in Pinecone, plus an exact-word index for rare tokens
   like tickers and names that an embedding barely moves for.
3. Rerank the candidates with Voyage's reranker.
4. Answer only from the passages that came back, citing the second each
   one starts. Questions about now ("this week", "the latest episode") are
   searched in the newest recordings first.

**The calls board** is built the other way round from search: a model
proposes calls from each show, code refuses anything that is not word for
word in the transcript or not in the host's voice, and a person reads
every row that is left. Prices come from Yahoo's chart data, by each
listing's own symbol.

## Stack

- Python 3.12, FastAPI, async throughout
- Pinecone (vectors), Voyage AI (embeddings and reranking)
- Claude Haiku for answers, with every model call going through
  [UsePod](https://usepod.ai)
- Whisper via Groq for transcription, yt-dlp and ffmpeg for clips
- Plain HTML, CSS and JavaScript for the pages, no build step
- Docker on Render, GitHub Actions for CI

## Project layout

```
app/                  the backend
  main.py             routes, static pages, share cards
  podcast.py          timestamped search over one archive (shared by all six)
  recency.py          "this week" and "the latest" questions
  terms.py            exact-word lookup for rare tokens
  attribution.py      refuses to put one host's words in the other's mouth
  calls.py            the calls board (pure: quotes, voices, tallies)
  call_prices.py      prices for the calls board
  posts.py            search over Ansem's and Elon Musk's own posts
  post_words.py       their first, latest and how many posts on a subject
  assets.py           token extraction and ranking
  clipper.py          captioned video clips
  x_bot.py            the X bot
  agent.py            the support bots
  security.py         rate limits and admin auth
demo/                 every page on the site
scripts/              ingest, transcribe, extract, build and verify
evals/                live evals: retrieval, coverage, faithfulness
tests/                the test suite (runs offline, no API keys)
data/                 shelves, speaker maps and built boards
```

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env   # fill in your keys
uvicorn app.main:app --reload
```

You need keys for Anthropic (or an Anthropic-compatible endpoint),
Voyage AI and Pinecone. The X bot is off unless `X_BOT_ENABLED=true`.

## Tests

```bash
ruff check .
pytest -q
```

The suite runs offline with no API keys, and CI runs both on every push.
It covers the search and answer contracts, the attribution rules, every
row on the calls board against its transcript, the pages themselves
(numbers that must come from the live archive, links, share cards), and
the security limits.

`evals/` holds the live evals: answers are audited against the exact
passages they were written from, quotes must appear in a retrieved
passage, and cited timestamps must be near a returned moment.
