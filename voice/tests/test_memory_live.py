import asyncio
import contextlib
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import psycopg
import pytest

from app.config import Settings
from app.conversation import Background, Conversation, HistoryTurn
from app.memory import live, store
from app.memory.live import MemoryOff, MemoryProvider, NoMemory, PostgresMemory, _history, adopt, save_turns
from app.memory.types import Used

USER = UUID("6f1c2c1e-3d1a-4a52-9a43-0b7f2a1f9e10")
NOW = datetime(2026, 10, 16, 23, 0, tzinfo=timezone.utc)


def test_no_memory_retrieves_nothing_and_keeps_session_ids_unique():
    memory = NoMemory("no schema")
    assert memory.status == "off: no schema"

    async def run():
        a = await memory.open_session(USER, "checkin", "UTC", None, NOW)
        b = await memory.open_session(USER, "checkin", "UTC", None, NOW)
        found = await memory.retrieve(USER, "hi")
        await memory.append(a[0], USER, [{"id": "x:t01", "speaker": "user", "text": "hi"}])
        await memory.close_session(a[0], USER, NOW)
        return a, b, found

    a, b, found = asyncio.run(run())
    assert a[0] != b[0]
    assert a[1] == Background() and a[2] == []
    assert found.hits == [] and found.fallback == "memory off"


def test_no_memory_never_takes_the_session_id_it_was_given():
    # A memory-off conversation is saved under its id once memory is back (live.adopt), so the id must be the
    # server's own: a page can send any 64 characters, or another user's session id.
    session_id, _, _ = asyncio.run(NoMemory("no schema").open_session(USER, "checkin", "UTC", "keep-me", NOW))
    assert session_id != "keep-me" and UUID(session_id).version == 4


def test_a_practice_session_that_began_with_memory_off_is_saved_as_a_mock():
    class Back(NoMemory):
        status = "on"

        def __init__(self):
            self.modes = []

        async def save_session(self, session_id, user_id, mode, tz, turns, now):
            self.modes.append(mode)
            return Background()

    memory, convo = Back(), Conversation("s1", USER, "checkin", "UTC", has_row=False)
    convo.take_job("j1")
    asyncio.run(adopt(memory, convo, NOW))
    assert memory.modes == ["mock"] and convo.has_row


def test_saved_turns_come_back_with_their_mock_and_role():
    turns = _history([
        {"id": "s:t01", "speaker": "wren", "text": "Why Sprout?", "mock": 1, "as": "interviewer", "q": 2},
        {"id": "s:t02", "speaker": "user", "text": "Because.", "mock": "x", "asked": 7},
        {"id": "s:t03", "speaker": "wren", "text": "What was", "mock": 1, "as": "interviewer", "asked": "What was hard?"},
    ])
    assert [(t.mock, t.in_role, t.q, t.asked) for t in turns] == [
        (1, True, 2, None), (None, False, None, None), (1, True, None, "What was hard?")]


def test_saved_turns_from_before_mocks_come_back_as_they_were():
    turns = _history([
        {"id": "s:t01", "speaker": "user", "text": "hi"},
        {"id": "s:t02", "speaker": "wren", "text": "Hey th", "interrupted": True},
    ])
    assert turns == [HistoryTurn("s:t01", "user", "hi"), HistoryTurn("s:t02", "wren", "Hey th", interrupted=True)]


@pytest.mark.parametrize("saved", ["x", True, 1.5, None])
def test_a_saved_mock_or_question_that_is_not_a_whole_number_is_ignored(saved):
    (turn,) = _history([{"id": "s:t01", "speaker": "user", "text": "hi", "mock": saved, "q": saved}])
    assert turn.mock is None and turn.q is None


class FakePostgres:
    status = "on"

    def __init__(self, reason=None, error=None):
        self.reason, self.error = reason, error

    def unavailable_reason(self, user_id):
        if self.error:
            raise self.error
        return self.reason


def test_connect_memory_reports_missing_schema():
    memory = asyncio.run(MemoryProvider(postgres=FakePostgres(reason="no schema")).for_user(USER))
    assert isinstance(memory, NoMemory) and memory.status == "off: no schema"


def test_unreachable_database_turns_memory_off():
    provider = MemoryProvider(postgres=FakePostgres(error=psycopg.OperationalError("timeout")))
    assert asyncio.run(provider.for_user(USER)).status == "off: database unreachable (OperationalError)"


def test_ready_database_gives_postgres_memory():
    postgres = FakePostgres()
    assert asyncio.run(MemoryProvider(postgres=postgres).for_user(USER)) is postgres


class DeadConn:
    """A connection a pooler or NAT dropped while idle: psycopg finds out only on use."""
    closed = broken = False

    def execute(self, *args, **kwargs):
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    def close(self):
        self.closed = True


