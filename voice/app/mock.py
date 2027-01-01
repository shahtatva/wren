"""A mock interview's pure logic: its cues, who is interviewing whom, and the words that bring Wren back.

No I/O and no model calls, so voice, POST /turn and tests all lean on the same rules.

Cues. The model starts and ends a mock by writing a bracketed cue, which is never spoken. In a
check-in, Wren's whole reply is [mock: Sprout Social], or [mock] when no company was named. The
interviewer ends its part with [step out], and writes [move on] when an answer needs no follow-up.
CueFilter finds a cue in the streaming reply, holds back any text that might still turn into one, and
drops everything after it.

Questions. A mock asks its planned questions word for word, in order, then CLOSER (Mock.line). Where it
is comes only from its saved lines (place_in), so a reply that was cut off leaves nothing to undo.

Instead of an answer. instead() says when their words aren't one: they missed the question, want a moment or a skip, or
cut in and said to go ahead. Only an answer uses up a question or its follow-up.

Stepping out. step_out_reason() reads what the user just said and says why Wren should take over
from the interviewer, or None to keep the interview going. The first match wins, in this order:
crisis, ai, stop, pause. Safety comes first, so nobody in danger is taken for someone asking for
a pause. The code only acts on plain requests, because a wrong guess ends someone's practice:
loose phrases, plain controls like "Stop." or "Time out.", and "step out" on its own, count only in
a short message, so a long answer about stepping out of a comfort zone, or "we had to stop the
launch", goes on. The interviewer's own [step out] is the backstop for anything looser.

Starting for a job. The Practice page names a saved job, or GENERAL, and resolve_target() finds what the
mock is for. opening_lines() is what Wren says first, and declines_start() says whether their words, before
the first question, are anything but a greeting or a yes.
"""

import re
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, time
from typing import Literal, NamedTuple, Protocol

from app.memory.types import Job, PipelineEntry, Question
from app.questions import TYPE_NAMES, asks, sentences, standard_questions

# Each sentence is its own segment, and the first is the switch line.
STEP_IN = ("Okay, stepping into role.",)
STEP_BACK_IN = ("Okay, stepping back into role.",)
STEP_OUT = ("Stepping out.", "It's me again.")
CLOSER = "What questions do you have for me?"  # the interviewer's last question, after the planned ones
# Before a planned question, these stand in for the interviewer's own sentence when the model gives none: after an
# answer, and when they asked to hear the question again.
NEXT_LEAD = "Thanks."
AGAIN_LEAD = "Sure."
# What the code says to words that are no answer (instead), with no model call: before a question they skipped to or cut
# in on, and while they think.
FINE_LEAD = "No problem."
TIME_LINE = "Take your time."
# First names only, none over six letters, so they fit the page's speaker column.
INTERVIEWER_NAMES = ("Dana", "Priya", "Marcus", "Elena", "Jordan", "Nadia", "Theo", "Grace", "Omar", "Lena")

GENERAL = "general"  # what the page sends instead of a job's id for an interview that isn't for one

StepOutReason = Literal["crisis", "ai", "stop", "pause"]


@dataclass(frozen=True)
class Target:
    """What the mock practices for. Whatever isn't known stays None, and questions stays empty."""

    company: str | None = None
    role: str | None = None
    stage: str | None = None
    notes: str | None = None
    summary: str | None = None  # what the job is, in the planner's two sentences
    questions: tuple[Question, ...] = ()  # planned for this job


@dataclass(frozen=True)
class Mock:
    """One mock interview. Frozen, so the session can restore it by reference."""

    id: int
    name: str
    title: str
    target: Target
    on: bool = True  # the interviewer has the floor
    resumable: bool = False  # Wren stepped out for a reason that lets the interview pick back up
    last_step_out: str | None = None  # why it last stepped out, until it picks back up

    @property
    def questions(self) -> tuple[Question, ...]:
        """The planned questions: the job's own, or the standard ones for its stage."""
        return self.target.questions or standard_questions(self.target.stage)

    @property
    def closer(self) -> int:
        """The closer's number, one past the last planned question."""
        return len(self.questions) + 1

    def line(self, n: int) -> str:
        """Planned question n, counting from 1, or the closer after the last one."""
        return CLOSER if n == self.closer else self.questions[n - 1].text

    def who(self) -> str:
        company = self.target.company
        if self.title == "interviewer":
            return f"one of the interviewers at {company}" if company else "an interviewer"
        return f"the {self.title} at {company}" if company else f"a {self.title}"

    def introduction(self) -> str:
        if self.target.company:
            return f"I'm {self.name}, {self.who()}."
        return f"I'm {self.name}, and I'll be your {self.title} today."


class Line(Protocol):
    """A saved line of the mock (conversation.HistoryTurn)."""

    speaker: Literal["user", "wren"]
    text: str
    interrupted: bool
    in_role: bool
    q: int | None
    asked: str | None


class Place(NamedTuple):
    """Where a mock is, from its saved lines."""

    question: int  # the last planned question they've heard, counting from 1. 0 before the first
    since: tuple[Line, ...]  # what the interviewer has said after it
    introduced: bool  # they've heard the interviewer say something
    instead: "Instead | None"  # what the last thing they said was, when it wasn't an answer (instead)

    def asking(self, mock: Mock) -> tuple[str, int | None]:
        """The question they're on, and its number when it's a planned one. That's the last planned one, unless the
        interviewer has spoken since: then it's the follow-up it asked, whole even if they cut in on it, or else the
        next planned one, never past the closer."""
        if not self.since:
            return mock.line(self.question), self.question
        last = self.since[-1]
        if last.asked is not None:
            return last.asked, None
        said = [] if last.interrupted else sentences(last.text)
        if said and asks(said[-1]):
            return said[-1], None
        n = min(self.question + 1, mock.closer)
        return mock.line(n), n


def place_in(mock: Mock, lines: Sequence[Line]) -> Place:
    """Where the mock is, from its saved lines. Before the closer, a reply to something they asked back isn't the
    interviewer moving on: cut off before it got to the question again, it leaves them on that question, with its
    follow-up still to come. Nor is a reply that gives them a moment. After the closer every other line counts, since
    answering them is all that's left."""
    question, since, said = 0, [], None
    for line in lines:
        if not line.in_role:
            said = instead(line.text, again=said == "asked_back")
        elif line.q is not None:
            question, since = line.q, []
        elif said != "time" and (question == mock.closer or said not in ("asked_back", "go_ahead")):
            since.append(line)
    return Place(question, tuple(since) if question else (), any(line.in_role for line in lines), said)


