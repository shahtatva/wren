"""Session-end extraction: after each live session, its memories, pipeline rows and a one-sentence summary.

Design: docs/superpowers/specs/2026-11-16-session-end-extraction-design.md.

What the model reads matches what E1 measured. Live turn ids are "<session uuid>:t05", and the model sees
"<first 8 hex of the uuid>:t05" (the eval's "maya-s03:t07" shape). The full ids are mapped back before
anything is written, so a long id copied wrong can't silently drop a memory. A session with any mock turn is
extracted as a mock, since live mocks start inside check-ins and the prompt's role-play line depends on the
mode. Memories that cite a user turn the crisis check flags are dropped (pipeline items stay: they hold dates
and stages, not words about how someone is), and that session gets no summary.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Protocol
from uuid import UUID

import psycopg

from app import mock
from app.config import Settings
from app.conversation import ConversationRegistry
from app.memory import extract, store, summary
from app.memory.embed import embed_texts
from app.memory.extract import pipeline_ref
from app.memory.llm import is_rate_limited
from app.memory.store import ExtractionWrite, SavedSession, WaitingSession
from app.memory.types import ExtractedMemory, Extraction, PipelineItem, Session, Turn
from app.voice.tuning import Tuning

logger = logging.getLogger(__name__)

LABEL_CHARS = 8  # the session label the model sees: the uuid's first 8 hex characters
SPEAKERS = ("user", "wren")
EXTRACT_TRIES = 2  # a session that fails twice is set aside until the next restart
REFUSALS = 3  # a session whose write is refused this often (it keeps moving: live on another server) is set aside
STATEMENT_TIMEOUT_MS = 30_000  # the job's own connection: nothing it runs comes near this


def _in_a_mock(record: dict) -> bool:
    # The transcript is jsonb, so only a whole number is a mock id, and a bool isn't one.
    saved = record.get("mock")
    return isinstance(saved, int) and not isinstance(saved, bool)


def session_mode(mode: str, transcript: list[dict]) -> str:
    """"mock" when any turn belongs to a mock, else the mode the session was saved with."""
    return "mock" if any(_in_a_mock(r) for r in transcript) else mode


def extraction_session(
    session_id: UUID, mode: str, started_at: datetime, transcript: list[dict]
) -> tuple[Session, dict[str, str]]:
    """The session as extract() reads it, with eval-shaped turn ids, and a map from each short id to the saved
    one. Records that aren't a user or Wren turn are skipped."""
    label = str(session_id)[:LABEL_CHARS]
    turns, ids = [], {}
    for r in transcript:
        if r.get("speaker") not in SPEAKERS:
            continue
        full = str(r["id"])
        short = f"{label}:{full.rsplit(':', 1)[-1]}"
        ids[short] = full
        turns.append(Turn(short, r["speaker"], str(r.get("text", ""))))
    return Session(label, started_at, session_mode(mode, transcript), tuple(turns)), ids


def keep(extraction: Extraction, session: Session) -> tuple[Extraction, bool]:
    """Drop every memory that cites a user turn the crisis check flags. Pipeline items stay. The flag says
    whether any user turn was one. The eval's atomic arm applies this too, so E1 measures what runs live."""
    crisis = {t.id for t in session.turns if t.speaker == "user" and mock.is_crisis(t.text)}
    memories = [m for m in extraction.memories if not crisis.intersection(m.source_turns)]
    return Extraction(memories, list(extraction.pipeline)), bool(crisis)


