"""Memory for the live path: the voice socket and POST /turn.

PostgresMemory runs the memory code (sync psycopg, Groq and Gemini clients) in worker
threads, so the event loop keeps audio flowing, and it runs every query for a user as
`authenticated` with that user's id, so RLS applies. NoMemory stands in when the
database isn't ready (no schema yet, no such user, unreachable). Wren still talks but
remembers nothing, and the ready message and the logs say why. A conversation that began
that way is saved once a later connection finds memory on again (adopt).
"""

import asyncio
import logging
import threading
import uuid
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

import psycopg

from app.config import Settings
from app.conversation import Background, Conversation, HistoryTurn, Retrieved
from app.memory import store
from app.memory.embed import embed_texts
from app.memory.retrieve import retrieve as run_retrieval
from app.memory.types import InterviewFields, Job, JobFields, KnownInterview, KnownMemory, Knows, Plan, Practice, Profile, Used
from app.mock import upcoming
from app.voice.tuning import Tuning

logger = logging.getLogger(__name__)

# No live query comes near this. A stuck one must not hold the shared connection for long.
LIVE_STATEMENT_TIMEOUT_MS = 3000


class MemoryOff(Exception):
    """Memory is off for this user, so what Wren knows can't be read or changed. The message says why."""


class Memory(Protocol):
    status: str  # "on", or "off: <why>"

    async def open_session(
        self, user_id: UUID, mode: str, tz: str, resume_id: str | None, now: datetime
    ) -> tuple[str, Background, list[HistoryTurn]]: ...

    async def retrieve(self, user_id: UUID, text: str) -> Retrieved: ...

    # Saving a turn also stamps what it used (types.Used): last_used_at on its memories, and the follow-up it asked.
    async def append(self, session_id: str, user_id: UUID, turns: list[dict], used: Used = Used()) -> None: ...

    async def close_session(self, session_id: str, user_id: UUID, now: datetime) -> None: ...

    # A conversation picked back up from the registry is live again: clear its end, so the database never calls a
    # live session finished, and so an extraction that read it before can't land (store.write_extraction).
    async def reopen(self, session_id: str, user_id: UUID) -> None: ...

    # A conversation that began with memory off: its row under the id it has, with these turns. Returns its background.
    async def save_session(
        self, session_id: str, user_id: UUID, mode: str, tz: str, turns: list[dict], now: datetime
    ) -> Background: ...

    # The "What Wren knows" page. None or False: the user has no such current row.
    async def knows(self, user_id: UUID) -> Knows: ...

    async def edit_memory(self, user_id: UUID, memory_id: UUID, text: str) -> KnownMemory | None: ...

    async def delete_memory(self, user_id: UUID, memory_id: UUID) -> bool: ...

    async def edit_interview(self, user_id: UUID, interview_id: UUID, fields: InterviewFields) -> KnownInterview | None: ...

    async def delete_interview(self, user_id: UUID, interview_id: UUID) -> bool: ...

    async def edit_profile(self, user_id: UUID, changes: dict[str, object]) -> Profile: ...

    # The Practice page. None or False: the user has no such job.
    async def practice(self, user_id: UUID, now: datetime) -> Practice: ...

    async def load_job(self, user_id: UUID, job_id: UUID) -> Job | None: ...

    # With job_id, that job is rewritten whole, its plan included.
    async def save_job(self, user_id: UUID, fields: JobFields, plan: Plan | None, job_id: UUID | None = None) -> Job | None: ...

    async def delete_job(self, user_id: UUID, job_id: UUID) -> bool: ...


class NoMemory:
    def __init__(self, reason: str):
        self.status = f"off: {reason}"

    async def open_session(self, user_id, mode, tz, resume_id, now):
        # Never the id it was given: adopt() may save the conversation under this id once memory is back,
        # and a page can send any 64 characters, or another user's session id.
        return str(uuid.uuid4()), Background(), []

    async def retrieve(self, user_id, text):
        return Retrieved([], 0.0, fallback="memory off")

    async def append(self, session_id, user_id, turns, used=Used()):
        return None

    async def close_session(self, session_id, user_id, now):
        return None

    async def reopen(self, session_id, user_id):
        return None

    async def save_session(self, session_id, user_id, mode, tz, turns, now):
        raise MemoryOff(self.status)

    # With memory off there's nothing to show or change, so the pages' calls refuse.
    async def knows(self, user_id):
        raise MemoryOff(self.status)

    async def edit_memory(self, user_id, memory_id, text):
        raise MemoryOff(self.status)

    async def delete_memory(self, user_id, memory_id):
        raise MemoryOff(self.status)

    async def edit_interview(self, user_id, interview_id, fields):
        raise MemoryOff(self.status)

    async def delete_interview(self, user_id, interview_id):
        raise MemoryOff(self.status)

    async def edit_profile(self, user_id, changes):
        raise MemoryOff(self.status)

    async def practice(self, user_id, now):
        raise MemoryOff(self.status)

    async def load_job(self, user_id, job_id):
        raise MemoryOff(self.status)

    async def save_job(self, user_id, fields, plan, job_id=None):
        raise MemoryOff(self.status)

    async def delete_job(self, user_id, job_id):
        raise MemoryOff(self.status)