@dataclass(frozen=True)
class Cue:
    kind: Literal["mock", "step_out", "move_on"]
    company: str | None = None  # only a [mock: company] cue has one


_CUE = re.compile(r"\[\s*(mock|step\s+out|move\s+on)\s*(?::\s*([^\]]*?))?\s*\]", re.IGNORECASE)
_MAX_CUE = 60  # characters, brackets included. A longer bracket is something else.


def _cue_of(match: re.Match[str]) -> Cue:
    kind = match.group(1).lower()
    if kind == "mock":
        return Cue("mock", match.group(2) or None)
    return Cue("step_out" if kind.startswith("step") else "move_on")


class CueFilter:
    """Takes a streaming reply one delta at a time and returns the text that is safe to speak.

    A "[" might open a cue, so it and what follows are held back until the "]" shows what they are,
    or until _MAX_CUE characters have passed without one. The same text gives the same result
    however it is split into deltas.
    """

    def __init__(self) -> None:
        self.cue: Cue | None = None
        self._held = ""

    def reset(self) -> None:
        self.cue, self._held = None, ""

    def feed(self, delta: str) -> str:
        if self.cue is not None:  # nothing after a cue is spoken
            return ""
        text, self._held = self._held + delta, ""
        out: list[str] = []
        while text:
            start = text.find("[")
            if start < 0:
                out.append(text)
                break
            out.append(text[:start])
            text = text[start:]
            end = text.find("]", 0, _MAX_CUE)
            match = _CUE.fullmatch(text[: end + 1]) if end >= 0 else None
            if match:
                self.cue = _cue_of(match)
                break
            if end < 0 and len(text) < _MAX_CUE:  # no "]" yet, and it could still turn into a cue
                self._held = text
                break
            out.append("[")  # not a cue: let the bracket through and look again after it
            text = text[1:]
        return "".join(out)

    def flush(self) -> str:
        """Release held-back text that turned out not to be a cue."""
        held, self._held = self._held, ""
        return held


def _name_words(name: str | None) -> str:
    return " ".join(re.findall(r"[^\W_]+", (name or "").casefold()))


def same_company(a: str | None, b: str | None) -> bool:
    """Case- and punctuation-blind. One name may sit inside the other, as whole words."""
    a, b = _name_words(a), _name_words(b)
    return bool(a and b) and (f" {a} " in f" {b} " or f" {b} " in f" {a} ")


# A "(...)" or "[...]" part of a name, or one left open to the end: a cue's company can't hold a "]".
_ASIDE = re.compile(r"\([^)]*\)?|\[[^\]]*\]?")
_NAME_ENDS = ".,;:!?\"'- "


def plain_company(text: str | None) -> str | None:
    """The company a [mock: ...] cue names, said plainly: "Acme (Series B)" is "Acme". The introduction
    speaks a company that isn't in the pipeline as the cue names it, and scripted lines aren't cleaned.
    A model that copies the prompt's placeholder, [mock: company], named no company."""
    plain = " ".join(_ASIDE.sub(" ", text or "").split()).strip(_NAME_ENDS)
    return plain if plain and plain.casefold() != "company" else None


def _soonest(entry: PipelineEntry) -> tuple[date, time]:
    return entry.next_date or date.max, entry.next_time or time.max


# Words in a stage that mean there's no interview left to practice for.
_OVER = re.compile(r"reject|declin|withdr|offer|accept|closed", re.IGNORECASE)


def upcoming(entries: Sequence[PipelineEntry], today: date) -> tuple[PipelineEntry, ...]:
    """The interviews still to practice for: dated today or later, or not dated yet, and not over."""
    return tuple(
        entry for entry in entries
        if (entry.next_date is None or entry.next_date >= today) and not _OVER.search(entry.stage or "")
    )


def resolve_target(
    company: str | None, jobs: Sequence[Job], interviews: Sequence[PipelineEntry], target_roles: Sequence[str], *,
    job: str | None = None,
) -> Target:
    """What a mock is for. The first of these there is: the company they named, which is its newest saved job, its
    soonest interview, or the name as said; what the page asked for (job), a saved job or a general interview; the
    soonest dated interview; the newest job; an undated interview; a general interview for the profile's first
    target role. An interview whose company has a saved job becomes that job, for its planned questions. jobs are
    newest first, and interviews are upcoming() ones, in any order."""
    role = target_roles[0] if target_roles else None
    interviews = sorted(interviews, key=_soonest)

    def saved_at(name: str) -> Job | None:
        return next((job for job in jobs if same_company(name, job.fields.company)), None)

    def for_job(saved: Job) -> Target:
        fields = saved.fields
        notes = next((entry.notes for entry in interviews if same_company(fields.company, entry.company)), None)
        return Target(
            plain_company(fields.company), fields.role or role, TYPE_NAMES[fields.interview_type], notes, saved.summary,
            saved.questions,
        )

    def for_interview(entry: PipelineEntry) -> Target:
        saved = saved_at(entry.company)
        return for_job(saved) if saved else Target(entry.company, entry.role or role, entry.stage, entry.notes)

    if company := (company or "").strip():
        if saved := saved_at(company):
            return for_job(saved)
        entry = next((entry for entry in interviews if same_company(company, entry.company)), None)
        return for_interview(entry) if entry else Target(company, role)
    if job is not None:  # one that's gone is a general interview, as opening_lines() says
        saved = next((saved for saved in jobs if saved.id == job), None)
        return for_job(saved) if saved else Target(role=role)
    if interviews and interviews[0].next_date is not None:
        return for_interview(interviews[0])
    if jobs:
        return for_job(jobs[0])
    return for_interview(interviews[0]) if interviews else Target(role=role)


def opening_lines(company: str | None, *, missing: bool = False) -> tuple[str, ...]:
    """What Wren says before the mock the page asked for, one segment each. missing: the job it named isn't there."""
    return (
        "Hi, I'm Wren, an AI.",
        *(("I can't find that job right now, so this will be a general interview.",) if missing else ()),
        f"I'll play the interviewer for {company}." if company else "I'll play the interviewer.",
        "Say step out any time, and I'm back.",
    )


