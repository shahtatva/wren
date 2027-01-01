"""Postgres access for memories, sessions, profile and pipeline.

Background jobs and evals run as the database owner and filter by user_id explicitly.
The live path (the voice socket and POST /turn) wraps its queries in as_user(), which
runs them as `authenticated` with the user's id, so RLS applies too.

Every function takes the schema it works in. The app uses "public"; the eval harness
keeps its own copy of these tables in a separate schema (evals/schema.py).
"""

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from app.memory.types import (
    ExtractedMemory, FeedbackNote, InterviewFields, Job, JobFields, KnownInterview, KnownMemory, Knows, MemoryRow,
    PipelineEntry, PipelineItem, Plan, Profile, Question, SearchHit, Session, Source,
)

if TYPE_CHECKING:
    from app.memory.compact import Plan as CompactionPlan

# hybrid_search() ranking parameters a caller may set, and their SQL types.
RANKING_PARAMS = {
    "rrf_k": "integer",
    "semantic_weight": "double precision",
    "full_text_weight": "double precision",
    "recency_weight": "double precision",
    "importance_weight": "double precision",
    "recency_half_life_days": "double precision",
}


def connect(database_url: str, *, statement_timeout_ms: int | None = None) -> psycopg.Connection:
    """A connection that fails fast when the network is down and stays alive while idle.

    statement_timeout_ms cancels any query that runs longer, for the whole connection.
    DATABASE_URL is the session pooler, so a session setting lasts as long as the connection.
    """
    # prepare_threshold=None: Supabase's pooler doesn't support prepared statements in all modes.
    # Keepalives stop a NAT or the pooler from silently dropping a connection between sessions.
    conn = psycopg.connect(
        database_url, autocommit=True, prepare_threshold=None,
        connect_timeout=5, keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
    )
    if statement_timeout_ms is not None:
        try:
            # SET takes no bind parameters; set_config does.
            conn.execute("select set_config('statement_timeout', %s, false)", (str(statement_timeout_ms),))
        except Exception:
            conn.close()
            raise
    return conn


def to_pgvector(vector: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vector) + "]"


def insert_session(conn: psycopg.Connection, user_id: UUID, session: Session, *, schema: str = "public") -> UUID:
    transcript = [{"id": t.id, "speaker": t.speaker, "text": t.text} for t in session.turns]
    query = sql.SQL(
        "insert into {} (user_id, external_id, mode, started_at, transcript) values (%s, %s, %s, %s, %s) returning id"
    ).format(sql.Identifier(schema, "sessions"))
    return conn.execute(query, (user_id, session.id, session.mode, session.started_at, Jsonb(transcript))).fetchone()[0]


def insert_memories(
    conn: psycopg.Connection,
    user_id: UUID,
    session_db_id: UUID,
    memories: list[ExtractedMemory],
    embeddings: list[list[float]],
    *,
    schema: str = "public",
) -> list[UUID]:
    if len(memories) != len(embeddings):
        raise ValueError(f"{len(memories)} memories but {len(embeddings)} embeddings")
    query = sql.SQL(
        "insert into {} (user_id, kind, text, entities, importance, source_session, source_turns, embedding) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s::extensions.vector) returning id"
    ).format(sql.Identifier(schema, "memories"))
    ids = []
    with conn.transaction():
        for memory, embedding in zip(memories, embeddings):
            row = conn.execute(
                query,
                (user_id, memory.kind, memory.text, list(memory.entities), memory.importance,
                 session_db_id, list(memory.source_turns), to_pgvector(embedding)),
            ).fetchone()
            ids.append(row[0])
    return ids


def mark_superseded(conn: psycopg.Connection, old_id: UUID, new_id: UUID, *, schema: str = "public") -> None:
    query = sql.SQL("update {} set superseded_by = %s where id = %s").format(sql.Identifier(schema, "memories"))
    conn.execute(query, (new_id, old_id))


def hybrid_search_many(
    conn: psycopg.Connection,
    user_id: UUID,
    questions: list[str],
    embeddings: list[list[float]],
    k: int,
    as_of: datetime | None = None,
    *,
    schema: str = "public",
    ranking: dict[str, float] | None = None,
) -> list[list[SearchHit]]:
    """Run hybrid_search() for each question in one round trip.

    Returns one ranked list per question, in question order. Recency is measured from
    as_of, or from now() when it's None. Evals pin it so reruns match. ranking sets
    hybrid_search() parameters by name (see RANKING_PARAMS); the rest keep their defaults.
    """
    if len(questions) != len(embeddings):
        raise ValueError(f"{len(questions)} questions but {len(embeddings)} embeddings")
    ranking = ranking or {}
    unknown = set(ranking) - set(RANKING_PARAMS)
    if unknown:
        raise ValueError(f"unknown ranking parameters: {sorted(unknown)}")
    named = sql.SQL("").join(
        sql.SQL(", {} => {}::{}").format(sql.Identifier(name), sql.Placeholder(name), sql.SQL(RANKING_PARAMS[name]))
        for name in ranking
    )
    query = sql.SQL(
        """
        select q.n, h.id, h.kind, h.text, h.source_turns, h.score
        from unnest(%(questions)s::text[], %(embeddings)s::text[]) with ordinality as q(question, embedding, n)
        cross join lateral {function}(
          q.embedding::extensions.vector, q.question, %(k)s::integer,
          for_user => %(user_id)s::uuid, as_of => coalesce(%(as_of)s::timestamptz, now()){named}
        ) h
        order by q.n, h.score desc, h.id
        """
    ).format(function=sql.Identifier(schema, "hybrid_search"), named=named)
    params = {
        "questions": questions,
        "embeddings": [to_pgvector(e) for e in embeddings],
        "k": k,
        "user_id": user_id,
        "as_of": as_of,
        **ranking,
    }
    per_question: list[list[SearchHit]] = [[] for _ in questions]
    for n, id, kind, text, source_turns, score in conn.execute(query, params).fetchall():
        per_question[n - 1].append(SearchHit(str(id), kind, text, tuple(source_turns), float(score)))
    return per_question