def _whole(saved) -> int | None:
    """A whole number saved with a turn: the mock it belongs to, or the planned question it asked. The
    transcript is jsonb, so anything else is ignored, and that includes a bool, which isinstance() takes
    for an int."""
    return saved if isinstance(saved, int) and not isinstance(saved, bool) else None


def _history(transcript: list[dict]) -> list[HistoryTurn]:
    return [
        HistoryTurn(
            t["id"], t["speaker"], t["text"], bool(t.get("interrupted")),
            mock=_whole(t.get("mock")), in_role=t.get("as") == "interviewer", q=_whole(t.get("q")),
            asked=t["asked"] if isinstance(t.get("asked"), str) else None,
        )
        for t in transcript
        if t.get("speaker") in ("user", "wren")
    ]


def _session_uuid(session_id: str | None) -> UUID | None:
    try:
        return UUID(session_id) if session_id else None
    except ValueError:
        return None


def load_background(conn, user_id: UUID, tz: str, now: datetime, started: datetime, tuning: Tuning) -> Background:
    """What a session loads once, inside as_user(): the profile, the pipeline, the previous session, the saved
    jobs and, for the opener, the latest feedback and the follow-ups. One pipeline read covers everything from
    pipeline_days before today, in the profile's zone, plus undated rows and every row marked due. Within
    pipeline_days of today, today and after is Background.pipeline, and today and before is Background.recent, so
    today's rows are in both. Rows marked due, at any date, are Background.followups, and the ones still to come,
    however far off, are Background.interviews."""
    profile = store.load_profile(conn, user_id)
    today = now.astimezone(ZoneInfo(profile.timezone if profile else tz)).date()
    window = timedelta(days=tuning.pipeline_days)
    start, end = today - window, today + window
    rows = store.pipeline_between(conn, user_id, start, None, due=True, undated=True)
    last, summary = store.previous_session(conn, user_id, started) or (None, None)
    within = [row for row in rows if row.next_date is not None and start <= row.next_date <= end]
    return Background(
        profile,
        tuple(row for row in within if row.next_date >= today),
        last,
        recent=tuple(row for row in within if row.next_date <= today),
        feedback=tuple(store.recent_feedback(conn, user_id, tuning.opener_feedback)),
        last_summary=summary,
        followups=tuple(row for row in rows if row.followup == "due"),
        jobs=tuple(store.list_jobs(conn, user_id, descriptions=False)),
        interviews=upcoming(rows, today),
    )


def load_practice(conn, user_id: UUID, now: datetime) -> Practice:
    """What the Practice page lists, inside as_user(). Today is today where they are."""
    profile = store.load_profile(conn, user_id)
    today = now.astimezone(ZoneInfo(profile.timezone if profile else "UTC")).date()
    rows = store.pipeline_between(conn, user_id, today, None, undated=True)
    return Practice(tuple(store.list_jobs(conn, user_id)), upcoming(rows, today))