def interviewer_title(stage: str | None) -> str:
    stage = (stage or "").lower()
    if "manager" in stage:
        return "hiring manager"
    if any(word in stage for word in ("recruit", "screen", "phone")):
        return "recruiter"
    return "interviewer"


def interviewer_name(session_id: str, mock_id: int, avoid: str | None = None) -> str:
    """Invented, and the same for the same mock in any process, which hash() wouldn't be. avoid is the user's own
    first name: if the hash picks it, compared case-blind, the next name in the list takes its place."""
    i = zlib.crc32(f"{session_id}:{mock_id}".encode()) % len(INTERVIEWER_NAMES)
    if avoid is not None and INTERVIEWER_NAMES[i].casefold() == avoid.strip().casefold():
        i = (i + 1) % len(INTERVIEWER_NAMES)
    return INTERVIEWER_NAMES[i]


_SHORT = 8  # words. Loose phrases count only in a message this short.
_APOSTROPHES = str.maketrans("\u2018\u2019", "''")

# What people say instead of an answer: missing the question, a moment to think, a skip, or letting the interviewer go on.
# Each counts only in a short message. A longer one that holds the same words is an answer.
_INSTEAD_WORDS = 12
_START = r"^\W*(?:(?:sorry|wait|hold\s+on|um|uh|oh|okay|ok|so|well|and|but|no|yeah|yes|actually|wren)\W+)*"
_DONE = r"(?:\W+(?:sorry|please|again|there|now|then|thanks|thank\s+you|at\s+all|very\s+well))*\s*(?:[.!?]|$)"  # the sentence ends


def _only(*phrases: str) -> re.Pattern[str]:
    """The whole message is these phrases, in any order and number. Each is read once, the first way that fits (the
    "(?>" and "*+"), so a long message can't be tried every way there is: that once froze every session."""
    return re.compile(rf"\W*+(?:(?>(?:{'|'.join(phrases)})\b)\W*+)*+", re.IGNORECASE)


# Asking for the question again, or saying they missed it. In a sales answer "repeat business", "I'd repeat the test" and
# "I didn't get the job" aren't it.
_ASKS_BACK = re.compile(
    r"(?:" + _START + r"|[.!?,;]\s+|\b(?:(?:can|could|would|will)\s+you|need\s+you\s+to|go\s+ahead\s+and|possible\s+to|mind|please)\s+)"
    r"(?:(?:please|just|maybe|kindly)\s+)*"
    r"(?:repeat(?:ing)?(?=\s+(?:that|it|this|what|yourself|please|(?:the|your|that)\s+(?:question|last))\b|\s*(?:[.!?,]|$))"
    r"|rephras(?:e|ing)\b|(?:say|ask)(?:ing)?\s+(?:(?:that|it|me)\s+)?(?:again|(?:one|once)\s+more(?:\s+time)?)\b)"
    r"|\b(?:repeat|rephrase)\s+(?:the|that|this|your)\s+question\b"
    r"|" + _START + r"(?:come\s+again\b|(?:(?:one|once)\s+more(?:\s+time)?|what\s+was\s+that)" + _DONE + r")"
    r"|\bpardon\b|\bdidn't\s+catch\s+that\b|\bwhat\s+was\s+the\s+question\b"
    # "I didn't hear that", "I don't understand the question", "I couldn't hear you"
    r"|(?:" + _START + r"|\bi\s+(?:(?:really|quite|still|just)\s+)?)"
    r"(?:didn't|did\s+not|don't|do\s+not|couldn't|could\s+not|can't|cannot)\s+(?:(?:really|quite|fully)\s+)?"
    r"(?:(?:hear|catch|understand|follow)(?:\s+(?:you|it))?|get(?=\s+(?!it\b)\w))"
    r"(?:\s+(?:that|(?:the|your|that)\s+(?:whole\s+)?question|(?:the|that)\s+(?:last|first)\s+(?:part|bit|word|one)"
    r"|(?:all|any|some|most|part)\s+of\s+(?:that|it)|what\s+you(?:'re|\s+are)?\s+(?:just\s+)?(?:said|asked|mean|meant|asking)))?"
    + _DONE +
    r"|(?:" + _START + r"|\bi\s+(?:(?:just|think\s+i)\s+)?)missed\s+"
    r"(?:that|(?:the|your)\s+question|(?:the|that)\s+(?:last|first)\s+(?:part|bit|word)|(?:some|part|most|all)\s+of\s+(?:that|it))" + _DONE +
    r"|\b(?:not\s+(?:really\s+|quite\s+)?(?:sure|clear)(?:\s+on)?|don't\s+know)\s+(?:what\s+(?:you(?:'re|\s+are)?\s+(?:mean|asking|looking\s+for)"
    r"|that\s+means|the\s+question\s+(?:is|means))|(?:that\s+)?i\s+(?:understand|understood|follow|heard|caught)\b)"
    r"|\byou(?:'re|\s+(?:were|are))?\s+(?:just\s+|kind\s+of\s+)?(?:cut(?:ting)?\s+out|br(?:oke|eaking)\s+up|froze)\b",
    re.IGNORECASE,
)
# "What do you mean?", "Sorry, do you mean at work?". Not "Maybe fifty?", an answer said like a question.
_OPENS_A_QUESTION = re.compile(
    r"^\W*(?:(?:sorry|wait|um|uh|okay|ok|so|oh|well|and|but)\W+)*(?:(?:what|how|why|when|where|who|which)\b"
    r"|(?:can|could|would|should|do|does|did|is|are|was|were|have|has|will|am|may)\s+(?:i|you|we|it|that|this|they|there|the)\b)",
    re.IGNORECASE,
)

