"""A live conversation: who it's with, what was said, and what loads once per session.

The voice socket, POST /turn and evals all hold one of these. Wren's turns carry only
the words the user heard, so after an interruption the next prompt shows where Wren was
cut off. A turn can belong to a mock interview, and Wren's turns can be spoken in role as
the interviewer. Both are saved with the turn, so a resumed session still knows which
lines were role-play. The registry keeps conversations alive briefly between reconnects,
which also lets a session resume when memory (the database) is off.
"""

import asyncio
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, NamedTuple
from uuid import UUID

from app.memory.types import FeedbackNote, Job, PipelineEntry, Profile, SearchHit
from app.mock import Mock
from app.voice.vad import RoomTalk


@dataclass(frozen=True)
class Background:
    profile: Profile | None = None
    pipeline: tuple[PipelineEntry, ...] = ()  # current rows dated today through pipeline_days ahead
    last_session_at: datetime | None = None
    # Only the opener (opener.py) reads these. Later turns never see them.
    recent: tuple[PipelineEntry, ...] = ()  # current rows dated pipeline_days back through today
    feedback: tuple[FeedbackNote, ...] = ()  # the latest current feedback memories, newest first
    last_summary: str | None = None  # the previous session's summary, once the summary job writes one
    followups: tuple[PipelineEntry, ...] = ()  # current rows compaction marked due: passed, not talked about since
    # Only starting a mock reads these (mock.resolve_target). Wren's prompt never sees them.
    jobs: tuple[Job, ...] = ()  # saved on the Practice page, newest first, without their descriptions
    interviews: tuple[PipelineEntry, ...] = ()  # every current row that's still upcoming (mock.upcoming)


@dataclass
class HistoryTurn:
    id: str
    speaker: Literal["user", "wren"]
    text: str
    interrupted: bool = False
    mock: int | None = None  # the id of the mock interview it belongs to
    in_role: bool = False  # Wren said it as the interviewer
    q: int | None = None  # which planned question it asked, counting from 1 (Mock.line)
    asked: str | None = None  # the interviewer's follow-up, whole, when they cut in before hearing all of it

    def record(self) -> dict:
        """The transcript entry: {id, speaker, text}, the shape extraction reads, plus
        interrupted, mock (the id), as ("interviewer"), q and asked when they're set."""
        record = {"id": self.id, "speaker": self.speaker, "text": self.text}
        if self.interrupted:
            record["interrupted"] = True
        if self.mock is not None:
            record["mock"] = self.mock
        if self.in_role:
            record["as"] = "interviewer"
        if self.q is not None:
            record["q"] = self.q
        if self.asked is not None:
            record["asked"] = self.asked
        return record


@dataclass(frozen=True)
class Retrieved:
    hits: list[SearchHit]
    ms: float
    fallback: str | None = None  # why the raw message was searched, when the rewrite failed


