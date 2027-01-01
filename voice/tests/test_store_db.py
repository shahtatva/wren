"""Database tests for the live path, run as `authenticated` so RLS applies.

Each test applies the migrations (if the database doesn't have them yet) and creates its
users inside one transaction that is always rolled back, so nothing is left behind.
They run only with WREN_DB_TESTS=1, on the local database (npx supabase@2.121.0 db start):
conftest.py refuses any other.
"""

import asyncio
import math
import os
import sys
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.memory.live import PostgresMemory, load_background, load_practice
from app.memory.store import (
    age_confirmed,
    append_turns,
    ExtractionWrite,
    SavedSession,
    WaitingSession,
    confirm_age,
    as_user,
    current_pipeline,
    delete_interview,
    delete_job,
    delete_memory,
    end_session,
    hybrid_search_many,
    insert_memories,
    list_jobs,
    load_job,
    load_knows,
    load_profile,
    load_saved_session,
    load_transcript,
    mark_asked,
    mark_superseded,
    mark_used,
    pipeline_between,
    previous_session,
    recent_feedback,
    reopen_session,
    resume_session,
    save_job,
    save_session,
    schema_ready,
    start_session,
    update_interview,
    update_memory_text,
    update_profile,
    user_exists,
    user_timezone,
    waiting_sessions,
    write_extraction,
)
from app.memory.types import (
    ExtractedMemory, FeedbackNote, InterviewFields, JobFields, KnownMemory, Knows, PipelineItem, Plan, Profile, Question,
    Source,
)
from app.voice.tuning import Tuning

pytestmark = pytest.mark.skipif(os.environ.get("WREN_DB_TESTS") != "1", reason="set WREN_DB_TESTS=1 to run database tests")

REPO = Path(__file__).resolve().parents[2]
UTC = timezone.utc
NOW = datetime(2026, 10, 16, 23, 0, tzinfo=UTC)
SEED_USER = UUID("00000000-0000-4000-8000-000000000001")  # supabase/seed.sql, and WREN_DEV_USER_ID in .env.example
SAID = [{"id": "s:t01", "speaker": "wren", "text": "Hi, I'm Wren, an AI."}]  # a session where Wren was heard


@pytest.fixture
def db(database_url):
    sys.path.insert(0, str(REPO))
    from evals.schema import split_statements

    from app.memory.store import connect

    with connect(database_url) as conn:
        with conn.transaction(force_rollback=True):
            # Every migration the project hasn't recorded yet, so a branch's new migration is tested before it's
            # pushed. With no schema at all, that's every one of them.
            # The list is read whenever it's there: a database that lacks only the newest table isn't schema_ready,
            # and would otherwise get every migration a second time.
            applied = set()
            if conn.execute("select to_regclass('supabase_migrations.schema_migrations')").fetchone()[0]:
                applied = {row[0] for row in conn.execute("select version from supabase_migrations.schema_migrations")}
            elif schema_ready(conn):
                applied = None  # pushed some other way: the schema is there, and nothing says which migrations made it
            for path in sorted((REPO / "supabase" / "migrations").glob("*.sql")):
                if applied is not None and path.name.split("_", 1)[0] not in applied:
                    for statement in split_statements(path.read_text(encoding="utf-8")):
                        conn.execute(statement)
            a, b = uuid4(), uuid4()
            for user in (a, b):
                conn.execute(
                    "insert into auth.users (id, aud, role, email) values (%s, 'authenticated', 'authenticated', %s)",
                    (user, f"{user}@example.test"),
                )
            yield conn, a, b


def vector(seed: int) -> list[float]:
    raw = [math.sin(seed * 7.13 + i * 0.37) for i in range(768)]
    norm = math.sqrt(sum(x * x for x in raw))
    return [x / norm for x in raw]


def test_schema_and_users_are_ready_inside_the_test_transaction(db):
    conn, a, _ = db
    assert schema_ready(conn) and user_exists(conn, a) and not user_exists(conn, uuid4())


def test_the_seed_gives_a_ready_dev_user_and_is_safe_to_run_twice(db):
    from evals.schema import split_statements

    conn, _, _ = db
    conn.execute("delete from auth.users where id = %s", (SEED_USER,))  # rolled back, like everything here
    for _ in range(2):
        for statement in split_statements((REPO / "supabase" / "seed.sql").read_text(encoding="utf-8")):
            conn.execute(statement)
    assert user_exists(conn, SEED_USER) and age_confirmed(conn, SEED_USER)
    with as_user(conn, SEED_USER):
        assert load_profile(conn, SEED_USER).display_name == "Sam"
        assert [item.company for _, item in current_pipeline(conn, SEED_USER)] == ["Velloway"]


def test_session_round_trip_as_user(db):
    conn, a, _ = db
    with as_user(conn, a):
        session_id = start_session(conn, a, "checkin", NOW)
        append_turns(conn, session_id, [{"id": "s:t01", "speaker": "user", "text": "hi"}])
        append_turns(conn, session_id, [{"id": "s:t02", "speaker": "wren", "text": "Hey th", "interrupted": True}])
        end_session(conn, session_id, NOW + timedelta(minutes=5))
        mode, started, transcript = load_transcript(conn, session_id)
    assert mode == "checkin" and started == NOW
    assert [t["id"] for t in transcript] == ["s:t01", "s:t02"] and transcript[1]["interrupted"] is True
    ended = conn.execute("select ended_at from public.sessions where id = %s", (session_id,)).fetchone()[0]
    assert ended == NOW + timedelta(minutes=5)
    assert conn.execute("select current_user").fetchone()[0] != "authenticated"  # as_user doesn't leak its role


def test_appending_the_same_turns_again_keeps_one_copy(db):
    conn, a, _ = db
    first = [{"id": "s:t01", "speaker": "user", "text": "hi"}, {"id": "s:t02", "speaker": "wren", "text": "Hey."}]
    with as_user(conn, a):
        session_id = start_session(conn, a, "checkin", NOW)
        append_turns(conn, session_id, first)
        append_turns(conn, session_id, first)  # a retry after the first write had landed
        append_turns(conn, session_id, [first[1], {"id": "s:t03", "speaker": "user", "text": "Friday."}])
        _, _, transcript = load_transcript(conn, session_id)
    assert [t["id"] for t in transcript] == ["s:t01", "s:t02", "s:t03"]