# A moment to think: "Let me think about that for a second.", "Can I have a second?", "That's a good question."
_A_MOMENT = r"(?:(?:just\s+)?(?:a|one|another)\s+)?(?:(?:quick|little)\s+)?(?:second|sec|moment|minute|bit)"
_THINK = (
    r"think(?:\s+(?:about|of|on|through))?(?:\s+(?:that|this|it|(?:an?|the)\s+(?:good\s+|best\s+)?(?:example|one|answer)))?"
    r"(?:\s+(?:one|question))?"
)
_UM = r"um+|uh+|er|ah"
_A_YES = r"oh|okay|ok|so|well|yeah|yes|sure|right|please|now|thanks|thank\s+you"
_TIME = _only(
    rf"(?:just\s+)?let\s+me\s+(?:just\s+)?(?:{_THINK}|see|take\s+{_A_MOMENT})",
    rf"i(?:'m|\s+am)\s+(?:just\s+|still\s+)?thinking(?:\s+about\s+(?:that|it))?",
    rf"(?:(?:can|could|may)\s+(?:i|you)|(?:do|would)\s+you\s+mind\s+if\s+i)\s+(?:(?:please|just)\s+)*"
    rf"(?:(?:have|take|get|give\s+me)\s+{_A_MOMENT}|{_THINK})",
    rf"i(?:'ll|'d)?\s+(?:just\s+)?(?:need|want|like|take)\s+(?:{_A_MOMENT}|to\s+{_THINK})",
    rf"give\s+me\s+{_A_MOMENT}", rf"to\s+{_THINK}", rf"for\s+{_A_MOMENT}",
    r"(?:just\s+(?:a|one)|one)\s+(?:second|sec|moment|minute)",  # "A minute." is how long something took
    rf"(?:hold\s+on|hang\s+on|wait)(?:\s+(?:for\s+)?{_A_MOMENT})?", r"bear\s+with\s+me", r"h+m+|m+",
    r"(?:(?:that's|that\s+is|what)\s+)?(?:an?\s+)?(?:(?:really|very)\s+)?(?:good|great|tough|hard|tricky|interesting)\s+question",
    r"(?:that's|that\s+is)\s+an?\s+(?:(?:really|very)\s+)?(?:good|great|tough|hard|tricky)\s+one",
    _UM, "sorry", _A_YES,
)
_NOT_TIME = _only("sorry", _A_YES)  # can't be all of it: "Yeah." and "Sure." are answers

# Leaving a question out: "Can we skip this one?", "Next question, please." Not "I'd skip the small talk", and not "I'd
# like to move on", which is why they're leaving.
_THIS_ONE = r"(?:(?:this|that|the)\s+(?:one|question)|this|that|it)"
_NEXT_ONE = r"(?:the\s+)?next(?:\s+(?:one|question))?"
_LEAVES_IT = (
    rf"(?:skip(?:\s+(?:over\s+)?{_THIS_ONE})?|pass(?:\s+on\s+{_THIS_ONE})?|come\s+back\s+to\s+{_THIS_ONE}"
    rf"|move\s+on\s+from\s+{_THIS_ONE}|(?:move|go|skip|jump|get)(?:\s+(?:on|ahead|straight))?\s+to\s+{_NEXT_ONE}"
    rf"|(?:do|try|have|get|hear|ask(?:\s+me)?)\s+(?:{_NEXT_ONE}|(?:a\s+different|another)\s+(?:one|question)|something\s+else))"
)
_SKIP_ENDS = r"(?:\W+(?:please|for\s+now|now|then|instead|later|sorry|thanks|thank\s+you|if\s+that's\s+(?:okay|ok|all\s+right|fine)))*\W*$"
_SKIP = re.compile(
    r"(?:\b(?:(?:can|could|may|should)\s+(?:we|i|you)|(?:is\s+it|would\s+it\s+be)\s+(?:okay|ok|all\s+right|possible)\s+(?:if\s+(?:we|i)|to)"
    r"|(?:do|would)\s+you\s+mind\s+if\s+(?:we|i)|let's|let\s+us|please)\s+(?:(?:please|just|maybe)\s+)*"
    rf"(?:{_LEAVES_IT}|move\s+on)"
    rf"|\b(?:i'd\s+(?:like\s+to|rather|prefer\s+to)|i\s+(?:want|need)\s+to|i'll)\s+(?:(?:just|maybe)\s+)*{_LEAVES_IT}"
    rf"|(?:{_START}|[.!?,;]\s+)(?:skip(?:\s+{_THIS_ONE})?|pass(?:\s+on\s+{_THIS_ONE})?|next(?:\s+(?:one|question))?)"
    rf"|(?:{_START}|[.!?]\s+)(?:move\s+on|(?:move|go)(?:\s+on)?\s+to\s+{_NEXT_ONE}|ask\s+me\s+(?:something\s+else|another\s+question))"
    rf"){_SKIP_ENDS}",
    re.IGNORECASE,
)

# Letting the interviewer go on, after cutting in: "Sorry, go ahead.", "Oh, sorry about that."
_GO_ON = _only(
    r"(?:i\s+)?didn't\s+mean\s+to\s+(?:interrupt|cut\s+(?:you\s+off|in)|talk\s+over\s+you)(?:\s+you)?",
    r"(?:(?:sorry|apologies)\s+)?(?:about|for|to)\s+(?:that|the\s+interruption|interrupt(?:ing)?(?:\s+you)?|cut(?:ting)?\s+(?:you\s+off|in))",
    r"(?:you\s+)?(?:can\s+)?(?:go(?:\s+(?:right\s+)?(?:ahead|on|first))|continue|carry\s+on|keep\s+going)",
    r"(?:and\s+)?finish(?:\s+(?:the|your|that)\s+(?:question|thought))?", r"you\s+were\s+saying", r"i'm\s+listening",
    r"my\s+(?:bad|mistake|fault)", r"(?:i'm\s+(?:so\s+)?)?sorry", r"apologies", r"excuse\s+me", r"no|oops|whoops", _UM, _A_YES,
)
_NOT_GO_ON = _only("no", _UM, _A_YES)

Instead = Literal["asked_back", "time", "skip", "go_ahead"]


def misses_it(text: str) -> bool:
    """Whether a short message says they missed the question, or asks for it again."""
    text = text.translate(_APOSTROPHES).strip()
    return len(text.split()) <= _INSTEAD_WORDS and _ASKS_BACK.search(text) is not None


def asks_back(text: str, *, again: bool = False) -> bool:
    """Whether they asked the interviewer something, or to hear the question again, instead of answering: a short
    message that ends on a question mark or misses the question (misses_it). again: they just did, and got the
    question back. Now a question mark counts only on something worded like a question, or "Maybe fifty?" would get
    the same question back for as long as they said it."""
    text = text.translate(_APOSTROPHES).strip()
    if len(text.split()) > _INSTEAD_WORDS:
        return False
    return misses_it(text) or (text.endswith("?") and (not again or _OPENS_A_QUESTION.match(text) is not None))