@contextmanager
def as_user(conn: psycopg.Connection, user_id: UUID) -> Iterator[psycopg.Connection]:
    """Run the block in a transaction as `authenticated` with this user's id, so RLS applies.

    The role and claims are local to the transaction. Inside an outer transaction (as in
    the database tests) they're reset on the way out, so they never outlive the block.
    """
    claims = json.dumps({"sub": str(user_id), "role": "authenticated"})
    with conn.transaction():
        conn.execute("set local role authenticated")
        conn.execute("select set_config('request.jwt.claims', %s, true)", (claims,))
        yield conn
        conn.execute("reset role")
        conn.execute("select set_config('request.jwt.claims', '', true)")


def schema_ready(conn: psycopg.Connection, *, schema: str = "public") -> bool:
    tables = [f"{schema}.{name}" for name in ("profiles", "pipeline", "sessions", "memories", "jobs")]
    query = """
        select bool_and(to_regclass(t) is not null)
          and exists (
            select 1 from pg_proc p join pg_namespace n on n.oid = p.pronamespace
            where n.nspname = %s and p.proname = 'hybrid_search'
          )
        from unnest(%s::text[]) as t
    """
    return bool(conn.execute(query, (schema, tables)).fetchone()[0])


def user_exists(conn: psycopg.Connection, user_id: UUID) -> bool:
    return conn.execute("select exists (select 1 from auth.users where id = %s)", (user_id,)).fetchone()[0]


def start_session(conn: psycopg.Connection, user_id: UUID, mode: str, started_at: datetime, *, schema: str = "public") -> UUID:
    query = sql.SQL("insert into {} (user_id, mode, started_at) values (%s, %s, %s) returning id").format(
        sql.Identifier(schema, "sessions")
    )
    return conn.execute(query, (user_id, mode, started_at)).fetchone()[0]


def save_session(
    conn: psycopg.Connection, session_id: UUID, user_id: UUID, mode: str, started_at: datetime, turns: list[dict],
    *, schema: str = "public",
) -> None:
    """Save a conversation that began while memory was off, under the id it already has: its row, unless it has
    one by now, then the turns the row doesn't have. Run again, or from a second connection, it adds nothing twice."""
    query = sql.SQL(
        "insert into {} (id, user_id, mode, started_at) values (%s, %s, %s, %s) on conflict (id) do nothing"
    ).format(sql.Identifier(schema, "sessions"))
    conn.execute(query, (session_id, user_id, mode, started_at))
    append_turns(conn, session_id, turns, schema=schema)


def append_turns(conn: psycopg.Connection, session_id: UUID, turns: list[dict], *, schema: str = "public") -> None:
    """Add turns to the end of the transcript, in order. A turn whose id is already there is
    skipped, so a write retried after it had landed can't save a turn twice."""
    query = sql.SQL(
        "update {} set transcript = transcript || coalesce(("
        " select jsonb_agg(t.turn order by t.n)"
        " from jsonb_array_elements(%s::jsonb) with ordinality as t(turn, n)"
        " where not transcript @> jsonb_build_array(jsonb_build_object('id', t.turn -> 'id'))"
        "), '[]'::jsonb) where id = %s"
    ).format(sql.Identifier(schema, "sessions"))
    conn.execute(query, (Jsonb(turns), session_id))


def mark_used(conn: psycopg.Connection, user_id: UUID, memory_ids: Sequence[str], *, schema: str = "public") -> None:
    """Stamp last_used_at on the user's memories that a reply had in its context. Ids that aren't uuids are
    skipped, and with none there's no query."""
    ids = []
    for memory_id in memory_ids:
        try:
            ids.append(UUID(memory_id))
        except ValueError:
            continue
    if not ids:
        return
    query = sql.SQL("update {} set last_used_at = now() where user_id = %s and id = any(%s::uuid[])").format(
        sql.Identifier(schema, "memories")
    )
    conn.execute(query, (user_id, ids))


def end_session(conn: psycopg.Connection, session_id: UUID, ended_at: datetime, *, schema: str = "public") -> None:
    query = sql.SQL("update {} set ended_at = %s where id = %s").format(sql.Identifier(schema, "sessions"))
    conn.execute(query, (ended_at, session_id))


def load_transcript(
    conn: psycopg.Connection, session_id: UUID, *, schema: str = "public"
) -> tuple[str, datetime, list[dict]] | None:
    """The session's mode, start time and transcript, to resume it. None if it isn't there (or isn't yours), or if it
    was extracted: a session is never extracted twice, so what's said next goes in a new one."""
    query = sql.SQL("select mode, started_at, transcript from {} where id = %s and extracted_at is null").format(
        sql.Identifier(schema, "sessions")
    )
    row = conn.execute(query, (session_id,)).fetchone()
    return (row[0], row[1], list(row[2])) if row else None


def previous_session(
    conn: psycopg.Connection, user_id: UUID, before: datetime, *, schema: str = "public"
) -> tuple[datetime, str | None] | None:
    """When the user's latest session before `before` started, and its summary (None until the summary
    job writes one), or None if there's no such session. Only a session where Wren said something the
    user heard counts: one left before the opening's first word never introduced Wren as an AI."""
    query = sql.SQL(
        "select started_at, summary from {} where user_id = %s and started_at < %s"
        " and transcript @> '[{{\"speaker\": \"wren\"}}]'::jsonb order by started_at desc limit 1"
    ).format(sql.Identifier(schema, "sessions"))
    row = conn.execute(query, (user_id, before)).fetchone()
    return (row[0], row[1]) if row else None