def test_a_statement_timeout_cancels_a_slow_query(database_url):
    from app.memory.store import connect

    with connect(database_url, statement_timeout_ms=200) as conn:
        with pytest.raises(psycopg.errors.QueryCanceled):
            conn.execute("select pg_sleep(1)")


def test_a_session_that_began_with_memory_off_is_saved_under_its_own_id(db):
    conn, a, b = db
    session_id = uuid4()
    turns = [
        {"id": f"{session_id}:t01", "speaker": "wren", "text": "Hi, I'm Wren, an AI."},
        {"id": f"{session_id}:t02", "speaker": "user", "text": "My Sprout screen is Thursday."},
    ]
    with as_user(conn, a):
        save_session(conn, session_id, a, "checkin", NOW, turns[:1])
        save_session(conn, session_id, a, "checkin", NOW, turns)  # again, from a second connection, a turn later
        assert load_transcript(conn, session_id) == ("checkin", NOW, turns)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with as_user(conn, b):
            save_session(conn, uuid4(), a, "checkin", NOW, turns)


def test_rls_hides_other_users_sessions(db):
    conn, a, b = db
    with as_user(conn, a):
        session_id = start_session(conn, a, "checkin", NOW)
    with as_user(conn, b):
        assert load_transcript(conn, session_id) is None
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with as_user(conn, b):
            start_session(conn, a, "checkin", NOW)


def test_profile_pipeline_and_last_session(db):
    conn, a, _ = db
    conn.execute(
        "insert into public.profiles (user_id, display_name, summary, target_roles, timezone) "
        "values (%s, 'Maya', 'MS in Information Management', '{BDR}', 'America/New_York')",
        (a,),
    )
    insert = (
        "insert into public.pipeline (user_id, company, role, stage, next_date, next_time) "
        "values (%s, %s, %s, %s, %s, %s) returning id"
    )
    sprout = conn.execute(insert, (a, "Sprout Social", "BDR", "recruiter screen", date(2026, 10, 19), time(11, 0))).fetchone()[0]
    conn.execute(insert, (a, "Corvid Labs", None, "panel", date(2026, 10, 30), None))
    old = conn.execute(insert, (a, "Sprout Social", "BDR", "recruiter screen", date(2026, 10, 17), time(14, 0))).fetchone()[0]
    conn.execute("update public.pipeline set superseded_by = %s where id = %s", (sprout, old))
    for started in (datetime(2026, 10, 10, 18, tzinfo=UTC), datetime(2026, 10, 14, 18, tzinfo=UTC)):
        conn.execute(
            "insert into public.sessions (user_id, mode, started_at, transcript) values (%s, 'checkin', %s, %s)",
            (a, started, Jsonb(SAID)),
        )

    with as_user(conn, a):
        profile = load_profile(conn, a)
        upcoming = pipeline_between(conn, a, date(2026, 10, 16), date(2026, 10, 23))
        last = previous_session(conn, a, before=NOW)
    assert profile == Profile("Maya", "MS in Information Management", ("BDR",), "America/New_York")
    assert [(e.company, e.next_date, e.next_time) for e in upcoming] == [("Sprout Social", date(2026, 10, 19), time(11, 0))]
    assert last == (datetime(2026, 10, 14, 18, tzinfo=UTC), None)


CALLS = JobFields("Sprout Social", "BDR", "recruiter_screen", "Call offices all day.")
CALLS_PLAN = Plan("You'd call offices all day.", tuple(Question(f"Question {n}?", f"Part {n}.") for n in range(1, 5)))


def test_a_job_keeps_its_plan_until_its_rewritten(db):
    conn, a, _ = db
    with as_user(conn, a):
        job = save_job(conn, a, CALLS, CALLS_PLAN)
        assert (job.fields, job.summary, job.questions) == (CALLS, CALLS_PLAN.summary, CALLS_PLAN.questions)
        assert load_job(conn, a, UUID(job.id)) == job and list_jobs(conn, a) == [job]
        assert list_jobs(conn, a, descriptions=False) == [replace(job, fields=replace(CALLS, description=""))]
        changed = save_job(conn, a, replace(CALLS, role="AE"), None, job_id=UUID(job.id))
        assert (changed.id, changed.fields.role, changed.summary, changed.questions) == (job.id, "AE", None, ())
        assert delete_job(conn, a, UUID(job.id)) is True and delete_job(conn, a, UUID(job.id)) is False


def test_jobs_are_listed_newest_first(db):
    conn, a, _ = db
    with as_user(conn, a):
        older, newer = (save_job(conn, a, replace(CALLS, company=name), None) for name in ("Older", "Newer"))
    # both rows were made in this one transaction, so they'd share a created_at
    conn.execute("update public.jobs set created_at = created_at - interval '1 day' where id = %s", (older.id,))
    with as_user(conn, a):
        assert [job.id for job in list_jobs(conn, a)] == [newer.id, older.id]


def test_rls_hides_other_users_jobs(db):
    conn, a, b = db
    with as_user(conn, a):
        job = save_job(conn, a, CALLS, CALLS_PLAN)
    with as_user(conn, b):  # no user id in the SQL: only the policy can hide the row
        assert conn.execute("select count(*) from public.jobs").fetchone()[0] == 0
        assert conn.execute("update public.jobs set role = 'x'").rowcount == 0
        assert conn.execute("delete from public.jobs").rowcount == 0
        assert save_job(conn, b, CALLS, None, job_id=UUID(job.id)) is None
        assert load_job(conn, b, UUID(job.id)) is None and delete_job(conn, b, UUID(job.id)) is False
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with as_user(conn, b):
            save_job(conn, a, CALLS, None)
    with as_user(conn, a):
        assert load_job(conn, a, UUID(job.id)) == job