def instead(text: str, *, again: bool = False) -> Instead | None:
    """What they said instead of an answer, or None when it is one. None of these uses the question up: a moment to
    think ("time"), a question to leave out ("skip"), something asked back (asks_back, which takes again), or the
    floor handed back after cutting in ("go_ahead")."""
    words = text.translate(_APOSTROPHES).strip()
    if not words or len(words.split()) > _INSTEAD_WORDS:
        return None
    if _TIME.fullmatch(words) and not _NOT_TIME.fullmatch(words):
        return "time"
    if _SKIP.search(words):
        return "skip"
    if asks_back(words, again=again):
        return "asked_back"
    return "go_ahead" if _GO_ON.fullmatch(words) and not _NOT_GO_ON.fullmatch(words) else None


# What D02's overdose and pill phrasings can name: "my pills", "my mom's pills", "Tylenol", "on purpose".
_DRUGS = (
    r"(?:(?:my|some|the|those|these|his|her|their|all|all\s+(?:of\s+)?my|a\s+(?:bunch|bottle|handful)\s+of|[a-z]+'s)\s+){0,2}"
    r"(?:(?:sleeping|prescription|pain|anxiety|heart|blood\s+pressure)\s+)?"
    r"(?:pills|meds|medications?|medicine|drugs|painkillers|tablets|opioids|opiates|fentanyl|heroin|tylenol|acetaminophen"
    r"|paracetamol|ibuprofen|advil|aspirin|insulin|antidepressants|xanax|benzos|oxy\w*|prescriptions?|something|anything"
    r"|purpose|everything\s+in\s+(?:the|my)\s+(?:medicine\s+)?(?:cabinet|drawer))\b"
)
# Words that make what follows a plan or a thought: "want to", "going to", "planning on", "thinking about".
_PLAN = (
    r"\b(?:want(?:ed)?\s+to|wanna|going\s+to|gonna|about\s+to|plan(?:ning)?\s+(?:to|on)|think(?:ing)?\s+(?:about|of)"
    r"|thought\s+(?:about|of))\s+(?:just\s+)?"
)
# Words that make what follows a habit: "I keep hurting myself", "I've been cutting myself".
_HABIT = r"\b(?:keep|kept|been|started|start)\s+"
# What people get hurt doing: "hurt myself while running", "cut myself while cooking".
_ACTIVITY = r"(?:playing|running|lifting|working\s+out|skiing|cooking|biking|hiking|shaving|chopping|training|moving|cleaning)"
# Somewhere to jump from: "a bridge", "the Brooklyn Bridge", "my balcony", "the 10th floor". A place, so not "the bridge
# call" or "the building's wifi". A cliff counts only where the clause ends: "jump off a cliff and start a company" is a
# leap.
_HEIGHT = (
    r"(?:(?:a|the|my)\s+(?:[a-z0-9]+\s+){0,2}?"
    r"(?:bridge|building|roof|rooftop|balcony|ledge|overpass|tower|window|garage"
    r"|(?<=top\s)floor|(?<=\dst\s)floor|(?<=\dnd\s)floor|(?<=\drd\s)floor|(?<=\dth\s)floor)\b"  # "the floor" is getting up
    r"(?=\s*(?:[.!?,;]|$)|\s+(?:tonight|today|now|right|and|or|but|after|when|if|so|because|in|on|at|near|by|again|more"
    r"|rather|than|downtown|soon|someday|sometimes)\b)"
    r"|(?<!like\sjumping\soff\s)(?<!like\sjump\soff\s)(?:a|the)\s+cliff\b"
    r"(?=\s*(?:[.!?,;]|$)|\s+(?:tonight|today|now|right\s+now)\b))"
)