class PostgresMemory:
    status = "on"

    def __init__(self, settings: Settings, tuning: Tuning = Tuning()):
        self._settings = settings
        self._tuning = tuning
        self._conn: psycopg.Connection | None = None
        self._lock = threading.Lock()  # one operation at a time on the shared connection

    def _run(self, work):
        """Run work(conn) on the shared connection.

        A pooler or NAT can drop an idle connection, and psycopg only finds out on use. So
        when the work fails that way, reconnect and run it once more. That's safe: every work
        is one transaction (as_user), which a dead connection rolls back, or is idempotent.
        """
        with self._lock:
            for attempt in (1, 2):
                if self._conn is None or self._conn.closed or self._conn.broken:
                    self._conn = store.connect(self._settings.database_url, statement_timeout_ms=LIVE_STATEMENT_TIMEOUT_MS)
                try:
                    return work(self._conn)
                except psycopg.errors.QueryCanceled:
                    raise  # the statement timeout: the connection is fine, and running it again would wait twice
                except psycopg.OperationalError:
                    self._conn.close()
                    if attempt == 2:
                        raise

    def unavailable_reason(self, user_id: UUID) -> str | None:
        def check(conn):
            if not store.schema_ready(conn):
                return "no schema (push supabase/migrations)"
            if not store.user_exists(conn, user_id):
                return "user not in auth.users"
            return None

        return self._run(check)

    async def open_session(self, user_id, mode, tz, resume_id, now):
        def work(conn):
            with store.as_user(conn, user_id):
                resumed = _session_uuid(resume_id)
                # Live again, in one statement: an extraction that read it before can't land, and one that is
                # landing right now makes this a new session instead.
                prior = store.resume_session(conn, resumed) if resumed else None
                if prior:
                    session_id, (_, started, transcript) = resumed, prior
                    turns = _history(transcript)
                else:
                    session_id, started, turns = store.start_session(conn, user_id, mode, now), now, []
                background = load_background(conn, user_id, tz, now, started, self._tuning)
            return str(session_id), background, turns

        return await asyncio.to_thread(self._run, work)

    async def retrieve(self, user_id, text):
        settings = self._settings

        def search(questions, vectors, k):
            def work(conn):
                with store.as_user(conn, user_id):
                    return store.hybrid_search_many(conn, user_id, questions, vectors, k)

            return self._run(work)

        def work():
            result = run_retrieval(
                text,
                # The message as said, not rewritten into questions: E2 (2026-12-19) measured the rewrite at about
                # 435 ms a turn, with no recall gained (raw 1.000, rewritten 0.967).
                lambda message: [message],
                lambda questions: embed_texts(questions, "query", settings),
                search,
                k=self._tuning.memories_k,
            )
            return Retrieved(result.hits, result.total_ms, result.fallback)

        return await asyncio.to_thread(work)

    async def append(self, session_id, user_id, turns, used=Used()):
        def work(conn):
            with store.as_user(conn, user_id):
                store.append_turns(conn, UUID(session_id), turns)
                # In a savepoint: a stamp that fails (waiting on a row the nightly compaction holds, past the
                # statement timeout) costs only the stamp, never the turns.
                try:
                    with conn.transaction():
                        store.mark_used(conn, user_id, used.memories)
                        store.mark_asked(conn, user_id, used.asked)
                except psycopg.Error as e:
                    logger.warning("stamping what a turn used failed, its turns are saved: %s", type(e).__name__)

        await asyncio.to_thread(self._run, work)

    async def close_session(self, session_id, user_id, now):
        def work(conn):
            with store.as_user(conn, user_id):
                store.end_session(conn, UUID(session_id), now)

        await asyncio.to_thread(self._run, work)

    async def reopen(self, session_id, user_id):
        def work(conn):
            with store.as_user(conn, user_id):
                store.reopen_session(conn, UUID(session_id))

        await asyncio.to_thread(self._run, work)

    async def save_session(self, session_id, user_id, mode, tz, turns, now):
        # It starts when it's saved: when it really began isn't kept, and the turns are what matter.
        def work(conn):
            with store.as_user(conn, user_id):
                store.save_session(conn, UUID(session_id), user_id, mode, now, turns)
                return load_background(conn, user_id, tz, now, now, self._tuning)

        return await asyncio.to_thread(self._run, work)

    async def age_confirmed(self, user_id: UUID) -> bool:
        def work(conn):
            with store.as_user(conn, user_id):
                return store.age_confirmed(conn, user_id)

        return await asyncio.to_thread(self._run, work)

    async def confirm_age(self, user_id: UUID, at: datetime, tz: str) -> None:
        def work(conn):
            with store.as_user(conn, user_id):
                store.confirm_age(conn, user_id, at, tz)

        await asyncio.to_thread(self._run, work)

    def _as_user(self, user_id: UUID, call):
        """Run call(conn) as this user, in a worker thread, on the shared connection."""
        def work(conn):
            with store.as_user(conn, user_id):
                return call(conn)

        return asyncio.to_thread(self._run, work)

    async def knows(self, user_id):
        window = self._tuning.knows_saving_window_s
        return await self._as_user(user_id, lambda conn: store.load_knows(conn, user_id, saving_window_s=window))

    async def edit_memory(self, user_id, memory_id, text):
        # Embed first: if the embedding call fails, nothing has changed.
        (embedding,) = await asyncio.to_thread(embed_texts, [text], "document", self._settings)
        return await self._as_user(user_id, lambda conn: store.update_memory_text(conn, user_id, memory_id, text, embedding))

    async def delete_memory(self, user_id, memory_id):
        return await self._as_user(user_id, lambda conn: store.delete_memory(conn, user_id, memory_id))

    async def edit_interview(self, user_id, interview_id, fields):
        return await self._as_user(user_id, lambda conn: store.update_interview(conn, user_id, interview_id, fields))

    async def delete_interview(self, user_id, interview_id):
        return await self._as_user(user_id, lambda conn: store.delete_interview(conn, user_id, interview_id))

    async def edit_profile(self, user_id, changes):
        return await self._as_user(user_id, lambda conn: store.update_profile(conn, user_id, changes))

    async def practice(self, user_id, now):
        return await self._as_user(user_id, lambda conn: load_practice(conn, user_id, now))

    async def load_job(self, user_id, job_id):
        return await self._as_user(user_id, lambda conn: store.load_job(conn, user_id, job_id))

    async def save_job(self, user_id, fields, plan, job_id=None):
        return await self._as_user(user_id, lambda conn: store.save_job(conn, user_id, fields, plan, job_id=job_id))

    async def delete_job(self, user_id, job_id):
        return await self._as_user(user_id, lambda conn: store.delete_job(conn, user_id, job_id))