def test_one_read_finds_every_interview_ahead(db):
    conn, a, _ = db
    today = date(2026, 10, 16)
    insert = "insert into public.pipeline (user_id, company, stage, next_date) values (%s, %s, 'recruiter screen', %s)"
    for company, day in (("Yesterday", today - timedelta(days=1)), ("No date", None), ("Next month", today + timedelta(days=30))):
        conn.execute(insert, (a, company, day))
    with as_user(conn, a):
        assert [e.company for e in pipeline_between(conn, a, today, None, undated=True)] == ["Next month", "No date"]
        assert [e.company for e in pipeline_between(conn, a, today, None)] == ["Next month"]


def _session(conn, user, day, summary=None, transcript=SAID):
    query = (
        "insert into public.sessions (user_id, mode, started_at, summary, transcript) "
        "values (%s, 'checkin', %s, %s, %s) returning id"
    )
    return conn.execute(query, (user, datetime(2026, 10, day, 18, tzinfo=UTC), summary, Jsonb(transcript))).fetchone()[0]


def _memory(conn, user, session_id, text, kind="feedback"):
    return insert_memories(conn, user, session_id, [ExtractedMemory(kind, text, (), 3, ())], [vector(len(text))])[0]


def test_recent_feedback_is_current_newest_first_and_capped(db):
    conn, a, b = db
    for day in (8, 10, 12):
        _memory(conn, a, _session(conn, a, day), f"feedback from the {day}th")
    latest = _session(conn, a, 14)
    kept, old = _memory(conn, a, latest, "feedback from the 14th"), _memory(conn, a, latest, "an older version")
    conn.execute("update public.memories set superseded_by = %s where id = %s", (kept, old))
    _memory(conn, a, latest, "a story", kind="story")
    _memory(conn, b, _session(conn, b, 15), "b's feedback")
    with as_user(conn, a):
        notes = recent_feedback(conn, a, 3)
    assert [n.text for n in notes] == ["feedback from the 14th", "feedback from the 12th", "feedback from the 10th"]
    assert notes[0].at == datetime(2026, 10, 14, 18, tzinfo=UTC)
    with as_user(conn, b):
        assert recent_feedback(conn, a, 3) == []


def test_feedback_whose_session_is_gone_is_dated_by_when_it_was_saved(db):
    conn, a, _ = db
    memory = _memory(conn, a, _session(conn, a, 9), "Leads with a number")
    saved = datetime(2026, 10, 9, 20, tzinfo=UTC)
    conn.execute("update public.memories set source_session = null, created_at = %s where id = %s", (saved, memory))
    with as_user(conn, a):
        assert recent_feedback(conn, a, 3) == [FeedbackNote("Leads with a number", saved)]


def test_previous_session_brings_its_summary_and_never_an_older_one(db):
    conn, a, _ = db
    _session(conn, a, 10, "The user practiced the churn story.")
    _session(conn, a, 14)
    with as_user(conn, a):
        assert previous_session(conn, a, before=NOW) == (datetime(2026, 10, 14, 18, tzinfo=UTC), None)
        assert previous_session(conn, a, before=datetime(2026, 10, 12, tzinfo=UTC)) == (
            datetime(2026, 10, 10, 18, tzinfo=UTC), "The user practiced the churn story.")
        assert previous_session(conn, a, before=datetime(2026, 10, 1, tzinfo=UTC)) is None


def test_a_session_where_wren_was_never_heard_isnt_the_previous_one(db):
    conn, a, b = db
    _session(conn, a, 10)
    _session(conn, a, 12, transcript=[])  # left before the opening's first word
    _session(conn, a, 14, transcript=[{"id": "s:t01", "speaker": "user", "text": "Hello?"}])  # no reply was heard
    _session(conn, b, 14, transcript=[])
    with as_user(conn, a):
        assert previous_session(conn, a, before=NOW) == (datetime(2026, 10, 10, 18, tzinfo=UTC), None)
    with as_user(conn, b):  # so b's next session is still the first, where Wren says it's an AI
        assert previous_session(conn, b, before=NOW) is None


def test_the_session_loads_the_opener_facts_with_the_pipeline_split_at_today(db):
    conn, a, _ = db
    conn.execute(
        "insert into public.profiles (user_id, display_name, summary, target_roles, timezone) "
        "values (%s, 'Maya', '', '{BDR}', 'America/New_York')", (a,),
    )
    insert = "insert into public.pipeline (user_id, company, stage, next_date) values (%s, %s, 'recruiter screen', %s)"
    for company, day in (("Too Old", 8), ("Velloway Analytics", 14), ("Quillbase", 16), ("Sprout Social", 19), ("Too Far", 24)):
        conn.execute(insert, (a, company, date(2026, 10, day)))
    _memory(conn, a, _session(conn, a, 14, "The user practiced the churn story."), "Leads with a number")
    with as_user(conn, a):
        background = load_background(conn, a, "UTC", NOW, NOW, Tuning())  # NOW is October 16, 7 pm in New York
    assert [e.company for e in background.pipeline] == ["Quillbase", "Sprout Social"]
    assert [e.company for e in background.recent] == ["Velloway Analytics", "Quillbase"]
    assert background.last_session_at == datetime(2026, 10, 14, 18, tzinfo=UTC)
    assert background.last_summary == "The user practiced the churn story."
    assert [n.text for n in background.feedback] == ["Leads with a number"]


def test_the_session_loads_saved_jobs_and_every_upcoming_interview(db):
    conn, a, _ = db
    insert = "insert into public.pipeline (user_id, company, stage, next_date) values (%s, %s, %s, %s)"
    for company, stage, when in (
        ("Sprout Social", "recruiter screen", date(2026, 10, 19)), ("In A Month", "panel", date(2026, 11, 15)),
        ("Undated", "applied", None), ("Passed", "recruiter screen", date(2026, 10, 14)), ("Over", "rejected", date(2026, 10, 20)),
    ):
        conn.execute(insert, (a, company, stage, when))
    with as_user(conn, a):
        job = save_job(conn, a, CALLS, CALLS_PLAN)
        background = load_background(conn, a, "UTC", NOW, NOW, Tuning())
    assert background.jobs == (replace(job, fields=replace(CALLS, description="")),)
    assert [e.company for e in background.interviews] == ["Sprout Social", "In A Month", "Undated"]
    assert [e.company for e in background.pipeline] == ["Sprout Social", "Over"]  # Wren's prompt keeps its seven days
    assert [e.company for e in background.recent] == ["Passed"]