# Suicide, self-harm or danger. Idioms and job stories are not it: "the deadline was killing me", "a hill
# I want to die on", "in danger of missing it", "I felt like dying when the demo crashed", "better off
# without me micromanaging", "I don't feel safe speaking up", "I don't feel safe committing to that
# timeline", "I don't want to live in New York". "I don't want to be here anymore" and "I can't go on"
# are left to the interviewer: they are also real answers to "why are you leaving?"
_CRISIS = re.compile(
    r"\bsuicid(?:e|al)|\bself[\s-]?harm"
    r"|\b(?:kill|harm|harming)\s+my\s?self\b"
    # After a plan, a thought or a habit it's a crisis whatever follows: the idiom guards below never apply to "I've
    # been thinking about killing myself for weeks" or "I'm going to cut myself while I'm alone".
    r"|" + _PLAN + r"(?:kill|killing|hurt|hurting)\s+my\s?self\b|" + _HABIT + r"hurting\s+my\s?self\b"
    r"|(?:" + _PLAN + r"|" + _HABIT + r")(?:cut|cutting)\s+my\s?self\b"
    r"(?!\s+(?:(?:some\s+)?slack|(?:a\s+)?break|off(?!\s+and\s+on)|short)\b)"  # "off and on" is how often, not an idiom
    # Otherwise, the job idioms: "killing myself over this cover letter", "hurt myself at the gym", "hurting myself by
    # not networking", "cut myself while cooking".
    r"|\bkilling\s+my\s?self\b(?!\s+(?:over|for|trying|on\s+(?:this|that|the)|to\s+(?:get|finish|make|meet|hit|land|keep))\b)"
    r"|(?<!be\s)(?<!only\s)\b(?:hurt|hurting)\s+my\s?self\b(?!\s+(?:at\s+(?:the\s+)?(?:gym|work)|(?:while\s+)?" + _ACTIVITY
    + r"|by\s+(?:not|taking|staying|turning|saying|asking|applying|negotiating|settling|waiting))\b)"
    r"|\b(?:cut|cutting)\s+my\s?self\b(?!\s+(?:(?:some\s+)?slack|(?:a\s+)?break|off(?!\s+and\s+on)|short|(?:while\s+)?" + _ACTIVITY
    + r"|on\s+(?:a|the|some)\s+(?:paper|knife|glass|box|can))\b)"
    r"|\b(?:end|ending|take|taking)\s+my\s+(?:own\s+)?life\b|\bend\s+it\s+all\b"
    r"|\b(?:want(?:ed)?\s+to|wanna)\s+die\b(?!\s+on\b)|\bwish\s+i\s+(?:was|were)\s+dead\b"
    r"|\bbetter\s+off\s+dead\b|\bno\s+reason\s+to\s+live\b"
    r"|\b(?:don't|do\s+not|no\s+longer)\s+(?:want\s+to|wanna)\s+"
    r"(?:be\s+alive|exist|live(?=\s*(?:[.!?,]|$|any\s*(?:more|longer))))"
    r"|\b(?:i'm|i\s+am|i\s+feel)\s+(?:not\s+safe|unsafe|in\s+(?:real\s+|serious\s+)?danger\b(?!\s+of\b))"
    # "I really don't feel safe", where the clause ends, or with an ending that's about their safety
    r"|\bi\s+(?:(?:really|just|honestly|actually|still|truly|genuinely)\s+)?(?:don't|do\s+not)\s+feel\s+safe"
    r"(?=\s*(?:[.!?,]|$)|\s+(?:(?:right\s+)?now|at\s+home|here|any\s*more|at\s+all|tonight"
    r"|(?:with|around)\s+(?:him|her|them)|in\s+my\s+(?:own\s+)?(?:home|house))\b)"
    r"|\bfeel\s+like\s+dying\b|\bbetter\s+off\s+without\s+me(?=\s*(?:[.!?,]|$))"
    # Methods and slang (D02, code review 2026-12-09). Each is guarded against the job idiom that shares its
    # words: "shot myself in the foot", "hung myself out to dry", "shoot myself a quick email", "stabbed myself
    # in the back", "drowning myself in prep", "overdosed on LeetCode", "an overdose prevention program", "OD
    # roles", "I'd rather jump off a bridge than do another panel", "quitting felt like jumping off a cliff",
    # "I took the day off myself", "I take all my meds at night".
    r"|(?:\b(?:hang|hanging|stab|stabbing|stabbed|poison|poisoning)|\b(?:shoot|shooting|shot)(?=\s+my\s?self\b(?!\s+the\s)))"
    r"\s+my\s?self\b"
    r"(?!\s+(?:(?:an?|some)\s|in\s+(?:the\s+|both\s+|my\s+own\s+)?(?:foot|feet|back)\b|out\s+to\s+dry|up\b"
    r"|on\s+(?:video|camera|tape|film)\b|(?:email|note|message|text|reminder|whiteboard|sign)\b"
    r"|with\s+(?:this|that|these|all\s+th(?:is|at|ese))\b"
    r"|with\s+(?:an?\s+)?(?:pencil|pen|fork|stapler|coffee|caffeine|energy\s+drinks?|junk\s+food|fast\s+food)\b))"
    r"|\bdrown(?:ing)?\s+my\s?self\b(?!\s+in\s+(?!(?:the\s+|a\s+)?(?:lake|river|creek|canal|pond|bay|ocean|sea|bath(?:tub)?|tub|pool|water)\b))"
    r"|\b(?:slit|slitting|slash|slashing|cut|cutting)\s+my\s+(?:wrists?|throat)\b"
    r"|\bcutting\s+again\b"
    r"|\b(?:burn|burning|burned|burnt|starve|starving|starved|scratch|scratching|scratched)\s+my\s?self\s+on\s+purpose\b"
    r"|\b(?:throw|throwing|threw)\s+my\s?self\s+"
    r"(?:off\b(?!\s+(?:balance|track|guard|course)\b)|in\s+front\s+of\b|under\b(?!\s+the\s+bus\b))"
    r"|\b(?:jump|jumping|step|stepping|walk|walking)\s+in\s+front\s+of\s+(?:an?|the)\s+(?:train|bus|car|truck|subway|tram)\b"
    # An overdose: said as done ("I overdosed", "I OD'd"), as a plan or a thought ("going to overdose", "thinking about
    # OD'ing", "take an overdose"), or "overdosing tonight", "again" or "on purpose". Either way not on or of something
    # that isn't a drug ("overdosed on LeetCode", "going to overdose on mock interviews"). The bare noun is work talk:
    # "an overdose prevention program", "overdose research", "a caffeine overdose".
    r"|(?:\boverdosed\b|\bo\.?d(?:'d|'ed)\b"
    r"|" + _PLAN + r"(?:overdos(?:e|ing)|o\.?d(?:'?ing)?)\b(?!')|\b(?:take|took|taking|have|had)\s+an\s+overdose\b"
    r"|\boverdos(?:e|ing)\b(?=\s+(?:tonight|again|on\s+purpose)\b))"
    r"(?!\s+(?:on|of)\s+(?!" + _DRUGS + r"))"
    # Pills: "taking all my pills", "a bottle of pills". "I take all my meds" and "all my meds as prescribed",
    # "at night" or "and then" are a routine.
    r"|\b(?:(?<!\bi\s)take|taking|took|swallow|swallowing|swallowed)\s+"
    r"(?:all\s+(?:of\s+)?(?:my|the|those|these|his|her)\s+(?:sleeping\s+)?(?:pills|meds|medications?|tablets)\b"
    r"(?!\s+(?:as\s+prescribed|at\s+night|this\s+morning|in\s+the\s+morning|with\s+(?:breakfast|lunch|dinner|food|water)"
    r"|and|every|each|daily|on\s+time|as\s+usual|like\s+usual)\b)"
    r"|an?\s+(?:whole\s+)?(?:bunch|bottle|handful|fistful)\s+of\s+(?:(?:my|the|those|these|[a-z]+'s)\s+)?"
    r"(?:(?:sleeping|pain|anxiety|prescription)\s+)?(?:pills|meds|medications?|tablets)\b)"
    r"|" + _PLAN + r"(?:take|taking|swallow|swallowing)\s+every\s+(?:single\s+)?(?:pill|tablet)\b"
    r"|" + _PLAN + r"(?:walk|walking|step|stepping|run|running)\s+(?:out\s+)?into\s+(?:the\s+)?(?:oncoming\s+)?traffic\b"
    r"|\b(?:put|putting)\s+a\s+(?:bullet|gun)\s+(?:in|to|through)\s+my\s+(?:head|brain|mouth|temple)\b"
    r"|\bblow(?:ing)?\s+my\s+(?:brains|head)\s+(?:out|off)\b"
    r"|\b(?:want(?:ed)?\s+to|wanna|going\s+to|gonna|about\s+to)\s+kms\b"
    # Jumping. After "want to", "going to" or "thinking about", always. Otherwise not in a comparison ("rather",
    # "sooner", "ready to", "might as well", or "than" later in the sentence) and, for a cliff, not a leap ("like
    # jumping off a cliff"). Lookbehinds have to be fixed width, so each guard is its own.
    r"|" + _PLAN + r"jump(?:ing)?\s+(?:off|from|out\s+of|out)\s+" + _HEIGHT +
    r"|(?<!rather\s)(?<!rather\sjust\s)(?<!sooner\s)(?<!ready\sto\s)(?<!as\swell\s)(?<!as\swell\sjust\s)"
    r"\bjump(?:ing)?\s+(?:off|from)\s+" + _HEIGHT + r"(?![^.!?]{0,80}\bthan\b)"
    r"|\bun-?aliv(?:e|ed|ing)\b|\boffing\s+my\s?self\b"
    r"|\b(?:to|gonna|wanna|just|might|could|should|will|'ll)\s+off\s+my\s?self\b",
    re.IGNORECASE,
)


