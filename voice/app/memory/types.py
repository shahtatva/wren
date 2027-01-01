"""Plain data types shared by extraction, storage and retrieval."""

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Literal

Speaker = Literal["user", "wren"]
MEMORY_KINDS = ("story", "feedback", "episode", "vibe")
InterviewType = Literal["recruiter_screen", "hiring_manager", "final_round"]


@dataclass(frozen=True)
class Turn:
    id: str
    speaker: Speaker
    text: str


@dataclass(frozen=True)
class Session:
    id: str  # external id, e.g. "maya-s03" in evals
    started_at: datetime
    mode: str  # "checkin" or "mock"
    turns: tuple[Turn, ...]


@dataclass(frozen=True)
class ExtractedMemory:
    kind: str
    text: str
    entities: tuple[str, ...]
    importance: int
    source_turns: tuple[str, ...]


@dataclass(frozen=True)
class PipelineItem:
    """Where one application stands. Dates and times are local to the user's time zone."""

    company: str
    role: str
    stage: str
    next_date: str  # YYYY-MM-DD, or "" when nothing is scheduled
    next_time: str  # HH:MM, or ""
    notes: str
    source_turns: tuple[str, ...]
    replaces: str | None  # reference of the item this supersedes, e.g. "P2", as listed in the prompt


@dataclass(frozen=True)
class Extraction:
    memories: list[ExtractedMemory]
    pipeline: list[PipelineItem]


@dataclass(frozen=True)
class Profile:
    display_name: str | None
    summary: str
    target_roles: tuple[str, ...]
    timezone: str


@dataclass(frozen=True)
class PipelineEntry:
    """A current pipeline row, as /turn shows it. Dates and times are local to the user."""

    company: str
    role: str | None
    stage: str
    next_date: date | None
    next_time: time | None
    notes: str | None
    id: str | None = None  # the row's id, so the opener can mark the one it asked about
    followup: str | None = None  # None, "due" (compaction found it passed, untalked of) or "asked" (the opener did)


@dataclass(frozen=True)
class Question:
    """A planned interview question, asked word for word. shows is what a complete answer has in it."""

    text: str
    shows: str


@dataclass(frozen=True)
class JobFields:
    """What someone fills in on the Practice page. description is the post as they pasted it."""

    company: str
    role: str
    interview_type: InterviewType
    description: str


@dataclass(frozen=True)
class Plan:
    """What planning made of a description (app/plan.py)."""

    summary: str | None
    questions: tuple[Question, ...]


@dataclass(frozen=True)
class Job:
    """A saved job. With no questions, it was never planned, and its mock asks the standard ones."""

    id: str
    fields: JobFields
    summary: str | None
    questions: tuple[Question, ...]


@dataclass(frozen=True)
class Practice:
    """What the Practice page lists: the saved jobs, newest first, and every interview still ahead, soonest first."""

    jobs: tuple[Job, ...]
    interviews: tuple[PipelineEntry, ...]


@dataclass(frozen=True)
class FeedbackNote:
    """A current feedback memory, for the opener. at is when its session started, or when the memory
    was saved if that session is gone."""

    text: str
    at: datetime


@dataclass(frozen=True)
class MemoryRow:
    """A current memory, as compaction reads it. said_at is when its session started, or when it was saved if that
    session is gone. last_used_at is the last time a reply had it in its context (types.Used)."""

    id: str
    kind: str
    text: str
    entities: tuple[str, ...]
    importance: int
    source_turns: tuple[str, ...]
    source_session: str | None
    said_at: datetime
    created_at: datetime
    last_used_at: datetime | None
    replaced: bool = False  # older versions lead to it through superseded_by: a merge, or a superseded fact


@dataclass(frozen=True)
class Used:
    """What a saved turn used: the memories retrieval put in its context, and the pipeline row its opener asked
    about. Saving the turn stamps them (last_used_at, and followup = 'asked'), so compaction can tell what's unused."""

    memories: tuple[str, ...] = ()
    asked: str | None = None


@dataclass(frozen=True)
class SearchHit:
    id: str
    kind: str
    text: str
    source_turns: tuple[str, ...]
    score: float


@dataclass(frozen=True)
class Source:
    """Where a remembered item came from: its session's mode and start. When that session is gone,
    mode is None and at is when the item was saved."""

    mode: str | None
    at: datetime


@dataclass(frozen=True)
class KnownMemory:
    """A current memory, as the "What Wren knows" page shows it."""

    id: str
    kind: str
    text: str
    source: Source


@dataclass(frozen=True)
class InterviewFields:
    """What the owner can correct on a pipeline row. Dates and times are local to the user."""

    company: str
    role: str | None
    stage: str
    next_date: date | None
    next_time: time | None
    notes: str | None


@dataclass(frozen=True)
class KnownInterview:
    """A current pipeline row, with the date and time of each version it replaced, newest first."""

    id: str
    fields: InterviewFields
    source: Source
    moved_from: tuple[tuple[date | None, time | None], ...]


@dataclass(frozen=True)
class Knows:
    """Everything the "What Wren knows" page shows. timezone is the profile's, or UTC with no profile."""

    timezone: str
    profile: Profile | None
    pipeline: tuple[KnownInterview, ...]
    memories: tuple[KnownMemory, ...]  # current only, newest first
    saving: bool = False  # a talk that ended moments ago is still being extracted: the page says so and reads again