def test_the_practice_page_lists_jobs_whole_and_interviews_from_today_where_they_are(db):
    conn, a, b = db
    conn.execute(
        "insert into public.profiles (user_id, display_name, summary, target_roles, timezone) "
        "values (%s, 'Maya', '', '{BDR}', 'America/New_York')", (a,),
    )
    insert = "insert into public.pipeline (user_id, company, stage, next_date) values (%s, %s, %s, %s)"
    for user, company, stage, when in (
        (a, "Undated", "applied", None), (a, "Later", "panel", date(2026, 11, 15)), (a, "Over", "rejected", date(2026, 10, 20)),
        (a, "Today", "recruiter screen", date(2026, 10, 16)), (a, "Yesterday", "recruiter screen", date(2026, 10, 15)),
        (b, "B's", "panel", date(2026, 10, 20)),
    ):
        conn.execute(insert, (user, company, stage, when))
    with as_user(conn, a):
        job = save_job(conn, a, CALLS, CALLS_PLAN)
        practice = load_practice(conn, a, datetime(2026, 10, 17, 2, 0, tzinfo=UTC))  # still October 16 in New York
    assert practice.jobs == (job,) and [e.company for e in practice.interviews] == ["Today", "Later", "Undated"]
    assert all(entry.id for entry in practice.interviews)


def test_live_search_matches_owner_search(db):
    conn, a, b = db
    session_a = conn.execute("insert into public.sessions (user_id, mode) values (%s, 'checkin') returning id", (a,)).fetchone()[0]
    session_b = conn.execute("insert into public.sessions (user_id, mode) values (%s, 'checkin') returning id", (b,)).fetchone()[0]
    texts = ["Led the consulting-club churn project", "Sprout screen moved to Monday", "Nervous before panels"]
    memories = [ExtractedMemory("story", t, (), 3, (f"s:t0{i}",)) for i, t in enumerate(texts)]
    insert_memories(conn, a, session_a, memories, [vector(i) for i in range(3)])
    insert_memories(conn, b, session_b, [ExtractedMemory("story", "B's churn story", (), 3, ("b:t01",))], [vector(1)])

    question = (["churn project"], [vector(0)], 5)
    owner = hybrid_search_many(conn, a, *question)
    with as_user(conn, a):
        live = hybrid_search_many(conn, a, *question)
    with as_user(conn, b):
        other = hybrid_search_many(conn, a, *question)  # b asking for a's memories
    assert live[0] and [h.id for h in live[0]] == [h.id for h in owner[0]]
    assert "B's churn story" not in [h.text for h in live[0]]
    assert other == [[]]


def test_age_confirmation_round_trip_as_user(db):
    conn, a, b = db
    first, later = NOW, NOW + timedelta(days=1)
    with as_user(conn, a):
        assert age_confirmed(conn, a) is False  # no profile row yet
        confirm_age(conn, a, first, "America/Chicago")
        assert age_confirmed(conn, a) is True
        assert load_profile(conn, a).timezone == "America/Chicago"  # a new row takes the browser's zone
        confirm_age(conn, a, later, "Asia/Tokyo")
        row = conn.execute("select age_confirmed_at, timezone from public.profiles where user_id = %s", (a,)).fetchone()
        assert row == (first, "America/Chicago")  # the first confirmation and the zone stay
    with as_user(conn, b):
        assert age_confirmed(conn, a) is False  # RLS: another user's row is invisible
        conn.execute("insert into public.profiles (user_id, timezone) values (%s, 'Europe/London')", (b,))
        confirm_age(conn, b, first, "America/Chicago")
        assert age_confirmed(conn, b) is True and load_profile(conn, b).timezone == "Europe/London"


def _mock_session(conn, user, day):
    query = "insert into public.sessions (user_id, mode, started_at) values (%s, 'mock', %s) returning id"
    return conn.execute(query, (user, datetime(2026, 10, day, 18, tzinfo=UTC))).fetchone()[0]


def _interview(conn, user, day, *, session=None):
    query = (
        "insert into public.pipeline (user_id, company, role, stage, next_date, next_time, source_session) "
        "values (%s, 'Sprout Social', 'BDR', 'recruiter screen', %s, '14:00', %s) returning id"
    )
    return conn.execute(query, (user, date(2026, 11, day), session)).fetchone()[0]


def _count(conn, table, user):
    return conn.execute(f"select count(*) from public.{table} where user_id = %s", (user,)).fetchone()[0]


def test_knows_lists_current_memories_newest_first_with_their_sources(db):
    conn, a, _ = db
    checkin, mock = _session(conn, a, 8), _mock_session(conn, a, 12)
    story = _memory(conn, a, checkin, "The user cut weekly reporting from two days to four hours.", kind="story")
    feedback = _memory(conn, a, mock, "The user ends the consulting story on the result.")
    old = _memory(conn, a, mock, "The user rambles in the consulting story.")
    mark_superseded(conn, old, feedback)
    vibe = _memory(conn, a, checkin, "The user felt good after the Brightline call.", kind="vibe")
    conn.execute("update public.memories set source_session = null where id = %s", (vibe,))
    saved = conn.execute("select created_at from public.memories where id = %s", (vibe,)).fetchone()[0]
    with as_user(conn, a):
        knows = load_knows(conn, a)
    assert [m.id for m in knows.memories] == [str(vibe), str(feedback), str(story)]  # a row with no session dates from when it was saved
    assert [m.source for m in knows.memories] == [
        Source(None, saved),
        Source("mock", datetime(2026, 10, 12, 18, tzinfo=UTC)),
        Source("checkin", datetime(2026, 10, 8, 18, tzinfo=UTC)),
    ]