def recent_feedback(
    conn: psycopg.Connection, user_id: UUID, limit: int, *, schema: str = "public"
) -> list[FeedbackNote]:
    """The user's latest current feedback memories, newest first, for the opener. Each is dated by when its
    session started, or by when it was saved if that session is gone."""
    query = sql.SQL(
        "select m.text, coalesce(s.started_at, m.created_at) as dated_at from {memories} m "
        "left join {sessions} s on s.id = m.source_session "
        "where m.user_id = %s and m.kind = 'feedback' and m.superseded_by is null "
        "order by dated_at desc, m.importance desc, m.id limit %s"
    ).format(memories=sql.Identifier(schema, "memories"), sessions=sql.Identifier(schema, "sessions"))
    return [FeedbackNote(text, at) for text, at in conn.execute(query, (user_id, limit)).fetchall()]


def confirm_age(conn: psycopg.Connection, user_id: UUID, at: datetime, tz: str, *, schema: str = "public") -> None:
    """Record that the user confirmed they're 18 or older.

    A new profile row takes the browser's zone, because the column's default is UTC and the
    live path prefers the profile's zone. An existing row keeps its zone and its first
    confirmation.
    """
    query = sql.SQL(
        "insert into {} as p (user_id, age_confirmed_at, timezone) values (%s, %s, %s) "
        "on conflict (user_id) do update set age_confirmed_at = coalesce(p.age_confirmed_at, excluded.age_confirmed_at)"
    ).format(sql.Identifier(schema, "profiles"))
    conn.execute(query, (user_id, at, tz))


def age_confirmed(conn: psycopg.Connection, user_id: UUID, *, schema: str = "public") -> bool:
    """False when the user hasn't confirmed, or has no profile row yet."""
    query = sql.SQL("select age_confirmed_at is not null from {} where user_id = %s").format(
        sql.Identifier(schema, "profiles")
    )
    row = conn.execute(query, (user_id,)).fetchone()
    return bool(row and row[0])


def load_profile(conn: psycopg.Connection, user_id: UUID, *, schema: str = "public") -> Profile | None:
    query = sql.SQL("select display_name, summary, target_roles, timezone from {} where user_id = %s").format(
        sql.Identifier(schema, "profiles")
    )
    row = conn.execute(query, (user_id,)).fetchone()
    return Profile(row[0], row[1], tuple(row[2]), row[3]) if row else None


def pipeline_between(
    conn: psycopg.Connection, user_id: UUID, start: date, end: date | None, *, due: bool = False, undated: bool = False,
    schema: str = "public",
) -> list[PipelineEntry]:
    """Current pipeline rows with a date from start to end, inclusive, soonest first. An end of None means no end.
    With due, also every current row marked as a follow-up (followup = 'due'), whatever its date. With undated, also
    the rows with no date, last. Superseded rows are history. followup is read through to_jsonb, so a database
    without that column yet (code deployed before its migration) reads it as null instead of failing every session
    start."""
    query = sql.SQL(
        "select company, role, stage, next_date, next_time, notes, id::text, to_jsonb(p) ->> 'followup' from {} p "
        "where user_id = %(user_id)s and superseded_by is null"
        " and (next_date between %(start)s and coalesce(%(end)s::date, 'infinity')"
        " or (%(due)s and to_jsonb(p) ->> 'followup' = 'due') or (%(undated)s and next_date is null)) "
        "order by next_date, next_time nulls last, company"
    ).format(sql.Identifier(schema, "pipeline"))
    params = {"user_id": user_id, "start": start, "end": end, "due": due, "undated": undated}
    return [PipelineEntry(*row) for row in conn.execute(query, params).fetchall()]


def mark_asked(conn: psycopg.Connection, user_id: UUID, pipeline_id: str | None, *, schema: str = "public") -> None:
    """The opener led with this row: it's never a follow-up again. None, or an id that isn't a uuid, does nothing."""
    try:
        row_id = UUID(pipeline_id) if pipeline_id else None
    except ValueError:
        row_id = None
    if row_id is None:
        return
    query = sql.SQL("update {} set followup = 'asked' where id = %s and user_id = %s").format(
        sql.Identifier(schema, "pipeline")
    )
    conn.execute(query, (row_id, user_id))


# ---------- jobs: what a mock is planned from ----------


def _job(row: tuple) -> Job:
    id, company, role, interview_type, description, summary, questions = row
    fields = JobFields(company, role, interview_type, description)
    return Job(str(id), fields, summary, tuple(Question(q["text"], q["shows"]) for q in questions))


def save_job(
    conn: psycopg.Connection, user_id: UUID, fields: JobFields, plan: Plan | None, *, job_id: UUID | None = None,
    schema: str = "public",
) -> Job | None:
    """Add a job, or with job_id, rewrite that one, its plan included: an old plan never outlives the description it
    came from. With no plan, it's saved with no questions. None when the user has no such job."""
    values = {
        "user_id": user_id, "company": fields.company, "role": fields.role, "interview_type": fields.interview_type,
        "description": fields.description, "summary": plan.summary if plan else None,
        "questions": Jsonb([{"text": q.text, "shows": q.shows} for q in plan.questions] if plan else []),
    }
    if job_id is None:
        query = (
            "insert into {} (user_id, company, role, interview_type, description, summary, questions)"
            " values (%(user_id)s, %(company)s, %(role)s, %(interview_type)s, %(description)s, %(summary)s, %(questions)s)"
        )
    else:
        query = (
            "update {} set company = %(company)s, role = %(role)s, interview_type = %(interview_type)s,"
            " description = %(description)s, summary = %(summary)s, questions = %(questions)s"
            " where id = %(id)s and user_id = %(user_id)s"
        )
    returning = " returning id, company, role, interview_type, description, summary, questions"
    row = conn.execute(sql.SQL(query + returning).format(sql.Identifier(schema, "jobs")), {**values, "id": job_id}).fetchone()
    return _job(row) if row else None