class MemoryProvider:
    """Decides, per session, whether memory is on: the schema and the user must exist.

    It also answers the 18+ check, which fails closed: it raises when the database can't
    answer. A confirmation never reverts, so confirmed users are remembered and skip the
    database after that.
    """

    def __init__(self, settings: Settings | None = None, tuning: Tuning = Tuning(), *, postgres=None):
        self._postgres = postgres or PostgresMemory(settings, tuning)
        self._adults: set[UUID] = set()

    async def for_user(self, user_id: UUID) -> Memory:
        try:
            reason = await asyncio.to_thread(self._postgres.unavailable_reason, user_id)
        except Exception as e:
            reason = f"database unreachable ({type(e).__name__})"
        if reason:
            logger.warning("memory off for this session: %s", reason)
            return NoMemory(reason)
        return self._postgres

    async def age_confirmed(self, user_id: UUID) -> bool:
        if user_id in self._adults:
            return True
        if confirmed := await self._postgres.age_confirmed(user_id):
            self._adults.add(user_id)
        return confirmed

    async def confirm_age(self, user_id: UUID, at: datetime, tz: str) -> None:
        await self._postgres.confirm_age(user_id, at, tz)
        self._adults.add(user_id)


async def save_turns(
    memory: Memory, session_id: str, user_id: UUID, records: list[dict], retry_s: float, *, used: Used = Used()
) -> None:
    """Save a turn's records, for the voice socket and POST /turn alike, with what the turn used. It runs after the
    reply, so stamping use adds nothing before the first audio. A save that fails is tried once more after retry_s,
    then given up and logged. The reply stands either way: the user already has it."""
    for attempt in (1, 2):
        try:
            await memory.append(session_id, user_id, records, used)
            return
        except Exception as e:
            logger.warning("saving turns failed (attempt %d): %s: %s", attempt, type(e).__name__, e)
            if attempt == 1:
                await asyncio.sleep(retry_s)


async def adopt(memory: Memory, convo: Conversation, now: datetime) -> Memory:
    """The memory for a connection that picks `convo` back up. A conversation that began while memory was off has
    no row, so its saves would change nothing. Once memory is back, it gets one under the id it already has, with
    what was said so far, and its background loads. If that fails, memory stays off for this connection, and its
    ready message (or POST /turn's session line) says so."""
    if convo.has_row or memory.status != "on":
        return memory
    turns = [turn.record() for turn in convo.turns]
    try:
        convo.background = await memory.save_session(convo.session_id, convo.user_id, convo.row_mode, convo.tz, turns, now)
    except Exception as e:
        logger.warning("saving a conversation that began with memory off failed, memory off: %s: %s", type(e).__name__, e)
        return NoMemory(f"session save failed ({type(e).__name__})")
    convo.has_row = True
    logger.info("saved a conversation that began with memory off: %d turns", len(turns))
    return memory