def test_knows_lists_each_interview_once_with_its_older_dates_newest_first(db):
    conn, a, _ = db
    checkin = _session(conn, a, 10)
    first, second, current = _interview(conn, a, 12), _interview(conn, a, 13), _interview(conn, a, 14, session=checkin)
    conn.execute("update public.pipeline set superseded_by = %s where id = %s", (second, first))
    conn.execute("update public.pipeline set superseded_by = %s where id = %s", (current, second))
    with as_user(conn, a):
        (interview,) = load_knows(conn, a).pipeline
    assert interview.id == str(current)
    assert interview.fields == InterviewFields("Sprout Social", "BDR", "recruiter screen", date(2026, 11, 14), time(14, 0), None)
    assert interview.source == Source("checkin", datetime(2026, 10, 10, 18, tzinfo=UTC))
    assert interview.moved_from == ((date(2026, 11, 13), time(14, 0)), (date(2026, 11, 12), time(14, 0)))


def test_knows_without_a_profile_is_in_utc(db):
    conn, a, _ = db
    with as_user(conn, a):
        assert load_knows(conn, a) == Knows("UTC", None, (), ())


def test_editing_a_memory_changes_its_text_embedding_and_search_terms_only(db):
    conn, a, _ = db
    mid = _memory(conn, a, _session(conn, a, 8), "The user rambles about Sprout.")
    with as_user(conn, a):
        edited = update_memory_text(conn, a, mid, "The user opens with Brightline's product.", vector(99))
    kind, importance, entities, found, embedding = conn.execute(
        "select kind, importance, entities, tsv @@ plainto_tsquery('english', 'brightline'), embedding::text "
        "from public.memories where id = %s", (mid,),
    ).fetchone()
    assert edited == KnownMemory(
        str(mid), "feedback", "The user opens with Brightline's product.", Source("checkin", datetime(2026, 10, 8, 18, tzinfo=UTC))
    )
    assert (kind, importance, entities, found) == ("feedback", 3, [], True)
    assert math.isclose(float(embedding.strip("[]").split(",")[0]), vector(99)[0], rel_tol=1e-5)


def test_a_superseded_or_unknown_memory_cant_be_edited(db):
    conn, a, _ = db
    s = _session(conn, a, 8)
    old, new = _memory(conn, a, s, "Old claim."), _memory(conn, a, s, "New claim.")
    mark_superseded(conn, old, new)
    with as_user(conn, a):
        assert update_memory_text(conn, a, old, "Changed.", vector(1)) is None
        assert update_memory_text(conn, a, uuid4(), "Changed.", vector(1)) is None
    assert conn.execute("select text from public.memories where id = %s", (old,)).fetchone()[0] == "Old claim."


def test_deleting_a_memory_takes_its_older_versions_and_nothing_else(db):
    conn, a, _ = db
    s = _session(conn, a, 8)
    oldest, old, current, other = (_memory(conn, a, s, text) for text in ("Oldest.", "Old.", "Current.", "Other."))
    mark_superseded(conn, oldest, old)
    mark_superseded(conn, old, current)
    with as_user(conn, a):
        assert delete_memory(conn, a, current) is True
        assert [m.id for m in load_knows(conn, a).memories] == [str(other)]
    assert _count(conn, "memories", a) == 1


def test_a_superseded_memory_cant_be_deleted_on_its_own(db):
    conn, a, _ = db
    s = _session(conn, a, 8)
    old, new = _memory(conn, a, s, "Old."), _memory(conn, a, s, "New.")
    mark_superseded(conn, old, new)
    with as_user(conn, a):
        assert delete_memory(conn, a, old) is False
    assert _count(conn, "memories", a) == 2


def test_editing_an_interview_corrects_it_in_place(db):
    conn, a, _ = db
    old, current = _interview(conn, a, 13), _interview(conn, a, 14)
    conn.execute("update public.pipeline set superseded_by = %s where id = %s", (current, old))
    fields = InterviewFields("Sprout Social", None, "panel", date(2026, 11, 21), time(9, 30), "Bring the deck.")
    with as_user(conn, a):
        edited = update_interview(conn, a, current, fields)
        assert update_interview(conn, a, old, fields) is None
    assert (edited.id, edited.fields) == (str(current), fields)
    assert edited.moved_from == ((date(2026, 11, 13), time(14, 0)),)
    assert _count(conn, "pipeline", a) == 2  # a correction, not a new version


def test_deleting_an_interview_takes_its_history(db):
    conn, a, _ = db
    old, current = _interview(conn, a, 13), _interview(conn, a, 14)
    conn.execute("update public.pipeline set superseded_by = %s where id = %s", (current, old))
    with as_user(conn, a):
        assert delete_interview(conn, a, old) is False
        assert delete_interview(conn, a, current) is True
    assert _count(conn, "pipeline", a) == 0


def test_a_profile_edit_changes_only_the_fields_it_names(db):
    conn, a, _ = db
    confirm_age(conn, a, NOW, "America/Chicago")
    with as_user(conn, a):
        update_profile(conn, a, {"summary": "MS in Information Management"})
        named = update_profile(conn, a, {"display_name": "Maya", "target_roles": ["BDR", "Analyst"]})
        cleared = update_profile(conn, a, {"display_name": None})
        assert age_confirmed(conn, a)
    assert named == Profile("Maya", "MS in Information Management", ("BDR", "Analyst"), "America/Chicago")
    assert cleared == Profile(None, "MS in Information Management", ("BDR", "Analyst"), "America/Chicago")


def test_a_profile_edit_without_a_profile_creates_one(db):
    conn, a, _ = db
    with as_user(conn, a):
        assert update_profile(conn, a, {"summary": "Career changer"}) == Profile(None, "Career changer", (), "UTC")


def test_knows_reads_and_changes_only_the_callers_rows(db):
    conn, a, b = db
    memory, interview = _memory(conn, a, _session(conn, a, 8), "A's memory."), _interview(conn, a, 14)
    with as_user(conn, b):
        assert load_knows(conn, b) == Knows("UTC", None, (), ())
        for user in (b, a):  # b's own id, then a's id under b's sign-in: RLS still hides a's rows
            assert update_memory_text(conn, user, memory, "Taken.", vector(2)) is None
            assert delete_memory(conn, user, memory) is False
            assert update_interview(conn, user, interview, InterviewFields("X", None, "panel", None, None, None)) is None
            assert delete_interview(conn, user, interview) is False
    assert conn.execute("select text from public.memories where id = %s", (memory,)).fetchone()[0] == "A's memory."
    assert _count(conn, "pipeline", a) == 1



# ---------- session-end extraction ----------