@dataclass
class Conversation:
    session_id: str
    user_id: UUID
    mode: str  # "checkin" or "mock"
    tz: str  # IANA zone for time of day and pipeline dates
    background: Background = field(default_factory=Background)
    turns: list[HistoryTurn] = field(default_factory=list)
    mock: Mock | None = None  # the mock in progress, or the session's last one
    job: str | None = None  # what the page opened this session to practice: a saved job's id, or mock.GENERAL
    start: bool = False  # that mock still has to open, unless one has begun (turn._turn)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # one turn at a time, socket or HTTP
    last_active: float = field(default_factory=time.monotonic)
    room: RoomTalk = field(default_factory=RoomTalk)  # how loud the room's talkers get: kept across reconnects
    # False when it began with memory off: its session has no row yet, so nothing can be saved to it (live.adopt)
    has_row: bool = True
    sockets: int = 0  # voice sockets attached right now. Session-end extraction waits until there are none
    ended: bool = False  # the page sent "end": extract it as soon as no socket is attached
    # The owner's mic, as the voice socket last knew it: True on, False muted, None with no socket (POST /turn).
    # Wren's prompt says it, so Wren knows whether it can hear them (turn._heard).
    mic_on: bool | None = None

    @property
    def turn_mode(self) -> str:
        """The mode this turn runs in: "mock" while the interviewer has the floor, else the session's."""
        return "mock" if self.mock is not None and self.mock.on else self.mode

    @property
    def row_mode(self) -> str:
        """The mode its saved session gets: a session opened to practice is a mock. mode itself stays as the page
        sent it, so Wren waits as it does in a check-in once it has stepped out."""
        return "mock" if self.job is not None else self.mode

    def take_job(self, job: str | None) -> None:
        """What the page opened this session to practice. Every hello and POST /turn names it, and only the first
        opens its mock, with nothing said yet: an interview that's under way, that they put off, or that a crisis
        stopped never starts itself again. After a server restart the session still learns which job it's for."""
        if job is not None and self.job is None:
            self.job, self.start = job, not self.turns

    def reopen(self) -> None:
        """A voice socket is about to say the opening, and holds the lock. A hand-off nobody heard goes, so the mock
        opens from the top."""
        if self.start and not self.turns:
            self.mock = None

    def detach(self) -> None:
        """A socket let go. Quiet counts from now, not from the last turn: someone who listened for ten minutes
        and then lost the connection can still come back within extract_after_s and pick up where they were."""
        self.sockets -= 1
        self.last_active = time.monotonic()

    def next_turn_id(self) -> str:
        return f"{self.session_id}:t{len(self.turns) + 1:02d}"

    def next_mock_id(self) -> int:
        """One past the highest mock id in the turns or in the mock in progress."""
        ids = [turn.mock for turn in self.turns if turn.mock is not None]
        if self.mock is not None:
            ids.append(self.mock.id)
        return max(ids, default=0) + 1

    def add(
        self, speaker: Literal["user", "wren"], text: str, interrupted: bool = False, *,
        mock: int | None = None, in_role: bool = False, q: int | None = None, asked: str | None = None,
    ) -> HistoryTurn:
        turn = HistoryTurn(self.next_turn_id(), speaker, text, interrupted, mock=mock, in_role=in_role, q=q, asked=asked)
        self.turns.append(turn)
        self.last_active = time.monotonic()
        return turn


class Run(NamedTuple):
    """Words one speaker said in a row: the interviewer of the mock with this id, or Wren when it's None. q is
    the planned question they asked, if they asked one."""

    text: str
    mock: int | None
    q: int | None = None


def reply_runs(parts: Iterable[Run]) -> list[Run]:
    """Join consecutive parts that share a mock id, with spaces. A reply that changes speaker saves as one
    turn per run, and a run keeps the last question asked in it."""
    runs: list[Run] = []
    for part in parts:
        if runs and runs[-1].mock == part.mock:
            last = runs[-1]
            runs[-1] = Run(f"{last.text} {part.text}", part.mock, part.q if part.q is not None else last.q)
        else:
            runs.append(part)
    return runs


class ConversationRegistry:
    def __init__(self):
        self._conversations: dict[str, Conversation] = {}

    def get(self, session_id: str) -> Conversation | None:
        return self._conversations.get(session_id)

    def put(self, convo: Conversation) -> None:
        self._conversations[convo.session_id] = convo

    def ended_for(self, user_id: UUID) -> bool:
        """Whether this user has a talk the page ended that's still here, waiting for extraction to take it."""
        return any(c.user_id == user_id and c.ended and c.has_row for c in self._conversations.values())

    def take_over(self, now: float, after_s: float, off_after_s: float) -> list[Conversation]:
        """Remove and return the conversations that are over, for session-end extraction: no socket attached, no
        turn running, and the page ended it or it has been quiet for after_s. One that began with memory off has
        no row to extract, so it's dropped without being returned once it has been quiet for off_after_s. Nothing
        with a socket attached, or mid-turn, is ever removed."""
        taken = []
        for session_id, convo in list(self._conversations.items()):
            if convo.sockets > 0 or convo.lock.locked():
                continue
            quiet = now - convo.last_active
            if not convo.has_row:
                if quiet >= off_after_s:
                    del self._conversations[session_id]
            elif convo.ended or quiet >= after_s:
                del self._conversations[session_id]
                taken.append(convo)
        return taken