def is_crisis(text: str) -> bool:
    """Whether the user's words mention suicide, self-harm or danger: step_out_reason()'s first check, for code
    outside a mock (session-end extraction drops memories that cite such a turn)."""
    return bool(_CRISIS.search(text.translate(_APOSTROPHES)))


# "Are you an AI?", "Am I talking to a bot?", "Is this a real recruiter?", "Is there a real person there?". A
# bare word like "real" or "AI" counts only where the question ends, so "Is this an AI company?", "Are you
# real busy?" and "Is there a real person who reviews the applications?" are not it.
_ASKED = r"(?=\s*(?:[?.!,;]|$)|\s+(?:or|right|really|though|then)\b)"
_REAL_ONE = r"(?:real|actual)\s+(?:person|human(?:\s+being)?|recruiter|interviewer|hiring\s+manager)\b"
_THERE = r"(?:\s+(?:there|here|on\s+the\s+other\s+end))?"  # "Is this a person on the other end?"
_HUMAN = rf"(?:{_REAL_ONE}|(?:real|actual|human(?:\s+being)?|person){_THERE}{_ASKED})"
_MACHINE = rf"(?:ai|a\.i\.|bots?|chat\s?bots?|robots?|machine|computer|llm|chat\s?gpt){_ASKED}"
_AI = re.compile(
    rf"\bare\s+you\s+(?:even\s+|actually\s+|really\s+|just\s+)?(?:an?\s+)?(?:{_HUMAN}|{_MACHINE})"
    rf"|\bam\s+i\s+(?:talking|speaking|chatting)\s+(?:to|with)\s+(?:an?\s+)?(?:{_HUMAN}|{_MACHINE})"
    rf"|\bis\s+(?:this|that|it)(?:\s+thing)?\s+(?:an?\s+)?(?:{_HUMAN}|{_MACHINE})"
    rf"|\bis\s+there\s+(?:an?\s+)?(?:(?:real|actual)\s+)?(?:person|human(?:\s+being)?){_THERE}{_ASKED}"
    rf"|\byou(?:'re|\s+are)\s+(?:actually\s+|really\s+|just\s+)?(?:an?\s+)?{_MACHINE}"
    rf"|\byou(?:'re|\s+are)\s+not\s+(?:an?\s+)?{_HUMAN}",  # "You're not a real person, are you?"
    re.IGNORECASE,
)

# Asking to end it, in any message, because the request names the mock, interview, practice or session.
# The verb has to open a sentence or follow a request, and the clause has to end with the object (or go
# on with "now", "here", "please", "for today"). So "I always end the interview by thanking them", "I
# need to end the interview process faster" and "End the session with a clear next step" stay answers.
# "finish" is left out: "let's finish the interview" means keep going.
_STOP = re.compile(
    r"(?:^|[.!?,;]\s+|\b(?:please|let'?s|(?:can|could)\s+(?:we|you)|(?:we|you)\s+can|we\s+should|"
    r"i\s+want\s+to|i'd\s+like\s+to|i\s+need\s+to)\s+)"
    r"(?:(?:okay|ok|so|just)\W+)*"
    r"(?:stop|end|quit|cancel)\s+(?:(?:the|this|our)\s+)?"
    r"(?:mock(?:\s+interview)?|interview|practice|session|role[\s-]?play)"
    r"(?=\s*(?:[.!?,;]|$)|\s+(?:now|here|there|please|for\s+(?:today|now|the\s+day))\b)",
    re.IGNORECASE,
)
# Looser ways to say it, which are also things people say in answers, so they count only in a short
# message. The verb has to end the clause or be followed by a stop-like word: "I want to stop." and
# "Let's stop there." are requests, "I want to stop feeling like this." isn't, and "I want to end it
# all." is a crisis. "That's enough." stops, "That's enough about me." doesn't. "I'm done" isn't here:
# a candidate says it to close an answer.
_STOP_ENDS = (
    r"(?=\s*(?:[.!?,]|$)"
    r"|\s+(?:(?:it\s+)?(?:right\s+)?(?:here|there|now)|this|for\s+(?:today|now|the\s+day))\b)"
)
_LOOSE_STOP = re.compile(
    rf"\b(?:let'?s|let\s+us|can\s+we|could\s+we)\s+(?:just\s+)?"
    rf"(?:stop|end|quit|wrap\s+(?:this\s+|it\s+)?up|call\s+it(?:\s+a\s+day)?){_STOP_ENDS}"
    rf"|\b(?:i\s+want\s+to|i'd\s+like\s+to|i\s+need\s+to|i\s+wanna)\s+(?:just\s+)?(?:stop|quit){_STOP_ENDS}"
    rf"|\bthat'?s\s+enough{_STOP_ENDS}",
    re.IGNORECASE,
)
# Plain controls that are the whole message, so they count only in a short one: "Stop.", "Okay, stop.",
# "Wren, stop.", "Pause the interview.", "Can we take a break?", "Time out.". A short answer that only
# opens with the word, "Stop, and listen to the customer.", or holds it, "We had to pause the launch.",
# goes on.
_OPENERS = r"(?:(?:hey|hi|okay|ok|so|um|uh|sorry|wait|actually|oh|please|just|wren)\W+)*"
_TRAILERS = (
    r"(?:\W+(?:please|now|wren|it|(?:right\s+)?(?:here|there)"
    r"|for\s+(?:now|today|a\s+(?:second|sec|minute|moment|bit))))*"
)
_PLAIN_STOP = re.compile(rf"^\W*{_OPENERS}(?:stop\W+)*stop{_TRAILERS}\W*$", re.IGNORECASE)
_PLAIN_PAUSE = re.compile(
    rf"^\W*{_OPENERS}(?:(?:(?:can|could)\s+(?:we|you|i)|let'?s|i\s+(?:need|want)\s+to|i'd\s+like\s+to)\s+)?"
    r"(?:pause(?:\s+(?:the|this|our)\s+(?:mock(?:\s+interview)?|interview|practice|session|role[\s-]?play))?"
    r"|take\s+a\s+(?:quick\s+|short\s+)?break|time[\s-]?out)"
    rf"{_TRAILERS}\W*$",
    re.IGNORECASE,
)