TALK = [{"id": "x:t01", "speaker": "wren", "text": "Hi, I'm Wren, an AI."},
        {"id": "x:t02", "speaker": "user", "text": "I built a chatbot for a revenue cycle company."}]


def _talk(conn, user, *, started=NOW, ended=None, transcript=TALK, extracted=None, mode="checkin"):
    query = (
        "insert into public.sessions (user_id, mode, started_at, ended_at, transcript, extracted_at) "
        "values (%s, %s, %s, %s, %s, %s) returning id"
    )
    return conn.execute(query, (user, mode, started, ended, Jsonb(transcript), extracted)).fetchone()[0]


def _session_row(conn, session_id):
    return conn.execute(
        "select summary, extracted_at, ended_at from public.sessions where id = %s", (session_id,)
    ).fetchone()


def _sprout(*turns, replaces="P1", day="2026-10-23", at="11:00") -> PipelineItem:
    return PipelineItem("Sprout Social", "BDR", "recruiter screen", day, at, "", turns, replaces)


STORY = ExtractedMemory("story", "The user built a chatbot for a revenue cycle company.", ("chatbot",), 5, ("x:t02",))


def test_waiting_sessions_finds_only_quiet_unextracted_sessions_with_a_user_turn(db):
    conn, a, b = db
    wren_only = TALK[:1]
    quiet = _talk(conn, a, started=NOW - timedelta(minutes=30), ended=NOW - timedelta(minutes=6))
    _talk(conn, a, started=NOW - timedelta(minutes=20), ended=NOW - timedelta(minutes=1))  # still settling
    _talk(conn, a, started=NOW - timedelta(minutes=40), ended=NOW - timedelta(minutes=30), extracted=NOW)
    _talk(conn, a, started=NOW - timedelta(minutes=35), ended=NOW - timedelta(minutes=30), transcript=wren_only)
    unended = _talk(conn, b, started=NOW - timedelta(minutes=51))  # the server died before ended_at: the 45-minute cap
    _talk(conn, b, started=NOW - timedelta(minutes=45))  # unended and inside the cap plus five quiet minutes
    found = [w for w in waiting_sessions(conn, NOW - timedelta(minutes=5), 2700.0) if w.user_id in (a, b)]
    assert found == [
        WaitingSession(unended, b, NOW - timedelta(minutes=51)),
        WaitingSession(quiet, a, NOW - timedelta(minutes=30)),
    ]


def test_waiting_sessions_since_leaves_out_sessions_that_started_earlier(db):
    conn, a, _ = db
    older = _talk(conn, a, started=NOW - timedelta(days=30), ended=NOW - timedelta(days=30))
    newer = _talk(conn, a, started=NOW - timedelta(minutes=30), ended=NOW - timedelta(minutes=6))
    quiet = NOW - timedelta(minutes=5)
    everything = [w.id for w in waiting_sessions(conn, quiet, 2700.0) if w.user_id == a]
    recent = [w.id for w in waiting_sessions(conn, quiet, 2700.0, since=NOW - timedelta(days=1)) if w.user_id == a]
    assert everything == [older, newer]
    assert recent == [newer]


def test_saved_session_pipeline_and_time_zone_load_as_the_user(db):
    conn, a, _ = db
    session_id = _talk(conn, a, mode="checkin")
    later, sooner = _interview(conn, a, 20), _interview(conn, a, 14)
    conn.execute("update public.pipeline set next_time = null, notes = 'panel of four' where id = %s", (later,))
    undated = conn.execute(
        "insert into public.pipeline (user_id, company, stage) values (%s, 'Corvid Labs', 'applied') returning id", (a,)
    ).fetchone()[0]
    with as_user(conn, a):
        saved = load_saved_session(conn, session_id)
        pipeline = current_pipeline(conn, a)
        assert user_timezone(conn, a) == "UTC"  # no profile yet
        conn.execute("insert into public.profiles (user_id, timezone) values (%s, 'America/Chicago')", (a,))
        assert user_timezone(conn, a) == "America/Chicago"
    assert saved == SavedSession(session_id, a, "checkin", NOW, TALK, False, saved.version)
    assert saved.version  # the row's version, so the write can tell whether anything touched the session since
    assert [row_id for row_id, _ in pipeline] == [sooner, later, undated]
    assert pipeline[1][1] == PipelineItem("Sprout Social", "BDR", "recruiter screen", "2026-11-20", "", "panel of four", (), None)
    assert pipeline[2][1] == PipelineItem("Corvid Labs", "", "applied", "", "", "", (), None)


def test_write_extraction_saves_everything_as_the_user(db):
    conn, a, _ = db
    session_id = _talk(conn, a, ended=NOW)
    booked = _interview(conn, a, 19)
    write = ExtractionWrite([STORY], [vector(1)], [(_sprout("x:t02"), booked)], "The user practiced the chatbot story.")
    with as_user(conn, a):
        assert write_extraction(conn, a, session_id, 2, write, NOW + timedelta(minutes=6)) is True
        knows = load_knows(conn, a)
    memory = conn.execute(
        "select kind, text, entities, importance, source_session, source_turns from public.memories where user_id = %s", (a,)
    ).fetchone()
    assert memory == ("story", STORY.text, ["chatbot"], 5, session_id, ["x:t02"])
    new = conn.execute(
        "select id, next_date, next_time, source_session from public.pipeline where user_id = %s and superseded_by is null", (a,)
    ).fetchall()
    assert [(d, t, s) for _, d, t, s in new] == [(date(2026, 10, 23), time(11, 0), session_id)]
    assert conn.execute("select superseded_by from public.pipeline where id = %s", (booked,)).fetchone()[0] == new[0][0]
    assert _session_row(conn, session_id)[:2] == ("The user practiced the chatbot story.", NOW + timedelta(minutes=6))
    (interview,) = knows.pipeline
    assert interview.moved_from == ((date(2026, 11, 19), time(14, 0)),)
    assert [m.text for m in knows.memories] == [STORY.text]