def load_job(conn: psycopg.Connection, user_id: UUID, job_id: UUID, *, schema: str = "public") -> Job | None:
    query = sql.SQL(
        "select id, company, role, interview_type, description, summary, questions from {} where id = %s and user_id = %s"
    ).format(sql.Identifier(schema, "jobs"))
    row = conn.execute(query, (job_id, user_id)).fetchone()
    return _job(row) if row else None


def list_jobs(
    conn: psycopg.Connection, user_id: UUID, *, descriptions: bool = True, schema: str = "public"
) -> list[Job]:
    """The user's jobs, newest first. Without descriptions, that field is "": a session start needs only the plans,
    and a pasted post can be long."""
    query = sql.SQL(
        "select id, company, role, interview_type, case when %s then description else '' end, summary, questions from {}"
        " where user_id = %s order by created_at desc, id"
    ).format(sql.Identifier(schema, "jobs"))
    return [_job(row) for row in conn.execute(query, (descriptions, user_id)).fetchall()]


def delete_job(conn: psycopg.Connection, user_id: UUID, job_id: UUID, *, schema: str = "public") -> bool:
    """False when the user has no such job."""
    query = sql.SQL("delete from {} where id = %s and user_id = %s").format(sql.Identifier(schema, "jobs"))
    return conn.execute(query, (job_id, user_id)).rowcount > 0


# The profile fields the owner can change on the "What Wren knows" page. The time zone is set at the age step.
PROFILE_FIELDS = ("display_name", "summary", "target_roles")


def load_knows(conn: psycopg.Connection, user_id: UUID, *, saving_window_s: float = 0.0, schema: str = "public") -> Knows:
    """Everything the "What Wren knows" page shows: the profile, the current interviews with the dates
    they replaced, and the current memories, newest first. Each item carries its session's mode and start,
    or, when that session is gone, when the item was saved. saving says a session with a user turn ended within
    saving_window_s and isn't extracted yet, so the page can say it's still being saved."""
    profile = load_profile(conn, user_id, schema=schema)
    query = sql.SQL(
        "select m.id, m.kind, m.text, s.mode, coalesce(s.started_at, m.created_at) as dated_at from {memories} m "
        "left join {sessions} s on s.id = m.source_session "
        "where m.user_id = %s and m.superseded_by is null "
        "order by dated_at desc, m.created_at desc, m.id"
    ).format(memories=sql.Identifier(schema, "memories"), sessions=sql.Identifier(schema, "sessions"))
    memories = tuple(
        KnownMemory(str(id), kind, text, Source(mode, at))
        for id, kind, text, mode, at in conn.execute(query, (user_id,)).fetchall()
    )
    timezone = profile.timezone if profile else "UTC"
    saving_query = sql.SQL(
        "select exists (select 1 from {} where user_id = %s and extracted_at is null and ended_at is not null"
        " and ended_at > now() - make_interval(secs => %s) and transcript @> '[{{\"speaker\": \"user\"}}]'::jsonb)"
    ).format(sql.Identifier(schema, "sessions"))
    saving = saving_window_s > 0 and conn.execute(saving_query, (user_id, saving_window_s)).fetchone()[0]
    return Knows(timezone, profile, tuple(_interviews(conn, user_id, schema)), memories, bool(saving))


def _interviews(conn: psycopg.Connection, user_id: UUID, schema: str, only: UUID | None = None) -> list[KnownInterview]:
    """Current pipeline rows (only that one, when `only` is given), each with its source and the date and
    time of every version it replaced, newest first."""
    pipeline, sessions = sql.Identifier(schema, "pipeline"), sql.Identifier(schema, "sessions")
    params = {"user_id": user_id, "only": only}
    current = sql.SQL(
        "select p.id, p.company, p.role, p.stage, p.next_date, p.next_time, p.notes, s.mode, "
        "coalesce(s.started_at, p.created_at) from {pipeline} p left join {sessions} s on s.id = p.source_session "
        "where p.user_id = %(user_id)s and p.superseded_by is null and (%(only)s::uuid is null or p.id = %(only)s::uuid) "
        "order by p.next_date, p.next_time, p.company, p.id"
    ).format(pipeline=pipeline, sessions=sessions)
    older = sql.SQL(
        "with recursive chain as ("
        " select id as head, id, next_date, next_time, 0 as depth from {pipeline}"
        " where user_id = %(user_id)s and superseded_by is null and (%(only)s::uuid is null or id = %(only)s::uuid)"
        " union all"
        " select c.head, p.id, p.next_date, p.next_time, c.depth + 1 from {pipeline} p"
        " join chain c on p.superseded_by = c.id where p.user_id = %(user_id)s"
        ") select head, next_date, next_time from chain where depth > 0 order by head, depth, id"
    ).format(pipeline=pipeline)
    history: dict[UUID, list[tuple[date | None, time | None]]] = {}
    for head, next_date, next_time in conn.execute(older, params).fetchall():
        history.setdefault(head, []).append((next_date, next_time))
    return [
        KnownInterview(
            str(id), InterviewFields(company, role, stage, next_date, next_time, notes), Source(mode, at),
            tuple(history.get(id, ())),
        )
        for id, company, role, stage, next_date, next_time, notes, mode, at in conn.execute(current, params).fetchall()
    ]