class LiveConn:
    closed = broken = False

    def execute(self, *args, **kwargs):
        return SimpleNamespace(fetchone=lambda: [True])

    def close(self):
        self.closed = True


SETTINGS = Settings(
    gemini_api_key="g", gemini_flash_model="f", gemini_embed_model="e", groq_api_key="q",
    groq_rewrite_model="r", database_url="postgresql://x", supabase_url="u", supabase_secret_key="s",
)


def connections(monkeypatch, *conns):
    made = []

    def connect(url, **kwargs):
        made.append(kwargs)
        return conns[len(made) - 1]

    monkeypatch.setattr(store, "connect", connect)
    return made


def test_the_session_after_a_dropped_connection_still_has_memory(monkeypatch):
    connections(monkeypatch, DeadConn(), LiveConn())
    memory = asyncio.run(MemoryProvider(postgres=PostgresMemory(SETTINGS)).for_user(USER))
    assert memory.status == "on"


def test_a_database_that_stays_down_turns_memory_off_after_one_retry(monkeypatch):
    made = connections(monkeypatch, DeadConn(), DeadConn(), LiveConn())
    memory = asyncio.run(MemoryProvider(postgres=PostgresMemory(SETTINGS)).for_user(USER))
    assert memory.status == "off: database unreachable (OperationalError)"
    assert len(made) == 2


def test_live_connections_ask_for_a_statement_timeout(monkeypatch):
    made = connections(monkeypatch, LiveConn())
    PostgresMemory(SETTINGS).unavailable_reason(USER)
    (kwargs,) = made
    assert kwargs.get("statement_timeout_ms", 0) >= 1000  # in ms; test_store_db checks it cancels a slow query


class SlowConn(LiveConn):
    """A healthy connection whose query ran past the statement timeout."""

    def execute(self, *args, **kwargs):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")


def test_a_query_stopped_by_the_statement_timeout_is_not_rerun(monkeypatch):
    slow = SlowConn()
    made = connections(monkeypatch, slow, LiveConn())
    with pytest.raises(psycopg.errors.QueryCanceled):
        PostgresMemory(SETTINGS).unavailable_reason(USER)
    assert len(made) == 1 and not slow.closed  # the connection is fine; only the query was slow


class AgePostgres(FakePostgres):
    """Answers the age check from `confirmed`, or raises `error` like a database that's down."""

    def __init__(self, confirmed=False, error=None):
        super().__init__()
        self.confirmed, self.age_error, self.confirmations = confirmed, error, []

    async def age_confirmed(self, user_id):
        if self.age_error:
            raise self.age_error
        return self.confirmed

    async def confirm_age(self, user_id, at, tz):
        if self.age_error:
            raise self.age_error
        self.confirmations.append((user_id, at, tz))


def test_a_confirmed_adult_is_remembered_when_the_database_goes_down():
    postgres = AgePostgres(confirmed=True)
    provider = MemoryProvider(postgres=postgres)
    assert asyncio.run(provider.age_confirmed(USER)) is True
    postgres.age_error = psycopg.OperationalError("down")
    assert asyncio.run(provider.age_confirmed(USER)) is True


def test_an_unconfirmed_user_is_asked_about_again():
    postgres = AgePostgres(confirmed=False)
    provider = MemoryProvider(postgres=postgres)
    assert asyncio.run(provider.age_confirmed(USER)) is False
    postgres.confirmed = True
    assert asyncio.run(provider.age_confirmed(USER)) is True


def test_an_age_check_the_database_cant_answer_raises():
    provider = MemoryProvider(postgres=AgePostgres(error=psycopg.OperationalError("down")))
    with pytest.raises(psycopg.OperationalError):
        asyncio.run(provider.age_confirmed(USER))


def test_a_confirmation_is_remembered():
    postgres = AgePostgres(confirmed=False)
    provider = MemoryProvider(postgres=postgres)
    at = datetime(2026, 10, 24, 15, 0, tzinfo=timezone.utc)
    asyncio.run(provider.confirm_age(USER, at, "America/Chicago"))
    assert postgres.confirmations == [(USER, at, "America/Chicago")]
    postgres.age_error = psycopg.OperationalError("down")
    assert asyncio.run(provider.age_confirmed(USER)) is True