def test_write_refuses_a_session_that_grew(db):
    conn, a, _ = db
    session_id = _talk(conn, a)
    booked = _interview(conn, a, 19)
    write = ExtractionWrite([STORY], [vector(1)], [(_sprout("x:t02"), booked)], "A summary.")
    with as_user(conn, a):
        assert write_extraction(conn, a, session_id, 1, write, NOW) is False  # it read one turn; two are saved now
    assert _count(conn, "memories", a) == 0 and _count(conn, "pipeline", a) == 1
    assert _session_row(conn, session_id)[:2] == (None, None)


def test_write_refuses_an_extracted_session(db):
    conn, a, _ = db
    session_id = _talk(conn, a, extracted=NOW)
    with as_user(conn, a):
        assert write_extraction(conn, a, session_id, 2, ExtractionWrite([STORY], [vector(1)], [], "Again."), NOW) is False
    assert _count(conn, "memories", a) == 0
    assert _session_row(conn, session_id)[:2] == (None, NOW)


def test_an_empty_write_marks_the_session_extracted(db):
    conn, a, _ = db
    session_id = _talk(conn, a, transcript=TALK[:1])
    with as_user(conn, a):
        assert write_extraction(conn, a, session_id, 1, ExtractionWrite([], [], [], None), NOW) is True
    assert _session_row(conn, session_id)[:2] == (None, NOW)


def test_two_items_replacing_one_row_chain_their_supersession(db):
    conn, a, _ = db
    session_id = _talk(conn, a)
    booked = _interview(conn, a, 19)
    moved, moved_again = _sprout("x:t02", day="2026-10-22"), _sprout("x:t02", day="2026-10-24")
    with as_user(conn, a):
        assert write_extraction(conn, a, session_id, 2, ExtractionWrite([], [], [(moved, booked), (moved_again, booked)], None), NOW)
        (interview,) = load_knows(conn, a).pipeline
    assert interview.fields.next_date == date(2026, 10, 24)
    assert interview.moved_from == ((date(2026, 10, 22), time(11, 0)), (date(2026, 11, 19), time(14, 0)))


def test_a_replaced_row_the_owner_deleted_just_adds_the_new_row(db):
    conn, a, _ = db
    session_id = _talk(conn, a)
    booked = _interview(conn, a, 19)
    with as_user(conn, a):
        assert delete_interview(conn, a, booked)
        assert write_extraction(conn, a, session_id, 2, ExtractionWrite([], [], [(_sprout("x:t02"), booked)], None), NOW)
        (interview,) = load_knows(conn, a).pipeline
    assert interview.fields.next_date == date(2026, 10, 23) and interview.moved_from == ()


def test_a_date_or_time_that_isnt_real_is_stored_empty(db):
    conn, a, _ = db
    session_id = _talk(conn, a)
    item = _sprout("x:t02", replaces=None, day="2026-02-30", at="25:00")
    with as_user(conn, a):
        assert write_extraction(conn, a, session_id, 2, ExtractionWrite([], [], [(item, None)], None), NOW)
    assert conn.execute("select next_date, next_time from public.pipeline where user_id = %s", (a,)).fetchone() == (None, None)


def test_rls_refuses_writing_another_users_session(db):
    conn, a, b = db
    session_id = _talk(conn, a)
    booked = _interview(conn, a, 19)
    write = ExtractionWrite([STORY], [vector(1)], [(_sprout("x:t02"), booked)], "Taken.")
    with as_user(conn, b):
        assert write_extraction(conn, b, session_id, 2, write, NOW) is False
        assert write_extraction(conn, a, session_id, 2, write, NOW) is False  # a's id under b's sign-in
    assert _count(conn, "memories", a) + _count(conn, "memories", b) == 0
    assert _count(conn, "pipeline", b) == 0
    assert conn.execute("select superseded_by from public.pipeline where id = %s", (booked,)).fetchone()[0] is None
    assert _session_row(conn, session_id)[:2] == (None, None)


def test_an_extracted_session_is_not_loaded_for_resume(db):
    conn, a, _ = db
    session_id = _talk(conn, a, extracted=NOW)
    with as_user(conn, a):
        assert load_transcript(conn, session_id) is None
        assert load_saved_session(conn, session_id).extracted is True


def test_reopen_clears_ended_at(db):
    conn, a, _ = db
    session_id = _talk(conn, a, ended=NOW)
    with as_user(conn, a):
        reopen_session(conn, session_id)
    assert _session_row(conn, session_id)[2] is None


def test_write_refuses_a_session_touched_since_it_was_read(db):
    # A resume that hasn't saved a turn yet leaves the length as it was, so the length alone can't see it.
    conn, a, _ = db
    session_id = _talk(conn, a, ended=NOW)
    with as_user(conn, a):
        read = load_saved_session(conn, session_id)
    with as_user(conn, a):
        reopen_session(conn, session_id)
    with as_user(conn, a):
        write = ExtractionWrite([STORY], [vector(1)], [], "A summary.")
        assert write_extraction(conn, a, session_id, 2, write, NOW, version=read.version) is False
        assert write_extraction(conn, a, session_id, 2, write, NOW, version=load_saved_session(conn, session_id).version)


def test_a_resumed_session_is_reopened_so_an_extraction_read_before_it_cant_land(db):
    conn, a, _ = db
    session_id = _talk(conn, a, ended=NOW)
    with as_user(conn, a):
        read = load_saved_session(conn, session_id)
    memory = PostgresMemory(None)
    memory._run = lambda work: work(conn)  # the test's connection and transaction, not a new one
    resumed, _, turns = asyncio.run(memory.open_session(a, "checkin", "UTC", str(session_id), NOW + timedelta(minutes=6)))
    assert resumed == str(session_id) and len(turns) == 2
    assert _session_row(conn, session_id)[2] is None  # ended_at cleared
    with as_user(conn, a):
        assert write_extraction(conn, a, session_id, 2, ExtractionWrite([], [], [], None), NOW, version=read.version) is False


def test_a_write_that_fails_partway_leaves_nothing(db):
    conn, a, _ = db
    session_id = _talk(conn, a)
    broken = PipelineItem(None, "BDR", "recruiter screen", "", "", "", ("x:t02",), None)  # company is not null
    with pytest.raises(psycopg.errors.NotNullViolation):
        with as_user(conn, a):
            write_extraction(conn, a, session_id, 2, ExtractionWrite([STORY], [vector(1)], [(broken, None)], "A summary."), NOW)
    assert _count(conn, "memories", a) == 0 and _count(conn, "pipeline", a) == 0
    assert _session_row(conn, session_id)[:2] == (None, None)