def update_memory_text(
    conn: psycopg.Connection, user_id: UUID, memory_id: UUID, text: str, embedding: list[float], *, schema: str = "public"
) -> KnownMemory | None:
    """Give a current memory the owner's text and its embedding. Kind, entities and importance stay, and
    tsv follows the text. An edit counts as a use (last_used_at), so compaction never drops a memory the owner fixed
    by hand. None when the user has no such current memory."""
    query = sql.SQL(
        "with updated as ("
        " update {memories} set text = %s, embedding = %s::extensions.vector, last_used_at = now()"
        " where id = %s and user_id = %s and superseded_by is null"
        " returning id, kind, text, source_session, created_at"
        ") select u.id, u.kind, u.text, s.mode, coalesce(s.started_at, u.created_at) from updated u"
        " left join {sessions} s on s.id = u.source_session"
    ).format(memories=sql.Identifier(schema, "memories"), sessions=sql.Identifier(schema, "sessions"))
    row = conn.execute(query, (text, to_pgvector(embedding), memory_id, user_id)).fetchone()
    return KnownMemory(str(row[0]), row[1], row[2], Source(row[3], row[4])) if row else None


def _delete_current(conn: psycopg.Connection, table: str, user_id: UUID, row_id: UUID, schema: str) -> bool:
    """Delete a current row and every older version that leads to it through superseded_by, in one
    statement. superseded_by is `on delete set null`, so deleting the newest row alone would make the
    one it replaced current again."""
    query = sql.SQL(
        "with recursive chain as ("
        " select id from {table} where id = %(id)s and user_id = %(user_id)s and superseded_by is null"
        " union all"
        " select t.id from {table} t join chain c on t.superseded_by = c.id where t.user_id = %(user_id)s"
        ") delete from {table} where id in (select id from chain)"
    ).format(table=sql.Identifier(schema, table))
    return conn.execute(query, {"id": row_id, "user_id": user_id}).rowcount > 0


def delete_memory(conn: psycopg.Connection, user_id: UUID, memory_id: UUID, *, schema: str = "public") -> bool:
    """False when the user has no such current memory."""
    return _delete_current(conn, "memories", user_id, memory_id, schema)


def delete_interview(conn: psycopg.Connection, user_id: UUID, interview_id: UUID, *, schema: str = "public") -> bool:
    """False when the user has no such current interview."""
    return _delete_current(conn, "pipeline", user_id, interview_id, schema)


def update_interview(
    conn: psycopg.Connection, user_id: UUID, interview_id: UUID, fields: InterviewFields, *, schema: str = "public"
) -> KnownInterview | None:
    """Correct a current pipeline row in place. A correction isn't a reschedule, so it makes no new
    version. None when the user has no such current interview."""
    query = sql.SQL(
        "update {} set company = %s, role = %s, stage = %s, next_date = %s, next_time = %s, notes = %s "
        "where id = %s and user_id = %s and superseded_by is null returning id"
    ).format(sql.Identifier(schema, "pipeline"))
    values = (fields.company, fields.role, fields.stage, fields.next_date, fields.next_time, fields.notes)
    row = conn.execute(query, (*values, interview_id, user_id)).fetchone()
    if row is None:
        return None
    (interview,) = _interviews(conn, user_id, schema, only=row[0])
    return interview


def update_profile(conn: psycopg.Connection, user_id: UUID, changes: Mapping[str, object], *, schema: str = "public") -> Profile:
    """Set the named profile fields (PROFILE_FIELDS; other keys are ignored). With no profile row yet, this
    makes one with the table's defaults, time zone UTC included."""
    table = sql.Identifier(schema, "profiles")
    columns = [name for name in PROFILE_FIELDS if name in changes]
    if columns:
        query = sql.SQL(
            "insert into {table} (user_id, {columns}) values (%s, {values}) on conflict (user_id) do update set {sets}"
        ).format(
            table=table,
            columns=sql.SQL(", ").join(map(sql.Identifier, columns)),
            values=sql.SQL(", ").join(sql.Placeholder() * len(columns)),
            sets=sql.SQL(", ").join(sql.SQL("{c} = excluded.{c}").format(c=sql.Identifier(c)) for c in columns),
        )
        conn.execute(query, (user_id, *(changes[c] for c in columns)))
    else:
        conn.execute(sql.SQL("insert into {} (user_id) values (%s) on conflict (user_id) do nothing").format(table), (user_id,))
    return load_profile(conn, user_id, schema=schema)


# ---------- session-end extraction (memory/session_end.py) ----------


@dataclass(frozen=True)
class WaitingSession:
    id: UUID
    user_id: UUID
    started_at: datetime


@dataclass(frozen=True)
class SavedSession:
    id: UUID
    user_id: UUID
    mode: str
    started_at: datetime
    transcript: list[dict]
    extracted: bool
    version: str  # the row's xmin: any write to the session since it was read changes it


@dataclass(frozen=True)
class ExtractionWrite:
    memories: list[ExtractedMemory]  # source_turns are the saved (full) turn ids
    embeddings: list[list[float]]
    pipeline: list[tuple[PipelineItem, UUID | None]]  # each item, and the id of the row it replaces
    summary: str | None