def restore_ids(extraction: Extraction, ids: dict[str, str]) -> Extraction:
    """Map each source turn back to its saved id. An id the map doesn't know is dropped, and a memory or item
    left with no turns is dropped."""
    def full(turns: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(ids[t] for t in turns if t in ids)

    memories = [replace(m, source_turns=full(m.source_turns)) for m in extraction.memories]
    pipeline = [replace(p, source_turns=full(p.source_turns)) for p in extraction.pipeline]
    return Extraction([m for m in memories if m.source_turns], [p for p in pipeline if p.source_turns])


# ---------- the job ----------


class JobStore(Protocol):
    """The database, as the job sees it. Every call but waiting() runs as the session's user."""

    def waiting(self, quiet_before: datetime, since: datetime | None = None) -> list[WaitingSession]: ...

    def load(self, session_id: UUID, user_id: UUID) -> SavedSession | None: ...

    def pipeline(self, user_id: UUID) -> list[tuple[UUID, PipelineItem]]: ...

    def timezone(self, user_id: UUID) -> str: ...

    def write(self, saved: SavedSession, write: ExtractionWrite, at: datetime) -> bool: ...


class Models(Protocol):
    def extract(self, session: Session, pipeline: list[PipelineItem], timezone: str) -> Extraction: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...

    def summarize(self, memories: list[ExtractedMemory], pipeline: list[PipelineItem]) -> str | None: ...


@dataclass(frozen=True)
class SweepCounts:
    extracted: int
    refused: int  # the write guard said no: the session moved after it was read, and waits for a later sweep
    failed: int
    set_aside: int  # failed twice: left until the next restart
    paused: bool  # a rate limit paused the job


@dataclass
class _Pending:
    id: UUID
    user_id: UUID
    tries: int = 0
    refusals: int = 0
    not_before: float = 0.0  # after a failure or a refused write: when it may be tried again
    # The last extraction, and what it was made from (row version, pipeline row ids, time zone): after a rate limit on
    # the embeddings or the summary, the next try goes on from it instead of spending another Flash call.
    last_extraction: tuple[tuple, Extraction] | None = None


class _RateLimited(Exception):
    pass


@dataclass
class _Prepared:
    """A session read and extracted, ready to write. Built in a worker thread."""

    saved: SavedSession
    write: ExtractionWrite | None  # None: nothing to do (gone, extracted already, or no turns at all)
    turns: int = 0
    crisis_dropped: int = 0
    ms: dict = field(default_factory=dict)


class ExtractionJob:
    """Extracts finished sessions, one at a time, each user's oldest first. Model, embedding and database calls run
    in worker threads, never on the live path or under a conversation's lock. See the module docstring and the design
    for when a session counts as finished, and what a failure or a rate limit does."""

    def __init__(
        self, store: JobStore, models: Models, tuning: Tuning,
        clock: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._store, self._models, self._tuning = store, models, tuning
        self._clock, self._utcnow = clock, utcnow
        self._queue: dict[UUID, _Pending] = {}
        self._set_aside: set[UUID] = set()
        self._paused_until = 0.0
        self._woken = asyncio.Event()

    def queue(self, session_id: str, user_id: UUID) -> None:
        try:
            key = UUID(session_id)
        except (TypeError, ValueError):
            return  # memory-off conversations and odd ids have no row to extract
        if key not in self._set_aside and key not in self._queue:
            self._queue[key] = _Pending(key, user_id)

    def pending_for(self, user_id: UUID) -> bool:
        """Whether one of this user's sessions is queued: extracting, or waiting for a retry or a rate-limit pause."""
        return any(item.user_id == user_id for item in self._queue.values())

    def wake(self) -> None:
        """Look now rather than at the next sweep: the page just ended a session."""
        self._woken.set()

    async def wait(self, timeout: float) -> None:
        """Until wake() or timeout, whichever is first."""
        try:
            await asyncio.wait_for(self._woken.wait(), timeout)
        except TimeoutError:
            pass
        self._woken.clear()

    @property
    def since(self) -> datetime | None:
        """The database scan skips sessions that started before this; only a pick by hand reaches them."""
        return self._tuning.extract_since

    def waiting(self) -> list[tuple[WaitingSession, int]]:
        """Every session waiting, before the cutoff too, each with its turn count. Reads only, and calls no model."""
        quiet_before = self._utcnow() - timedelta(seconds=self._tuning.extract_after_s)
        found = []
        for waiting in self._store.waiting(quiet_before, None):
            saved = self._store.load(waiting.id, waiting.user_id)
            found.append((waiting, len(saved.transcript) if saved else 0))
        return found

    async def run_once(self, registry: ConversationRegistry, only: frozenset[UUID] | None = None) -> SweepCounts:
        """One sweep. With only, the owner's pick by hand: those waiting sessions and nothing else, past the cutoff."""
        tuning, now = self._tuning, self._clock()
        for convo in registry.take_over(now, tuning.extract_after_s, tuning.memory_off_evict_s):
            self.queue(convo.session_id, convo.user_id)
        if now < self._paused_until:
            return SweepCounts(0, 0, 0, 0, True)
        quiet_before = self._utcnow() - timedelta(seconds=tuning.extract_after_s)
        since = None if only is not None else tuning.extract_since
        for waiting in await asyncio.to_thread(self._store.waiting, quiet_before, since):
            if only is not None and waiting.id not in only:
                continue
            if registry.get(str(waiting.id)) is None:
                self.queue(str(waiting.id), waiting.user_id)

        counts = {"extracted": 0, "refused": 0, "failed": 0, "set_aside": 0}
        for user_id, pending in await self._by_user(registry):
            for item, saved in pending:
                if item.not_before > self._clock():
                    break  # it awaits its retry, and this user's later sessions wait with it
                if registry.get(str(item.id)) is not None:
                    self._queue.pop(item.id, None)  # back in the registry: taken again when it's over
                    continue
                outcome = await self._extract(item, saved, registry)
                if outcome == "paused":
                    return SweepCounts(**counts, paused=True)
                if outcome == "refused_set_aside":
                    counts["refused"] += 1
                    counts["set_aside"] += 1
                if outcome in counts:
                    counts[outcome] += 1
                if outcome == "set_aside":
                    counts["failed"] += 1
                if outcome in ("failed", "refused"):
                    break  # it waits to be tried again, and this user's later sessions wait with it
        return SweepCounts(**counts, paused=False)

    async def _by_user(self, registry: ConversationRegistry) -> list[tuple[UUID, list[tuple[_Pending, SavedSession | None]]]]:
        """The queue, grouped by user, each user's sessions oldest first, users in order of their oldest session."""
        loaded = []
        for item in list(self._queue.values()):
            saved = None
            if registry.get(str(item.id)) is None:
                saved = await asyncio.to_thread(self._store.load, item.id, item.user_id)
            loaded.append((item, saved))
        oldest = datetime.max.replace(tzinfo=timezone.utc)
        loaded.sort(key=lambda pair: (pair[1].started_at if pair[1] else oldest, str(pair[0].id)))
        users: dict[UUID, list] = {}
        for item, saved in loaded:
            users.setdefault(item.user_id, []).append((item, saved))
        return list(users.items())

    async def _extract(self, item: _Pending, saved: SavedSession | None, registry: ConversationRegistry) -> str:
        """One session: "extracted", "refused", "skipped", "failed", "set_aside" or "paused"."""
        started = time.perf_counter()
        try:
            prepared = await asyncio.to_thread(self._prepare, saved, item)
            if prepared.write is None:
                self._queue.pop(item.id, None)
                return "skipped"
            if registry.get(str(item.id)) is not None:
                written = False  # resumed while the models ran: its new turns belong to it
            else:
                at, write_started = self._utcnow(), time.perf_counter()
                written = await asyncio.to_thread(self._store.write, prepared.saved, prepared.write, at)
                prepared.ms["write"] = _ms(write_started)
        except _RateLimited:
            self._paused_until = self._clock() + self._tuning.rate_limit_pause_s
            logger.warning("session-end extraction paused for %.0f s: rate limited (session %s)",
                           self._tuning.rate_limit_pause_s, item.id)
            return "paused"
        except Exception as e:
            item.tries += 1
            if item.tries >= EXTRACT_TRIES:
                self._queue.pop(item.id, None)
                self._set_aside.add(item.id)
                logger.error("session-end extraction failed twice, set aside until restart: session %s: %s",
                             item.id, type(e).__name__)
                return "set_aside"
            item.not_before = self._clock() + self._tuning.extract_retry_s
            logger.warning("session-end extraction failed, retrying in %.0f s: session %s: %s",
                           self._tuning.extract_retry_s, item.id, type(e).__name__)
            return "failed"
        if written:
            outcome = "extracted"
            self._queue.pop(item.id, None)
        else:
            # It moved after it was read: a late save, or a resume here or on another server. Try again once it
            # has been quiet for extract_after_s, and give up after REFUSALS, so a session that's live elsewhere
            # costs a few Flash calls, not one a minute.
            item.refusals += 1
            outcome = "refused" if item.refusals < REFUSALS else "refused_set_aside"
            if outcome == "refused":
                item.not_before = self._clock() + self._tuning.extract_after_s
            else:
                self._queue.pop(item.id, None)
                self._set_aside.add(item.id)
        write = prepared.write
        logger.info(
            "session-end extraction %s: session %s, %d turns, %d memories, %d pipeline rows, %d dropped for crisis, "
            "summary %s, ms %s, total %d ms",
            outcome, item.id, prepared.turns, len(write.memories), len(write.pipeline), prepared.crisis_dropped,
            "yes" if write.summary else "no", " ".join(f"{k}={v}" for k, v in prepared.ms.items()), _ms(started),
        )
        return outcome

    def _prepare(self, saved: SavedSession | None, item: _Pending) -> _Prepared:
        """Steps 1 to 8 of the design: everything but the write. Runs in a worker thread."""
        if saved is None or saved.extracted or not saved.transcript:
            return _Prepared(saved, None)
        turns = len(saved.transcript)
        if not any(r.get("speaker") == "user" for r in saved.transcript):
            return _Prepared(saved, ExtractionWrite([], [], [], None), turns)
        ms = {}
        session, ids = extraction_session(saved.id, saved.mode, saved.started_at, saved.transcript)
        t = time.perf_counter()
        rows = self._store.pipeline(saved.user_id)
        tz = self._store.timezone(saved.user_id)
        ms["load"] = _ms(t)
        made_from = (saved.version, tuple(row_id for row_id, _ in rows), tz)
        if item.last_extraction is not None and item.last_extraction[0] == made_from:
            extraction = item.last_extraction[1]
        else:
            t = time.perf_counter()
            extraction = self._call(self._models.extract, session, [row for _, row in rows], tz)
            ms["extract"] = _ms(t)
            item.last_extraction = (made_from, extraction)
        kept_, crisis = keep(extraction, session)
        restored = restore_ids(kept_, ids)
        t = time.perf_counter()
        embeddings = self._call(self._models.embed, [m.text for m in restored.memories]) if restored.memories else []
        ms["embed"] = _ms(t)
        summary = None
        if not crisis and (restored.memories or restored.pipeline):
            t = time.perf_counter()
            summary = self._call(self._models.summarize, restored.memories, restored.pipeline)
            ms["summary"] = _ms(t)
        row_of = {pipeline_ref(i): row_id for i, (row_id, _) in enumerate(rows)}
        pipeline = [(item, row_of.get(item.replaces) if item.replaces else None) for item in restored.pipeline]
        write = ExtractionWrite(restored.memories, embeddings, pipeline, summary)
        return _Prepared(saved, write, turns, len(extraction.memories) - len(kept_.memories), ms)

    @staticmethod
    def _call(fn, *args):
        try:
            return fn(*args)
        except Exception as e:
            if is_rate_limited(e):
                raise _RateLimited() from e
            raise

    @classmethod
    def build(cls, settings: Settings, tuning: Tuning) -> "ExtractionJob":
        """The real thing: its own database connection, and Gemini for extraction, embeddings and the summary."""
        return cls(PostgresJobStore(settings.database_url, tuning.session_cap_s), GeminiModels(settings), tuning)


def _ms(since: float) -> int:
    return round((time.perf_counter() - since) * 1000)


class PostgresJobStore:
    """The job's own connection, never the live path's shared one. The scan runs as the owner and reads ids only.
    Everything else runs as the session's user, so RLS applies."""

    def __init__(self, database_url: str, cap_s: float):
        self._url, self._cap_s = database_url, cap_s
        self._conn: psycopg.Connection | None = None

    def _run(self, work):
        # A pooler can drop an idle connection between sweeps. Every work is one transaction or a read, so once more is safe.
        for attempt in (1, 2):
            if self._conn is None or self._conn.closed or self._conn.broken:
                self._conn = store.connect(self._url, statement_timeout_ms=STATEMENT_TIMEOUT_MS)
            try:
                return work(self._conn)
            except psycopg.OperationalError:
                self._conn.close()
                if attempt == 2:
                    raise

    def _as_user(self, user_id: UUID, call):
        def work(conn):
            with store.as_user(conn, user_id):
                return call(conn)

        return self._run(work)

    def waiting(self, quiet_before, since=None):
        return self._run(lambda conn: store.waiting_sessions(conn, quiet_before, self._cap_s, since=since))

    def load(self, session_id, user_id):
        return self._as_user(user_id, lambda conn: store.load_saved_session(conn, session_id))

    def pipeline(self, user_id):
        return self._as_user(user_id, lambda conn: store.current_pipeline(conn, user_id))

    def timezone(self, user_id):
        return self._as_user(user_id, lambda conn: store.user_timezone(conn, user_id))

    def write(self, saved, write, at):
        return self._as_user(saved.user_id, lambda conn: store.write_extraction(
            conn, saved.user_id, saved.id, len(saved.transcript), write, at, version=saved.version,
        ))


class GeminiModels:
    """extract() with the prompt E1 measures, document embeddings, and the summary on its own model."""

    def __init__(self, settings: Settings):
        self._settings = settings

    def extract(self, session, pipeline, timezone):
        return extract.extract(session, pipeline, timezone, self._settings)

    def embed(self, texts):
        return embed_texts(texts, "document", self._settings)

    def summarize(self, memories, pipeline):
        return summary.summarize(memories, pipeline, self._settings)


async def sweep_forever(app, idle_s: float | None = None) -> None:
    """The background loop main.py's lifespan starts. Every tuning.sweep_s, or as soon as the job is woken, it runs one
    sweep. With no runtime yet (it's built on the first request), or a runtime with no job (tests), it waits and looks
    again. An error in one sweep is logged, and the loop carries on."""
    idle_s = Tuning().sweep_s if idle_s is None else idle_s
    while True:
        runtime = getattr(app.state, "runtime", None)
        job = getattr(runtime, "extraction", None)
        if job is None:
            await asyncio.sleep(idle_s)
            continue
        try:
            await job.run_once(runtime.registry)
        except Exception as e:
            logger.error("session-end sweep failed: %s", type(e).__name__)
        await job.wait(runtime.tuning.sweep_s)