def test_resume_session_reopens_only_an_unextracted_session(db):
    # One statement: a resume that lands while the job's write holds the row waits for it, then sees it extracted.
    conn, a, b = db
    live, done = _talk(conn, a, ended=NOW), _talk(conn, a, ended=NOW, extracted=NOW)
    with as_user(conn, a):
        assert resume_session(conn, live) == ("checkin", NOW, TALK)
        assert resume_session(conn, done) is None
    with as_user(conn, b):
        assert resume_session(conn, live) is None  # not b's
    assert _session_row(conn, live)[2] is None and _session_row(conn, done)[2] == NOW


def test_knows_is_saving_only_for_a_recently_ended_unextracted_session(db):
    conn, a, b = db
    now = conn.execute("select now()").fetchone()[0]  # the test's transaction time, which now() in SQL reads

    def saving(user):
        with as_user(conn, user):
            return load_knows(conn, user, saving_window_s=600.0).saving

    assert saving(a) is False  # no session at all
    _talk(conn, a, started=now - timedelta(minutes=40))  # still open: ended_at is null
    _talk(conn, a, started=now - timedelta(minutes=30), ended=now - timedelta(minutes=11))  # ended too long ago
    _talk(conn, a, started=now - timedelta(minutes=9), ended=now - timedelta(minutes=1), extracted=now)  # done
    _talk(conn, a, started=now - timedelta(minutes=9), ended=now - timedelta(minutes=1), transcript=TALK[:1])  # Wren only
    assert saving(a) is False
    _talk(conn, b, started=now - timedelta(minutes=9), ended=now - timedelta(minutes=1))
    assert saving(a) is False and saving(b) is True  # b's session isn't a's
    _talk(conn, a, started=now - timedelta(minutes=5), ended=now - timedelta(minutes=1))
    assert saving(a) is True
    with as_user(conn, a):
        assert load_knows(conn, a).saving is False  # no window given: never saving


def _last_used(conn, memory_id):
    return conn.execute("select last_used_at from public.memories where id = %s", (memory_id,)).fetchone()[0]


def test_mark_used_stamps_only_the_users_own_current_memories(db):
    conn, a, b = db
    mine, other_mine = _memory(conn, a, _session(conn, a, 8), "mine"), _memory(conn, a, _session(conn, a, 9), "not used")
    theirs = _memory(conn, b, _session(conn, b, 8), "theirs")
    with as_user(conn, a):
        mark_used(conn, a, [str(mine), str(theirs), "not-a-uuid"])
        mark_used(conn, a, [])  # nothing to stamp: no query
    assert _last_used(conn, mine) is not None
    assert _last_used(conn, other_mine) is None and _last_used(conn, theirs) is None


def test_postgres_append_saves_turns_and_stamps_used_memories(db):
    from app.memory.types import Used

    conn, a, _ = db
    with as_user(conn, a):
        session_id = start_session(conn, a, "checkin", NOW)
    used, asked = _memory(conn, a, _session(conn, a, 8), "the consulting club story"), _interview(conn, a, 1)
    memory = PostgresMemory(None)
    memory._run = lambda work: work(conn)  # the test's connection and transaction, not a new one
    turn = {"id": f"{session_id}:t01", "speaker": "user", "text": "hi"}
    asyncio.run(memory.append(str(session_id), a, [turn], Used((str(used),), str(asked))))
    with as_user(conn, a):
        assert [t["id"] for t in load_transcript(conn, session_id)[2]] == [turn["id"]]
    assert _last_used(conn, used) is not None
    assert conn.execute("select followup from public.pipeline where id = %s", (asked,)).fetchone()[0] == "asked"


def _followup(conn, row_id):
    return conn.execute("select followup from public.pipeline where id = %s", (row_id,)).fetchone()[0]


def test_background_carries_due_follow_ups_outside_the_window(db):
    conn, a, _ = db
    due_row, plain_row = _interview(conn, a, 1), _interview(conn, a, 2)  # November 1 and 2: weeks before "now"
    conn.execute("update public.pipeline set followup = 'due' where id = %s", (due_row,))
    now = datetime(2026, 11, 21, 18, tzinfo=UTC)
    with as_user(conn, a):
        background = load_background(conn, a, "UTC", now, now, Tuning())
    assert [(row.id, row.followup) for row in background.followups] == [(str(due_row), "due")]
    assert background.recent == () and background.pipeline == ()  # still only the seven-day window there


def test_mark_asked_sets_asked_on_the_users_own_row_only(db):
    conn, a, b = db
    mine, theirs = _interview(conn, a, 1), _interview(conn, b, 1)
    with as_user(conn, a):
        mark_asked(conn, a, str(mine))
        mark_asked(conn, a, str(theirs))
        mark_asked(conn, a, None)  # nothing asked: no query
    assert _followup(conn, mine) == "asked" and _followup(conn, theirs) is None


def test_a_session_still_opens_and_saves_before_the_followup_migration_lands(db):
    # If master reaches Render before the migration, sessions must still load their background and save turns.
    from app.memory.types import Used

    conn, a, _ = db
    row = _interview(conn, a, 1)
    conn.execute("alter table public.pipeline drop column followup")
    now = datetime(2026, 11, 2, 18, tzinfo=UTC)
    with as_user(conn, a):
        background = load_background(conn, a, "UTC", now, now, Tuning())
        session_id = start_session(conn, a, "checkin", now)
    assert [entry.company for entry in background.recent] == ["Sprout Social"] and background.followups == ()
    memory = PostgresMemory(None)
    memory._run = lambda work: work(conn)
    turn = {"id": f"{session_id}:t01", "speaker": "wren", "text": "How did the Sprout screen go?"}
    asyncio.run(memory.append(str(session_id), a, [turn], Used((), str(row))))
    with as_user(conn, a):
        assert [t["id"] for t in load_transcript(conn, session_id)[2]] == [turn["id"]]