def waiting_sessions(
    conn: psycopg.Connection, quiet_before: datetime, cap_s: float, *, since: datetime | None = None, schema: str = "public"
) -> list[WaitingSession]:
    """Sessions extraction hasn't reached: they have a user turn, aren't extracted, and went quiet before
    quiet_before. Quiet counts from ended_at, or, when the server died before writing it, from the session cap
    after the start. With since, only sessions that started then or later. Oldest first. Runs as the owner, across
    users, and reads ids only."""
    query = sql.SQL(
        "select id, user_id, started_at from {} where extracted_at is null"
        " and transcript @> '[{{\"speaker\": \"user\"}}]'::jsonb"
        " and (ended_at < %(quiet)s or (ended_at is null and started_at + make_interval(secs => %(cap)s) < %(quiet)s))"
        " and (%(since)s::timestamptz is null or started_at >= %(since)s::timestamptz)"
        " order by started_at, id"
    ).format(sql.Identifier(schema, "sessions"))
    params = {"quiet": quiet_before, "cap": cap_s, "since": since}
    return [WaitingSession(*row) for row in conn.execute(query, params).fetchall()]


def load_saved_session(conn: psycopg.Connection, session_id: UUID, *, schema: str = "public") -> SavedSession | None:
    query = sql.SQL(
        "select id, user_id, mode, started_at, transcript, extracted_at is not null, xmin::text from {} where id = %s"
    ).format(sql.Identifier(schema, "sessions"))
    row = conn.execute(query, (session_id,)).fetchone()
    return SavedSession(row[0], row[1], row[2], row[3], list(row[4]), row[5], row[6]) if row else None


def current_pipeline(conn: psycopg.Connection, user_id: UUID, *, schema: str = "public") -> list[tuple[UUID, PipelineItem]]:
    """Every current pipeline row as extraction reads it, in a stable order, so P1, P2 ... map back to row ids."""
    query = sql.SQL(
        "select id, company, role, stage, next_date, next_time, notes from {} where user_id = %s and superseded_by is null "
        "order by next_date nulls last, next_time nulls last, company, id"
    ).format(sql.Identifier(schema, "pipeline"))
    return [
        (id, PipelineItem(
            company, role or "", stage, next_date.isoformat() if next_date else "",
            next_time.strftime("%H:%M") if next_time else "", notes or "", (), None,
        ))
        for id, company, role, stage, next_date, next_time, notes in conn.execute(query, (user_id,)).fetchall()
    ]


def user_timezone(conn: psycopg.Connection, user_id: UUID, *, schema: str = "public") -> str:
    """The profile's zone, or UTC with no profile."""
    query = sql.SQL("select timezone from {} where user_id = %s").format(sql.Identifier(schema, "profiles"))
    row = conn.execute(query, (user_id,)).fetchone()
    return row[0] if row else "UTC"


def _real_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text) if text else None
    except ValueError:
        return None


def _real_time(text: str) -> time | None:
    try:
        return time.fromisoformat(text) if text else None
    except ValueError:
        return None


def write_extraction(
    conn: psycopg.Connection, user_id: UUID, session_id: UUID, turn_count: int, write: ExtractionWrite, at: datetime,
    *, version: str | None = None, schema: str = "public",
) -> bool:
    """Save what extraction kept and mark the session extracted, all or nothing. Run inside as_user(), so RLS
    applies to every write.

    False, with nothing written, unless the session is the user's, isn't extracted yet, and still has the
    turn_count turns the job read: a reconnect may have added turns since, and the session then waits for a
    later sweep. With a version (SavedSession.version), the row must also be untouched since it was read: a
    resume reopens the session before it saves anything, and the length alone can't see that. A pipeline item that replaces a row supersedes it while that row is still current. A row the
    owner deleted meanwhile is simply gone, and the new row stands alone. When two items replace the same row,
    the later supersedes the earlier."""
    sessions, pipeline = sql.Identifier(schema, "sessions"), sql.Identifier(schema, "pipeline")
    with conn.transaction():
        row = conn.execute(
            sql.SQL(
                "select extracted_at is null, jsonb_array_length(transcript), xmin::text from {} "
                "where id = %s and user_id = %s for update"
            ).format(sessions),
            (session_id, user_id),
        ).fetchone()
        if row is None or not row[0] or row[1] != turn_count or (version is not None and row[2] != version):
            return False
        insert_memories(conn, user_id, session_id, write.memories, write.embeddings, schema=schema)
        insert = sql.SQL(
            "insert into {} (user_id, company, role, stage, next_date, next_time, notes, source_session) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s) returning id"
        ).format(pipeline)
        supersede = sql.SQL(
            "update {} set superseded_by = %s where id = %s and user_id = %s and superseded_by is null"
        ).format(pipeline)
        latest: dict[UUID, UUID] = {}  # a replaced row's id -> the newest row that replaces it
        for item, replaces in write.pipeline:
            new_id = conn.execute(insert, (
                user_id, item.company, item.role or None, item.stage, _real_date(item.next_date), _real_time(item.next_time),
                item.notes or None, session_id,
            )).fetchone()[0]
            if replaces is not None:
                conn.execute(supersede, (new_id, latest.get(replaces, replaces), user_id))
                latest[replaces] = new_id
        conn.execute(
            sql.SQL("update {} set summary = %s, extracted_at = %s where id = %s").format(sessions),
            (write.summary, at, session_id),
        )
    return True