def test_live_retrieval_searches_the_message_as_said(monkeypatch):
    # E2 rerun, 2026-12-19 (16abf89): rewriting the message into two or three questions cost about 435 ms a turn and
    # gained no recall (raw 1.000, rewritten 0.967), so the live path searches with the user's words as they came.
    connections(monkeypatch, LiveConn())
    calls = []
    monkeypatch.setattr(live, "rewrite_questions", lambda message, settings: calls.append("rewrite") or ["q1", "q2"], raising=False)
    monkeypatch.setattr(store, "as_user", lambda conn, user_id: contextlib.nullcontext(conn))
    monkeypatch.setattr(live, "embed_texts", lambda texts, task, settings: calls.append(("embed", texts, task)) or [[0.5] * 768 for _ in texts])
    monkeypatch.setattr(store, "hybrid_search_many",
                        lambda conn, user_id, questions, vectors, k: calls.append(("search", questions)) or [[] for _ in questions])
    found = asyncio.run(PostgresMemory(SETTINGS).retrieve(USER, "Sprout moved my screen to Friday."))
    said = ["Sprout moved my screen to Friday."]
    assert calls == [("embed", said, "query"), ("search", said)]
    assert found.hits == [] and found.fallback is None


MEMORY_ID = UUID("0b8a3f5e-1c2d-4e6f-8a9b-0c1d2e3f4a5b")


def test_editing_a_memory_embeds_the_new_text_as_a_document_before_saving(monkeypatch):
    connections(monkeypatch, LiveConn())
    order = []
    monkeypatch.setattr(store, "as_user", lambda conn, user_id: contextlib.nullcontext(conn))
    monkeypatch.setattr(live, "embed_texts", lambda texts, task, settings: order.append(("embed", texts, task)) or [[0.5] * 768])
    monkeypatch.setattr(store, "update_memory_text",
                        lambda conn, user_id, memory_id, text, embedding: order.append(("save", text, embedding[0])) or "saved")
    assert asyncio.run(PostgresMemory(SETTINGS).edit_memory(USER, MEMORY_ID, "New text")) == "saved"
    assert order == [("embed", ["New text"], "document"), ("save", "New text", 0.5)]


def test_a_failed_embedding_changes_nothing(monkeypatch):
    connections(monkeypatch, LiveConn())
    saved = []

    def embedding_down(texts, task, settings):
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(live, "embed_texts", embedding_down)
    monkeypatch.setattr(store, "update_memory_text", lambda *args: saved.append(args))
    with pytest.raises(RuntimeError):
        asyncio.run(PostgresMemory(SETTINGS).edit_memory(USER, MEMORY_ID, "New text"))
    assert saved == []


def test_no_memory_refuses_what_wren_knows():
    with pytest.raises(MemoryOff):
        asyncio.run(NoMemory("no schema").knows(USER))


def test_a_reopen_clears_the_sessions_end_as_the_user(monkeypatch):
    connections(monkeypatch, LiveConn())
    session_id, done = "aff96a67-de52-4634-8046-6753f2e54a1c", []
    monkeypatch.setattr(store, "as_user", lambda conn, user_id: done.append(("as", user_id)) or contextlib.nullcontext(conn))
    monkeypatch.setattr(store, "reopen_session", lambda conn, sid: done.append(("reopen", sid)))
    asyncio.run(PostgresMemory(SETTINGS).reopen(session_id, USER))
    assert done == [("as", USER), ("reopen", UUID(session_id))]


def test_no_memory_has_nothing_to_reopen():
    assert asyncio.run(NoMemory("no schema").reopen("any-id", USER)) is None


def test_save_turns_passes_what_the_turn_used():
    from tests.voice_fakes import RecordingMemory

    memory = RecordingMemory()
    record = {"id": "s:t01", "speaker": "user", "text": "hi"}
    asyncio.run(save_turns(memory, "s", USER, [record], 0.0, used=Used(("m1",), "p1")))
    asyncio.run(save_turns(memory, "s", USER, [record], 0.0))
    assert memory.used == [Used(("m1",), "p1"), Used()]


class SavepointConn(LiveConn):
    """A live connection whose nested transactions are savepoints: an error inside one undoes only that block."""

    def __init__(self):
        self.savepoints = 0

    @contextlib.contextmanager
    def transaction(self):
        self.savepoints += 1
        yield self


def test_a_failed_stamp_never_costs_the_turns_their_save(monkeypatch):
    # The stamps can wait on a row the nightly compaction holds, past the live statement timeout. The turns still land.
    conn = SavepointConn()
    connections(monkeypatch, conn)
    saved = []
    monkeypatch.setattr(store, "as_user", lambda c, user_id: contextlib.nullcontext(c))
    monkeypatch.setattr(store, "append_turns", lambda c, session_id, turns: saved.extend(turns))

    def stuck(*args, **kwargs):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

    monkeypatch.setattr(store, "mark_used", stuck)
    turn = {"id": "s:t01", "speaker": "user", "text": "hi"}
    asyncio.run(PostgresMemory(SETTINGS).append("aff96a67-de52-4634-8046-6753f2e54a1c", USER, [turn], Used(("m1",), None)))
    assert saved == [turn] and conn.savepoints == 1