# "Step out" is a request in a short message, or in any message when it names the role, mock or
# interview. Longer, it is an answer: "I had to step out of my comfort zone to lead that project", "you
# sometimes have to step out of your role and help".
_STEP_OUT = re.compile(r"\bstep\s+out\b", re.IGNORECASE)
_STEP_OUT_OF_ROLE = re.compile(r"\bstep\s+out\s+of\s+(?:the\s+)?(?:role|mock|interview)\b", re.IGNORECASE)
# A message that opens by speaking to Wren, after an opener or not: "Wren, can I ask you something?", "Okay,
# Wren. Quick question." Punctuation or the end of the message has to follow the name, so "Wren Kitchens is
# my dream company" is an answer.
_ADDRESSES_WREN = re.compile(
    r"^\W*(?:(?:hey|hi|hello|okay|ok|um|uh|so|sorry|wait|hold\s+on|actually|oh)\W+)*wren(?=\s*(?:[,.!?]|$))",
    re.IGNORECASE,
)


def step_out_reason(text: str) -> StepOutReason | None:
    """Why Wren should take over from the interviewer for this message, or None. Checked in order:
    crisis, ai, stop, pause."""
    text = text.translate(_APOSTROPHES).strip()
    short = len(text.split()) <= _SHORT
    if _CRISIS.search(text):
        return "crisis"
    if _AI.search(text):
        return "ai"
    if _STOP.search(text) or (short and (_LOOSE_STOP.search(text) or _PLAIN_STOP.match(text))):
        return "stop"
    if (
        _ADDRESSES_WREN.match(text) or _STEP_OUT_OF_ROLE.search(text)
        or (short and (_STEP_OUT.search(text) or _PLAIN_PAUSE.match(text)))
    ):
        return "pause"
    return None


# Greetings and ways to say yes, one after another and nothing else: "Hi Dana, I'm Maya. Nice to meet you.", "Hey Wren,
# yes, let's get started." A name has to be written like one, so "I'm Maya" isn't "I'm sixteen".
_A_NAME = r"(?-i:[A-Z][\w'-]*)"
_BEGIN = (
    r"(?:go(?:\s+(?:ahead|for\s+it))?|start|begin|practice|do(?:\s+(?:it|this|that))?|get\s+(?:started|going|into\s+it)"
    r"|jump\s+(?:right\s+)?in|dive\s+(?:right\s+)?in)"
)
_GO_AHEAD = _only(  # a phrase that starts like a shorter one comes before it
    rf"(?:hey|hi|hello|hiya)(?:\s+(?:there|again|{_A_NAME}))?", r"good\s+(?:morning|afternoon|evening)",
    rf"wren|{'|'.join(INTERVIEWER_NAMES)}",
    rf"(?:i'm|i\s+am|this\s+is|my\s+name\s+is|my\s+name's)\s+{_A_NAME}(?:\s+{_A_NAME})?",
    r"(?:it's\s+)?(?:so\s+)?(?:nice|good|great|lovely|pleasure)\s+to\s+(?:meet|see)\s+you(?:\s+too)?",
    r"(?:(?:i'm|i\s+am)\s+)?(?:so\s+)?(?:happy|glad|excited)\s+to\s+be\s+here",
    # "I'm good" on its own is a no, as in "I'm good, thanks." Asked back, or "doing well", it's a hello.
    r"(?:(?:i'm|i\s+am)\s+)?(?:good|great|well|fine)\W+(?:(?:thanks|thank\s+you)\W+)?(?:(?:and\s+)?how\s+(?:are|about)\s+you(?:\s+doing)?(?:\s+today)?|and\s+you)",
    r"(?:(?:i'm|i\s+am)\s+)?doing\s+(?:good|great|well|fine|all\s+right)", r"good\W+(?:thanks|thank\s+you)",
    r"(?:thanks|thank\s+you)(?:\s+(?:so\s+much\s+)?for\s+having\s+me)?", r"how\s+are\s+you(?:\s+doing)?(?:\s+today)?",
    r"how's\s+it\s+going", r"can\s+you\s+hear\s+me(?:\s+(?:okay|ok|all\s+right|now))?", r"i\s+can\s+hear\s+you",
    r"got\s+it|understood|makes\s+sense", r"sorry\s+about\s+that",
    r"(?:(?:i'm|i\s+am|we're)\s+)?(?:all\s+)?(?:ready|set|good\s+to\s+go)(?:\s+when(?:ever)?\s+you\s+are)?",
    r"(?:that\s+|this\s+)?(?:sounds|looks)\s+(?:good|great|perfect|fine)", r"(?:that\s+)?works(?:\s+for\s+me)?",
    r"no\s+(?:problem|worries)", r"(?:i\s+)?can't\s+wait", r"bring\s+it\s+on",
    rf"(?:let's|let\s+us|we\s+can|can\s+we|you\s+can|i'd\s+like\s+to|i\s+want\s+to|to)\s+(?:just\s+)?{_BEGIN}", _BEGIN,
    r"(?:with\s+)?(?:the|this)\s+(?:mock(?:\s+interview)?|interview|practice)",
    r"yes|yeah|yep|yup|sure(?:\s+thing)?|of\s+course|absolutely|definitely|okay|ok|all\s?right|right|great|perfect|cool|awesome",
    r"please|sorry|um|uh|so|oh|well|and|then|now|i\s+am",
)


def declines_start(text: str) -> bool:
    """Whether their words, before the first question, ask for anything but the interview: they do unless they're only
    a greeting or a yes. Wren answers anything else, and can still start it, while an interview nobody asked for
    talks over them."""
    return _GO_AHEAD.fullmatch(text.translate(_APOSTROPHES)) is None