def resume_session(
    conn: psycopg.Connection, session_id: UUID, *, schema: str = "public"
) -> tuple[str, datetime, list[dict]] | None:
    """Pick a session back up: clear its end and return its mode, start time and transcript, in one statement. None if
    it isn't there (or isn't yours), or was extracted. A resume that lands while the extraction job's write holds the
    row waits for that write, then sees the session extracted, so it can't carry on in an extracted session. Clearing
    the end also moves the row's version, so a write read before the resume can't land (write_extraction)."""
    query = sql.SQL(
        "update {} set ended_at = null where id = %s and extracted_at is null returning mode, started_at, transcript"
    ).format(sql.Identifier(schema, "sessions"))
    row = conn.execute(query, (session_id,)).fetchone()
    return (row[0], row[1], list(row[2])) if row else None


def reopen_session(conn: psycopg.Connection, session_id: UUID, *, schema: str = "public") -> None:
    """A resumed session is live again, so the database never calls it finished. The write also changes the row's
    version, so an extraction that read the session before the resume can't land (write_extraction)."""
    query = sql.SQL("update {} set ended_at = null where id = %s").format(sql.Identifier(schema, "sessions"))
    conn.execute(query, (session_id,))


# --- Compaction (app/memory/compact.py). The job reads as the owner, filtering by user, and writes inside as_user(). ---


def compaction_users(
    conn: psycopg.Connection, *, active_since: datetime | None = None, schema: str = "public"
) -> list[UUID]:
    """Users with at least one current memory or current pipeline row (follow-ups come from the pipeline), in id order.
    With active_since, only those with a session started since then where they said something: compaction isn't
    spent on people who stopped using Wren."""
    query = sql.SQL(
        "select user_id from (select user_id from {memories} where superseded_by is null"
        " union select user_id from {pipeline} where superseded_by is null) u"
        " where %(since)s::timestamptz is null or exists ("
        "  select 1 from {sessions} s where s.user_id = u.user_id and s.started_at >= %(since)s"
        "  and s.transcript @> '[{{\"speaker\": \"user\"}}]'::jsonb"
        " )"
        " order by user_id"
    ).format(
        memories=sql.Identifier(schema, "memories"), pipeline=sql.Identifier(schema, "pipeline"),
        sessions=sql.Identifier(schema, "sessions"),
    )
    return [row[0] for row in conn.execute(query, {"since": active_since}).fetchall()]


def compaction_memories(conn: psycopg.Connection, user_id: UUID, kinds: Sequence[str], *, schema: str = "public") -> list[MemoryRow]:
    """The user's current memories of these kinds, oldest said first. said_at is the session's start, or when the
    memory was saved if that session is gone. replaced says older versions lead to it (it's never dropped)."""
    query = sql.SQL(
        "select m.id::text, m.kind, m.text, m.entities, m.importance, m.source_turns, m.source_session::text,"
        " coalesce(s.started_at, m.created_at) as said_at, m.created_at, m.last_used_at,"
        " exists (select 1 from {memories} o where o.superseded_by = m.id) as replaced"
        " from {memories} m left join {sessions} s on s.id = m.source_session"
        " where m.user_id = %s and m.superseded_by is null and m.kind = any(%s)"
        " order by said_at, m.created_at, m.id"
    ).format(memories=sql.Identifier(schema, "memories"), sessions=sql.Identifier(schema, "sessions"))
    return [
        MemoryRow(id, kind, text, tuple(entities), importance, tuple(turns), session, said, created, used, replaced)
        for id, kind, text, entities, importance, turns, session, said, created, used, replaced
        in conn.execute(query, (user_id, list(kinds))).fetchall()
    ]


def similar_pairs(
    conn: psycopg.Connection, user_id: UUID, threshold: float, kinds: Sequence[str], *, schema: str = "public"
) -> list[tuple[str, str]]:
    """Pairs of the user's current memories of one kind whose embeddings' cosine similarity is at least threshold,
    each as (smaller id, larger id), in id order."""
    query = sql.SQL(
        "select a.id::text, b.id::text from {m} a join {m} b on b.user_id = a.user_id and b.kind = a.kind and a.id < b.id"
        " where a.user_id = %s and a.superseded_by is null and b.superseded_by is null and a.kind = any(%s)"
        " and 1 - (a.embedding operator(extensions.<=>) b.embedding) >= %s"
        " order by a.id, b.id"
    ).format(m=sql.Identifier(schema, "memories"))
    return [(a, b) for a, b in conn.execute(query, (user_id, list(kinds), threshold)).fetchall()]


def followup_candidates(
    conn: psycopg.Connection, user_id: UUID, now: datetime, within: timedelta, *, schema: str = "public"
) -> list[tuple[str, str, datetime, datetime, str | None, datetime | None]]:
    """Current pipeline rows whose event has passed: unmarked ones within `within` of now, and every one marked due.
    Each comes as (id, company, at, since, followup, reported_at). at is when the event happened, its date and time
    in the profile's zone (UTC with no profile), and one with no time counts as the end of its day, as the opener
    counts it. since is when talk about it counts as news: the event's time, or the start of its day when it has no
    time (a take-home handed in that evening). reported_at is when the session the row came from started."""
    query = sql.SQL(
        "with zone as (select coalesce((select timezone from {profiles} where user_id = %(user)s), 'UTC') as name),"
        " events as ("
        "  select p.id, p.company, p.followup,"
        "   (select s.started_at from {sessions} s where s.id = p.source_session) as reported_at,"
        "   (p.next_date + coalesce(p.next_time, time '00:00')"
        "    + case when p.next_time is null then interval '1 day' else interval '0' end) at time zone zone.name as at,"
        "   (p.next_date + coalesce(p.next_time, time '00:00')) at time zone zone.name as since"
        "  from {pipeline} p cross join zone"
        "  where p.user_id = %(user)s and p.superseded_by is null and p.next_date is not null"
        "   and (p.followup is null or p.followup = 'due')"
        " )"
        " select id::text, company, at, since, followup, reported_at from events"
        " where at <= %(now)s and (followup = 'due' or at >= %(now)s - %(within)s)"
        " order by at, id"
    ).format(
        profiles=sql.Identifier(schema, "profiles"), pipeline=sql.Identifier(schema, "pipeline"),
        sessions=sql.Identifier(schema, "sessions"),
    )
    return [tuple(row) for row in conn.execute(query, {"user": user_id, "now": now, "within": within}).fetchall()]


