"""Questions about now.

"What did Ansem pick as his trades this week" was asked two days after a
show in which he named three, and the archive answered from May and June.
Nothing in a search by meaning knows when anything was said: "this week"
is two words in a question whose other words match a dozen older shows
just as well, and the newest hour of tape is one episode in fifty.

So a question that is about the present is searched in the present. This
says whether a question is one of those and how far back it reaches, and
picks the recordings that fall inside that reach. The index does the rest
with a filter on the episode, the way it already narrows to passages
where a named host speaks: same vectors, same search, a smaller place to
look.

"Now" is the newest recording in the archive, not the clock on the wall.
An archive whose last upload was nine days ago still has a latest
episode, and somebody asking for it does not want to be told nothing
aired this week.

A phrase is here only if it points at the present on its own. "Last" is
not: "last cycle" and "last year" are about the past, and people say them
constantly.

The newest recordings are only the first place to look. The Record is ten
people and the newest thing on its shelf is an interview with CZ, so the
first version of this answered "what did the Fed chair say at the latest
press conference" from CZ. Two things follow. When a question names one of
the people an archive is filed under, "now" is that person's newest
recording. And when the newest recordings turn out not to be about the
question, it is answered from the most recent recording that is, and the
model is told it is not the newest, so it says the date instead of calling
it current.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from . import names
from .terms import words

# The newest recording, and the day before it: a Market Bubble show goes
# out on X on Thursday and its YouTube cut is dated Friday, and both are
# "the latest episode".
_LATEST = 2
_SHOW = r"(?:episode|ep|show|stream|broadcast|pod|podcast|market\s+open|one)"
_WINDOWS: tuple[tuple[re.Pattern, int], ...] = (
    (re.compile(rf"""(?ix)\b(?:
          latest | most\s+recent
        | (?:last|newest|previous) \s+ {_SHOW}
        | last\s+night(?:'?s)? | tonight(?:'?s)?
        | today(?:'?s)? | yesterday(?:'?s)?
        )\b"""), _LATEST),
    (re.compile(r"""(?ix)\b(?:
          this\s+(?:past\s+)?week(?:'?s)? | (?:the\s+)?past\s+week
        | recently | lately | these\s+days | nowadays
        | right\s+now | currently | at\s+the\s+moment
        )\b"""), 7),
    (re.compile(r"(?i)\blast\s+week(?:'?s)?\b"), 14),
    (re.compile(r"(?i)\b(?:this|(?:the\s+)?past)\s+month(?:'?s)?\b"), 31),
    (re.compile(r"(?i)\blast\s+month(?:'?s)?\b"), 62),
)


def window_days(query: str) -> int | None:
    """How many days back from the newest recording a question reaches.

    None when the question is not about now. The tightest phrase wins:
    "the latest on what he said this month" is asking for the latest.
    """
    found = [days for pattern, days in _WINDOWS if pattern.search(query or "")]
    return min(found) if found else None


@dataclass(frozen=True)
class Recent:
    """The recordings a question about now should be answered from."""

    ids: tuple[str, ...]
    since: str          # the oldest date among them
    newest: str         # the newest date among them
    title: str          # of the newest of them
    # Set when these are not the newest recordings in the archive: the
    # title and date of the one that is, which had nothing on the question.
    after: tuple[str, str] | None = None

    def note(self) -> str:
        """What the model is told, after the excerpts and the question.

        It cannot see what was left out, so it is told: without this it
        would treat six passages from one week as six passages chosen
        from two years and hedge accordingly.
        """
        span = (f"from {self.since} to {self.newest}"
                if self.since != self.newest else f"from {self.newest}")
        if self.after:
            title, day = self.after
            return (
                "This question is about what is recent. The newest recording "
                f"searched is \"{title}\" ({day}), and nothing in the newest "
                "recordings is close to what was asked. The excerpts "
                "above are from the most recent recording that is: "
                f"\"{self.title}\" ({self.newest}). Answer from them, give "
                "that date, and say plainly that this is the most recent the "
                "archive has on it. Do not describe it as this week's or as "
                "the newest recording, and do not answer from memory.")
        return (
            "This question is about what is recent. The excerpts above were "
            f"taken only from the newest recordings in this archive, {span}; "
            f"the newest is \"{self.title}\" ({self.newest}). Answer from "
            "them and say which recording and date each point comes from. "
            "If they do not cover what was asked, say that the most recent "
            "recordings do not, rather than answering from memory or "
            "implying an older view is current.")


def _day(row: dict) -> str:
    return str(row.get("published_at") or "")[:10]


def _dated(rows: list[dict]) -> list[tuple[str, str, str]]:
    """(date, id, title) for every row that can be placed in time, oldest
    first. A row with no date cannot be, and is left out."""
    dated = []
    for row in rows or ():
        ident = str(row.get("episode_id") or row.get("id") or "")
        stamp = _day(row)
        try:
            date.fromisoformat(stamp)
        except ValueError:
            continue
        if ident:
            dated.append((stamp, ident, str(row.get("title") or "")))
    dated.sort()
    return dated


def recent(rows: list[dict], days: int, *, upto: str | None = None) -> Recent | None:
    """The recordings within `days` of the newest one in `rows`.

    Rows are whatever shelf the archive keeps: an id under "episode_id" or
    "id", a "published_at" that starts with a date, a title.

    `upto` ends the window on an earlier day instead: the same reach, back
    from the last recording that had something to say.
    """
    dated = _dated(rows)
    if upto:
        dated = [row for row in dated if row[0] <= upto]
    if not dated:
        return None
    newest, _, title = dated[-1]
    floor = (date.fromisoformat(newest) - timedelta(days=days - 1)).isoformat()
    inside = [(stamp, ident) for stamp, ident, _ in dated if stamp >= floor]
    # An id can sit on a shelf twice; order kept, newest last.
    ids = tuple(dict.fromkeys(ident for _, ident in inside))
    return Recent(ids=ids, since=inside[0][0], newest=newest, title=title)


def named(rows: list[dict], query: str) -> list[dict]:
    """The recordings of the person a question names, or all of them.

    Only a shelf that files each recording under a person has anything to
    match, by a "subject" on the row. "What has Powell said recently" is
    then about Powell's newest recording and not the archive's, which
    belongs to somebody else. Matched on the whole name or the surname, as
    a word: "powell's" yes, "powellton" no.
    """
    asked = (query or "").lower()
    mine = []
    for row in rows or ():
        subject = str(row.get("subject") or "").strip().lower()
        if not subject or subject == "unknown":
            continue
        surname = subject.split()[-1]
        if (re.search(rf"\b{re.escape(subject)}\b", asked)
                or re.search(rf"\b{re.escape(surname)}\b", asked)):
            mine.append(row)
    return mine or list(rows or ())


# Whether the newest recordings are where the answer is, from how their
# best passage scores against the best in the whole archive. Measured on
# twenty-one questions across the five archives, 12 October 2026.
#
# By the search itself: every question the newest recordings did answer
# kept at least 0.80 of the archive's best score ("which projects were on
# mcg this week", the lowest). CZ's interview, asked about the Fed chair's
# press conference, kept 0.71; asked about Warsh, Powell and Dimon, 0.51 to
# 0.64. A running show is always roughly on its own subject. A shelf of
# separate people is not.
NEAR = 0.75
# By the reranker, which reads the words: the questions the newest
# recordings answered kept 0.67 or more of the best ("what is ansem bullish
# on right now", the lowest). Asked for the latest on something they never
# mention, they kept 0.45 (ThreadGuy on the Anthropic S-1, last discussed
# nine days earlier) to 0.54 (MCG on ClawPump).
COVERS = 0.57
# And how near the best an older recording has to come to be the one the
# question is answered from instead. The present gets the benefit of the
# doubt, because it was asked for. Anything else has to be on the subject.
CLOSE = 0.85


def is_here(window_best: float, archive_best: float,
            window_read: float | None, archive_read: float | None) -> bool:
    """True when the newest recordings are about the question.

    The first pair are the search's scores, the second the reranker's,
    which may be missing: it is a quality step and allowed to fail. Both
    have to agree that the present is in the running.
    """
    if window_best <= 0 or archive_best <= 0:
        return False
    if window_best < NEAR * archive_best:
        return False
    if window_read is None or archive_read is None or archive_read <= 0:
        return True
    return window_read >= COVERS * archive_read


def last_on(read: list[tuple[str, float]], rows: list[dict], days: int,
            passed: Recent) -> Recent | None:
    """The most recent recordings that are about the question.

    `read` is (recording id, reranker's score) for the best passages in
    the whole archive. A recording counts when one of its passages comes
    within CLOSE of the best there is. The newest of those ends the
    window, which reaches as far back as the question did.

    None when nothing can be placed in time. If the newest that counts
    turns out to be inside the window that was passed over, that window
    comes back as it was: it is the present after all.
    """
    if not read:
        return None
    best = max(score for _, score in read)
    if best <= 0:
        return None
    about = {ident for ident, score in read if score >= CLOSE * best}
    days_of = {ident: stamp for stamp, ident, _ in _dated(rows)}
    placed = sorted(days_of[ident] for ident in about if ident in days_of)
    if not placed:
        return None
    if set(passed.ids) & about:
        return passed
    found = recent(rows, days, upto=placed[-1])
    if found is None:
        return None
    newest = _dated(rows)[-1]
    return Recent(ids=found.ids, since=found.since, newest=found.newest,
                  title=found.title, after=(newest[2], newest[0]))


# --- a question about a subject, with no "now" in it --------------------------
#
# "What did Ansem say about NVIDIA on the show" was asked on 14 December
# 2026. The six passages that came back were the six nearest in meaning,
# the newest of them from 28 October, and the reply opened "On the most
# recent one (Oct 28, 2026)". He had talked about it on the show on 5
# November and again on 10 December. The search had never been asked what
# was newer, and the model took the newest thing it was handed for the
# newest thing there is.
#
# So two things. Newer recordings are asked about the same subject, and
# what they say is added. And nothing is called the most recent, here or
# in the finished answer, unless the search was run for that.

# A question that points at the past already says which past it wants.
_THEN = re.compile(r"""(?ix)\b(?:
      when | first | firstly | earliest | original(?:ly)? | initially
    | ago | before | back\s+(?:in|then|when) | used\s+to | history | all\s+time
    | last\s+(?:year|cycle|summer|winter|spring|fall|time|bull|bear)
    | jan(?:uary)? | feb(?:ruary)? | march | april | (?:in|on|since|of)\s+may
    | june? | july? | aug(?:ust)? | sept?(?:ember)? | oct(?:ober)?
    | nov(?:ember)? | dec(?:ember)?
    | 20[12]\d | q[1-4]
    | (?:ep|eps|episode|episodes|number|no\.?|\#)\s*\#?\d+
    )\b | \#\d+""")

# Who did the talking, in "what did X say about". When X is a guest, a
# newer recording that says the word is somebody else talking about it.
_WHO_SAID = re.compile(
    r"(?i)\b(?:did|does|do|has|have|is|was|were)\s+(?:the\s+)?"
    r"([\w'.]+(?:\s+[\w'.]+)?)\s+(?:ever\s+|just\s+|really\s+)?"
    r"(?:say|says|said|saying|think|thinks|thought|mention|mentioned|talk|"
    r"talked|talking|call|called|feel|believe|discuss|discussed|predict|"
    r"predicted|bullish|bearish|like|want|explain|explained)\b")
_ANY_HOST = frozenset("""
ansem banks faze threadguy thread guy rasmr mcg dom zach lex he she they we
you i it anyone anybody somebody someone people everyone hosts host show guys
market bubble elon musk guests guest crew team
""".split())

# Words a question is asked with, next to the ones it is about.
_ASKING = frozenset("""
what which who whom whose where why how did does do done has have had is was
were are been be say says said saying tell told talk talked talking think
thinks thought mention mentioned mentions discuss discussed discusses call
called calls view views opinion opinions take takes thoughts stance position
feel feels believe believes predict predicted bullish bearish explain explained
the a an and or but for with from that this these those them their there here
about on in of to at by as it its if so not any some all ever just really
episode episodes ep show shows stream streams broadcast broadcasts podcast pod
video videos clip recording archive market bubble
ansem banks faze threadguy thread guy rasmr mcg elon musk he she they we you i
hosts host guests guest people anyone anybody someone everybody me my your his
her our please can could would should will
more most much many lot lots good bad best worst new thing things stuff know
""".split())


def subject_of(query: str, people: tuple[str, ...] = ()) -> list[str]:
    """The words a question is about, spelled the way the archive is read.

    Short on purpose: "what did ansem say about nvidia on the show" is
    about one word. Empty when nothing is left, and then there is nothing
    to look for. `people` are the names this archive files recordings
    under: Jamie Dimon does not say "Jamie Dimon" in his own interviews.
    """
    asked = words(names.fix(query or "")[0])
    found = [w.removesuffix("'s") for w in asked]
    skip = _ASKING | {w for name in people for w in words(name)}
    return list(dict.fromkeys(
        w for w in found if len(w) > 1 and w not in skip))


def wants_newer(query: str, people: tuple[str, ...] = ()) -> bool:
    """True when a newer recording could change the answer.

    Not when the question is about now, which is searched there already,
    and not when it names its own past. And not when it asks what a guest
    said: only his own appearance holds that.

    `people` are the names this archive files recordings under.
    """
    if window_days(query) is not None or _THEN.search(query or ""):
        return False
    if not subject_of(query, people):
        return False
    known = _ANY_HOST | {w for name in people for w in words(name)}
    speaking = _WHO_SAID.search(query or "")
    return not speaking or any(w.removesuffix("'s") in known
                               for w in words(speaking.group(1)))


def newer_than(rows: list[dict], day: str) -> tuple[str, ...]:
    """Every recording dated after `day`, oldest first."""
    return tuple(dict.fromkeys(
        ident for stamp, ident, _ in _dated(rows) if stamp > (day or "")[:10]))


def says(text: str, subject: list[str]) -> bool:
    """Every word of the subject is said in the passage."""
    said = {w.removesuffix("'s") for w in words(names.fix(text or "")[0])}
    return bool(subject) and all(w in said or f"{w}s" in said for w in subject)


def around(text: str, subject: list[str], lines: int = 2) -> str:
    """The lines of a passage that say the subject, and a few either side.

    "Nvidia is actually negative on the year now" is one line in two
    minutes about the whole market. Read whole, that passage scored below
    two that only named Jensen; read here, it is plainly about NVIDIA.
    Empty when no line says any of it.
    """
    said = [line for line in (text or "").splitlines() if line.strip()]
    at = [i for i, line in enumerate(said)
          if any(says(line, [w]) for w in subject)]
    near = sorted({j for i in at
                   for j in range(max(0, i - lines), min(len(said), i + lines + 1))})
    return "\n".join(said[j] for j in near)


# How a newer passage has to read next to the best one already found, by
# the reranker, as a share of it: the passage whole or the lines around the
# subject, whichever is nearer. Measured on twenty-three questions over
# three archives, 14 December 2026. Passages that say the word and are
# about it had 0.70 or more (Ansem on NVIDIA, 5 November, 0.88; ThreadGuy
# on Nvidia, 1 December, 0.70); Banks's passages that only have Solana in
# them, 0.61 and less. A passage that never says it, because the captions
# did not or he said "Pump", has to be as close as CLOSE asks of any other.
SAYS_IT = 0.70
# Below this the best passage is not about the question either ("ansem on
# olive oil" had 0.43), and a newer one as good as that is no better.
ON_SUBJECT = 0.50
# How many are added. They never replace anything.
NEWER = 2


def newer_word(found: list[tuple[str, str, bool, float]]) -> list[int]:
    """Which of the newer passages to add, by their place in `found`.

    `found` is (recording id, day, says the subject, its share of the best
    score) for each. The newest recordings that qualify, one passage from
    each, because what is missing is what came last.
    """
    good = [i for i, (_, _, said, share) in enumerate(found)
            if share >= (SAYS_IT if said else CLOSE)]
    best: dict[str, int] = {}
    for i in good:
        held = best.get(found[i][0])
        if held is None or found[i][3] > found[held][3]:
            best[found[i][0]] = i
    return sorted(best.values(),
                  key=lambda i: (found[i][1], found[i][3]), reverse=True)[:NEWER]


NOT_BY_DATE = (
    "The excerpts above were picked by subject from the whole archive, not "
    "by date, and you cannot see what was left out. Give the date of what "
    "you use beside its timestamp, never in place of it: every point still "
    "needs the timestamp of its line, like 16:16. Do not call any excerpt, "
    "show, take or remark the most recent, the latest, the last or the "
    "newest, and do not write \"most recently\": write \"on 5 Nov, around "
    "16:16\" instead.")


def since_note(moments: list[tuple[str, str]]) -> str:
    """NOT_BY_DATE, and where the newer passages say it.

    Handed the 5 November passage with the rest, the model still opened on
    October's "they haven't topped yet" and never said that a week later
    the stock was down on the year: one line in two minutes about
    something else is easy to read past. So it is told which line.

    `moments` are (day aired, time of the line). Dates and times only: this
    is read as an instruction, and what somebody said on a show must never
    be.
    """
    if not moments:
        return NOT_BY_DATE
    listed = " and ".join(f"at {at} in the excerpt aired {day}"
                          for day, at in moments)
    return (f"{NOT_BY_DATE}\n"
            f"It also came up after all the other excerpts: {listed}. Read "
            "those lines before you answer. If one of them says something "
            "different from an earlier excerpt, a price that has turned or a "
            "view that has moved, lead with it and give the earlier one as "
            "what was said before. If it only mentions the subject in "
            "passing, leave it out or say so in one clause.")


# The same claim, taken out of a finished answer. Asked not to, a model
# still does it now and then, and it is the first thing a reader on X sees.
# Only where the date is right beside it, so nothing is lost: "the most
# recent quarter" is somebody's revenue and stays.
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
          r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_DATE = (rf"(?:{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+20\d\d)?"
         rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}(?:,?\s+20\d\d)?"
         r"|20\d\d-\d\d-\d\d)")
_NEWEST = r"(?:most\s+recent|latest|newest)"
_KIND = (r"(?:one|episode|ep|show|stream|broadcast|video|recording|excerpt|"
         r"appearance|mention|take|word|comment|comments|remark|remarks|view|"
         r"update|read|statement|discussion|mentions)")
_CLAIMS = (
    # "Most recently, on Dec 10 he said", "Most recently (Dec 10) Ansem said"
    (re.compile(rf"(?i)\bmost\s+recently,?\s+(?:on|in)\s+({_DATE})"), r"on \1"),
    (re.compile(rf"(?i)\bmost\s+recently,?\s*\(\s*({_DATE})\s*\)"), r"on \1"),
    # "On the most recent one (Oct 28, 2026), Ansem"
    (re.compile(rf"(?i)\b(?:on|in)\s+the\s+{_NEWEST}\s+one,?\s*"
                rf"\(\s*({_DATE})\s*\)"), r"on \1"),
    # "His most recent word: on 29 Oct 2026 he said"
    (re.compile(rf"(?i)\b(?:his|her|their|the|[A-Z][\w]+(?:'s|s'))\s+{_NEWEST}\s+"
                rf"{_KIND}:\s+on\s+({_DATE})"), r"on \1"),
    # "Ansem's most recent take (Dec 10):", "on the latest episode (Dec 10)"
    (re.compile(rf"(?i)\b{_NEWEST}\s+({_KIND}),?\s*\(\s*({_DATE})\s*\)"),
     r"\2 \1"),
    # "His most recent mention, Dec 3: NEAR up 3%"
    (re.compile(rf"(?i)\b{_NEWEST}\s+({_KIND}),\s+(?:on\s+)?({_DATE})"), r"\2 \1"),
)
_STARTS = re.compile(r"(?:\A|[.!?]\s+|\n\s*)\Z")


def plain_dates(answer: str) -> tuple[str, list[str]]:
    """The answer with the date in place of "most recent", and what went.

    For answers whose excerpts were picked by subject. One that was asked
    about now, and was searched there, keeps its wording: there it is true.
    """
    changed: list[str] = []
    for pattern, to in _CLAIMS:
        def one(m: re.Match, to: str = to) -> str:
            new = m.expand(to)
            # "On Dec 10" where a sentence starts, "on Dec 10" inside one.
            if _STARTS.search(m.string[:m.start()]):
                new = new[:1].upper() + new[1:]
            changed.append(m.group(0))
            return new
        answer = pattern.sub(one, answer or "")
    return answer, changed