def mentions_after(
    conn: psycopg.Connection, user_id: UUID, after: datetime, *, schema: str = "public"
) -> list[tuple[datetime, tuple[str, ...]]]:
    """When each current memory with entities was said, and its entities, for sessions that started after `after`."""
    query = sql.SQL(
        "select s.started_at, m.entities from {memories} m join {sessions} s on s.id = m.source_session"
        " where m.user_id = %s and m.superseded_by is null and s.started_at > %s and cardinality(m.entities) > 0"
    ).format(memories=sql.Identifier(schema, "memories"), sessions=sql.Identifier(schema, "sessions"))
    return [(started, tuple(entities)) for started, entities in conn.execute(query, (user_id, after)).fetchall()]


def unextracted_after(conn: psycopg.Connection, user_id: UUID, after: datetime, *, schema: str = "public") -> list[datetime]:
    """When each of the user's sessions with a user turn that isn't extracted yet started, for those after `after`.
    Until extraction has read them, nobody knows what was said there."""
    query = sql.SQL(
        "select started_at from {} where user_id = %s and extracted_at is null and started_at > %s"
        " and transcript @> '[{{\"speaker\": \"user\"}}]'::jsonb"
    ).format(sql.Identifier(schema, "sessions"))
    return [row[0] for row in conn.execute(query, (user_id, after)).fetchall()]


@dataclass(frozen=True)
class ApplyCounts:
    merges: int = 0
    merged: int = 0  # memories merged away
    supersedes: int = 0
    drops: int = 0
    followups: int = 0
    settled: int = 0  # follow-ups marked due earlier and talked about since: marked asked
    skipped: int = 0  # actions whose memories changed after the plan was made: deleted, edited or superseded


def apply_compaction(
    conn: psycopg.Connection, user_id: UUID, plan: "CompactionPlan", merged_embeddings: Sequence[list[float]], followups: Sequence[str],
    *, settled: Sequence[str] = (), schema: str = "public",
) -> ApplyCounts:
    """Write a compaction plan, all in one transaction. Run inside as_user() on the live database, so RLS applies.

    Each action first locks its memories, and is skipped unless every one still exists, is current and has the text
    the plan read: the owner may have deleted or edited it on What Wren knows, or extraction may have raced it. A
    merge inserts the merged memory and supersedes its members. A drop deletes the memory and every older version
    that leads to it, as What Wren knows does, so none of them turns current again. Follow-ups are marked due only
    where they're still unmarked and current, and settled ones (talked about since) go from due to asked. With
    neither, the pipeline isn't touched."""
    memories = sql.Identifier(schema, "memories")
    lock = sql.SQL(
        "select id::text, text from {} where user_id = %s and id = any(%s::uuid[]) and superseded_by is null for update"
    ).format(memories)

    def unchanged(rows) -> bool:
        found = dict(conn.execute(lock, (user_id, [r.id for r in rows])).fetchall())
        return found == {r.id: r.text for r in rows}

    insert = sql.SQL(
        "insert into {} (user_id, kind, text, entities, importance, source_session, source_turns, embedding, last_used_at)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id"
    ).format(memories)
    supersede = sql.SQL("update {} set superseded_by = %s where id = any(%s::uuid[]) and user_id = %s").format(memories)
    merges = merged = supersedes = drops = skipped = 0
    with conn.transaction():
        for merge, embedding in zip(plan.merges, merged_embeddings, strict=True):
            if not unchanged(merge.members):
                skipped += 1
                continue
            new_id = conn.execute(insert, (
                user_id, merge.kind, merge.text, list(merge.entities), merge.importance, merge.source_session,
                list(merge.source_turns), to_pgvector(embedding), merge.last_used_at,
            )).fetchone()[0]
            conn.execute(supersede, (new_id, [m.id for m in merge.members], user_id))
            merges, merged = merges + 1, merged + len(merge.members)
        for old, new in plan.supersedes:
            if not unchanged([old, new]):
                skipped += 1
                continue
            conn.execute(supersede, (UUID(new.id), [old.id], user_id))
            supersedes += 1
        unused = sql.SQL(
            "select last_used_at is null and not exists (select 1 from {m} o where o.superseded_by = {m}.id)"
            " from {m} where id = %s"
        ).format(m=memories)
        for memory in plan.drops:
            if not unchanged([memory]) or not conn.execute(unused, (memory.id,)).fetchone()[0]:
                skipped += 1
                continue
            _delete_current(conn, "memories", user_id, UUID(memory.id), schema)
            drops += 1
        marked = cleared = 0
        pipeline = sql.Identifier(schema, "pipeline")
        if followups:
            mark = sql.SQL(
                "update {} set followup = 'due' where user_id = %s and id = any(%s::uuid[])"
                " and followup is null and superseded_by is null"
            ).format(pipeline)
            marked = conn.execute(mark, (user_id, list(followups))).rowcount
        if settled:
            settle = sql.SQL(
                "update {} set followup = 'asked' where user_id = %s and id = any(%s::uuid[]) and followup = 'due'"
            ).format(pipeline)
            cleared = conn.execute(settle, (user_id, list(settled))).rowcount
    return ApplyCounts(merges, merged, supersedes, drops, marked, cleared, skipped)
