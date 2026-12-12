"""Database tests for compaction's SQL, run inside test_store_db's rolled-back transaction. WREN_DB_TESTS=1 only."""

import math
import os
from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.memory.compact import KINDS, GroupJudgement, Judgement, Merge, MergeJudgement, Plan, Supersede, compact_user
from app.memory.compact import followup_changes


def followups(conn, user, now, **kwargs):
    """followup_changes as ids: (due, settled)."""
    due, settled = followup_changes(conn, user, now, **kwargs)
    return [f.id for f in due], [f.id for f in settled]
from app.memory.store import (
    apply_compaction,
    as_user,
    compaction_memories,
    compaction_users,
    insert_memories,
    similar_pairs,
)
from psycopg.types.json import Jsonb

from app.memory.types import ExtractedMemory
from tests.test_store_db import _session, db  # noqa: F401  (db is the shared fixture)

pytestmark = pytest.mark.skipif(os.environ.get("WREN_DB_TESTS") != "1", reason="set WREN_DB_TESTS=1 to run database tests")

UTC = timezone.utc
NOV = datetime(2026, 11, 20, 18, tzinfo=UTC)


def axis(i: int, lean: float = 0.0) -> list[float]:
    """A unit vector along axis i, leaning toward axis i + 1 by `lean` (cosine with axis(i) is 1 / sqrt(1 + lean^2))."""
    v = [0.0] * 768
    v[i], v[i + 1] = 1.0, lean
    norm = math.sqrt(1 + lean * lean)
    return [x / norm for x in v]


def remember(conn, user, session, text, vector, *, kind="story", importance=3, entities=(), turns=()):
    memory = ExtractedMemory(kind, text, tuple(entities), importance, tuple(turns))
    return str(insert_memories(conn, user, session, [memory], [vector])[0])


def row_of(conn, user, memory_id):
    return next(r for r in compaction_memories(conn, user, KINDS) if r.id == memory_id)


def superseded_by(conn, memory_id):
    found = conn.execute("select superseded_by::text from public.memories where id = %s", (memory_id,)).fetchone()
    return found[0] if found else "gone"


def interview(conn, user, company, day: date, at: time | None, *, followup=None):
    query = (
        "insert into public.pipeline (user_id, company, stage, next_date, next_time, followup) "
        "values (%s, %s, 'recruiter screen', %s, %s, %s) returning id::text"
    )
    return conn.execute(query, (user, company, day, at, followup)).fetchone()[0]


def test_similar_pairs_finds_close_pairs_of_one_kind_only(db):
    conn, a, b = db
    s = _session(conn, a, 8)
    x, y = remember(conn, a, s, "x", axis(0)), remember(conn, a, s, "y", axis(0, 0.3))  # cosine about 0.96
    remember(conn, a, s, "an episode on the same axis", axis(0), kind="episode")
    remember(conn, a, s, "far away", axis(10))
    old = remember(conn, a, s, "an old version", axis(0))
    conn.execute("update public.memories set superseded_by = %s where id = %s", (x, old))
    remember(conn, b, _session(conn, b, 8), "someone else's", axis(0))
    assert similar_pairs(conn, a, 0.8, KINDS) == [tuple(sorted((x, y)))]
    assert similar_pairs(conn, a, 0.99, KINDS) == []
    assert set(compaction_users(conn)) >= {a, b}


def _plan_for(conn, a):
    s1, s2 = _session(conn, a, 8), _session(conn, a, 12)
    dup1 = remember(conn, a, s1, "The user led the consulting club project.", axis(0), importance=4, entities=("Consulting club",), turns=("s1:t02",))
    dup2 = remember(conn, a, s2, "The user led the five-person consulting club project.", axis(0, 0.1), turns=("s2:t04",))
    old = remember(conn, a, s1, "Velloway's screen is on Thursday.", axis(4), kind="episode")
    new = remember(conn, a, s2, "Velloway moved the screen to Friday.", axis(4, 0.2), kind="episode")
    minor = remember(conn, a, s1, "The user drinks oat milk lattes.", axis(8), kind="episode", importance=1)
    rows = {r.id: r for r in compaction_memories(conn, a, KINDS)}
    plan = Plan(
        merges=(Merge((rows[dup1], rows[dup2]), "The user led the five-person consulting club project."),),
        supersedes=(Supersede(rows[old], rows[new]),),
        drops=(rows[minor],),
    )
    return plan, dict(dup1=dup1, dup2=dup2, old=old, new=new, minor=minor, s2=str(s2))


def test_apply_merges_supersedes_and_drops_in_one_transaction(db):
    conn, a, _ = db
    plan, ids = _plan_for(conn, a)
    with as_user(conn, a):
        counts = apply_compaction(conn, a, plan, [axis(0)], [])
    assert (counts.merges, counts.merged, counts.supersedes, counts.drops, counts.skipped) == (1, 2, 1, 1, 0)
    merged = superseded_by(conn, ids["dup1"])
    assert merged not in (None, "gone") and superseded_by(conn, ids["dup2"]) == merged
    row = row_of(conn, a, merged)
    assert (row.text, row.importance, row.kind) == ("The user led the five-person consulting club project.", 4, "story")
    assert row.source_turns == ("s1:t02", "s2:t04") and row.entities == ("Consulting club",)
    assert superseded_by(conn, ids["old"]) == ids["new"] and superseded_by(conn, ids["new"]) is None
    assert superseded_by(conn, ids["minor"]) == "gone"


def test_apply_skips_an_action_whose_memory_changed_since_the_plan(db):
    conn, a, _ = db
    plan, ids = _plan_for(conn, a)
    conn.execute("delete from public.memories where id = %s", (ids["dup2"],))  # deleted on What Wren knows meanwhile
    conn.execute("update public.memories set text = 'Velloway moved it to Monday.' where id = %s", (ids["new"],))
    with as_user(conn, a):
        counts = apply_compaction(conn, a, plan, [axis(0)], [])
    assert (counts.merges, counts.supersedes, counts.drops, counts.skipped) == (0, 0, 1, 2)
    assert superseded_by(conn, ids["dup1"]) is None and superseded_by(conn, ids["old"]) is None


def test_apply_as_another_user_changes_nothing(db):
    conn, a, b = db
    plan, ids = _plan_for(conn, a)
    with as_user(conn, b):
        counts = apply_compaction(conn, a, plan, [axis(0)], [])
    assert (counts.merges, counts.supersedes, counts.drops, counts.skipped) == (0, 0, 0, 3)
    assert all(superseded_by(conn, ids[k]) is None for k in ("dup1", "dup2", "old", "new", "minor"))


def test_a_merged_memory_keeps_the_latest_last_used_at_and_the_newest_session(db):
    conn, a, _ = db
    plan, ids = _plan_for(conn, a)
    conn.execute("update public.memories set last_used_at = %s where id = %s", (NOV, ids["dup1"]))
    plan = Plan(merges=(Merge((row_of(conn, a, ids["dup1"]), row_of(conn, a, ids["dup2"])), "Merged."),))
    with as_user(conn, a):
        apply_compaction(conn, a, plan, [axis(0)], [])
    merged = row_of(conn, a, superseded_by(conn, ids["dup1"]))
    assert merged.last_used_at == NOV and merged.source_session == ids["s2"]


def test_a_drop_of_a_memory_that_replaced_others_is_skipped(db):
    # Deleting it would delete the versions it replaced too (or turn them current again), so it stays.
    conn, a, _ = db
    s = _session(conn, a, 8)
    older = remember(conn, a, s, "The user drinks lattes.", axis(8), importance=4)
    minor = remember(conn, a, s, "The user drinks oat milk lattes.", axis(8), importance=1)
    conn.execute("update public.memories set superseded_by = %s where id = %s", (minor, older))
    with as_user(conn, a):
        counts = apply_compaction(conn, a, Plan(drops=(row_of(conn, a, minor),)), [], [])
    assert (counts.drops, counts.skipped) == (0, 1)
    assert superseded_by(conn, minor) is None and superseded_by(conn, older) == minor


def test_followups_mark_a_past_current_row_within_thirty_days_once(db):
    conn, a, _ = db
    due = interview(conn, a, "Velloway Analytics", date(2026, 11, 10), time(14, 0))
    interview(conn, a, "Too Long Ago", date(2026, 10, 15), time(14, 0))
    interview(conn, a, "Still Ahead", date(2026, 11, 25), time(14, 0))
    interview(conn, a, "Asked Already", date(2026, 11, 12), None, followup="asked")
    replaced = interview(conn, a, "Velloway Analytics", date(2026, 11, 9), time(14, 0))
    conn.execute("update public.pipeline set superseded_by = %s where id = %s", (due, replaced))
    assert followups(conn, a, NOV) == ([due], [])
    with as_user(conn, a):
        counts = apply_compaction(conn, a, Plan(), [], [due])
    assert counts.followups == 1
    assert followups(conn, a, NOV) == ([], [])


def test_followups_skip_a_row_a_later_memory_names_even_by_a_shorter_name(db):
    conn, a, _ = db
    row = interview(conn, a, "Sprout Social", date(2026, 10, 10), time(14, 0))
    before, after = _session(conn, a, 9), _session(conn, a, 12)
    remember(conn, a, before, "The user is prepping for Sprout.", axis(0), entities=("Sprout Social",))
    now = datetime(2026, 10, 20, 18, tzinfo=UTC)
    assert followups(conn, a, now) == ([row], [])
    remember(conn, a, after, "The Sprout screen went well.", axis(1), kind="episode", entities=("sprout",))
    assert followups(conn, a, now) == ([], [])


def test_a_talk_later_the_same_day_counts_for_a_row_with_no_time(db):
    conn, a, _ = db
    interview(conn, a, "Quillbase", date(2026, 10, 10), None)  # a take-home due on the 10th
    evening = _session(conn, a, 10)  # 6 pm on the 10th: "I submitted the Quillbase take-home"
    remember(conn, a, evening, "The user submitted the Quillbase take-home.", axis(2), kind="episode", entities=("Quillbase",))
    assert followups(conn, a, datetime(2026, 10, 20, 18, tzinfo=UTC)) == ([], [])


def test_a_due_row_talked_about_since_is_settled_as_asked(db):
    conn, a, _ = db
    due = interview(conn, a, "Corvid Labs", date(2026, 10, 10), time(9, 0), followup="due")
    now = datetime(2026, 10, 20, 18, tzinfo=UTC)
    assert followups(conn, a, now) == ([], [])
    remember(conn, a, _session(conn, a, 12), "Corvid Labs passed on the user.", axis(3), kind="episode", entities=("Corvid",))
    assert followups(conn, a, now) == ([], [due])
    with as_user(conn, a):
        counts = apply_compaction(conn, a, Plan(), [], [], settled=[due])
    assert counts.settled == 1
    assert conn.execute("select followup from public.pipeline where id = %s", (due,)).fetchone()[0] == "asked"


def test_followups_count_a_row_with_no_time_as_the_end_of_its_day(db):
    conn, a, _ = db
    conn.execute("insert into public.profiles (user_id, timezone) values (%s, 'Pacific/Auckland')", (a,))
    row = interview(conn, a, "Quillbase", date(2026, 11, 10), None)  # a take-home due on the 10th, Auckland time
    eleven_pm = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)  # 11 pm on the 10th in Auckland (UTC+13)
    assert followups(conn, a, eleven_pm) == ([], [])
    assert followups(conn, a, eleven_pm + timedelta(hours=1, minutes=30)) == ([row], [])


def test_compact_user_end_to_end_with_a_fake_judge(db):
    conn, a, _ = db
    s1, s2 = _session(conn, a, 8), _session(conn, a, 12)
    first = remember(conn, a, s1, "The user led the consulting club project.", axis(0))
    second = remember(conn, a, s2, "The user led the consulting club project of five.", axis(0, 0.1))
    prompts = []

    def judge(prompt):
        prompts.append(prompt)
        return Judgement(groups=[GroupJudgement(group="G1", merges=[MergeJudgement(members=["M1", "M2"], text="Merged.")], supersedes=[])])

    report, plan = compact_user(conn, a, now=NOV, judge=judge, embed=lambda texts: [axis(0) for _ in texts],
                                apply=True, tracked_since=None, writing=lambda: as_user(conn, a))
    assert len(prompts) == 1 and (report.groups, report.merges, report.merged, report.skipped) == (1, 1, 2, 0)
    merged = superseded_by(conn, first)
    assert superseded_by(conn, second) == merged and row_of(conn, a, merged).text == "Merged."


def test_compaction_users_include_users_with_only_interviews(db):
    # Follow-ups come from the pipeline: a user with interviews and no memories yet still gets them.
    conn, a, b = db
    interview(conn, a, "Velloway Analytics", date(2026, 11, 10), time(14, 0))
    users = compaction_users(conn)
    assert a in users and b not in users


def test_a_merge_of_minor_memories_from_before_tracking_is_never_dropped_later(db):
    conn, a, _ = db
    s1, s2 = _session(conn, a, 8), _session(conn, a, 12)
    first = remember(conn, a, s1, "The user drinks lattes.", axis(0), kind="episode", importance=1)
    second = remember(conn, a, s2, "The user drinks oat milk lattes.", axis(0, 0.1), kind="episode", importance=2)
    conn.execute("update public.memories set created_at = %s where id = any(%s::uuid[])",
                 (datetime(2026, 11, 1, tzinfo=UTC), [first, second]))  # before usage tracking shipped
    tracked = datetime(2026, 12, 1, tzinfo=UTC)

    def merge(prompt):
        return Judgement(groups=[GroupJudgement(group="G1", merges=[MergeJudgement(members=["M1", "M2"], text="The user drinks oat milk lattes.")], supersedes=[])])

    embed = lambda texts: [axis(0) for _ in texts]  # noqa: E731
    compact_user(conn, a, now=NOV, judge=merge, embed=embed, apply=True, tracked_since=tracked, writing=lambda: as_user(conn, a))
    merged = superseded_by(conn, first)
    assert merged not in (None, "gone") and row_of(conn, a, merged).replaced
    report, _ = compact_user(conn, a, now=datetime(2027, 1, 15, tzinfo=UTC), judge=merge, embed=embed, apply=True,
                             tracked_since=tracked, writing=lambda: as_user(conn, a))
    assert report.drops == 0 and superseded_by(conn, merged) is None and superseded_by(conn, first) == merged


def test_a_memory_the_owner_edited_is_never_dropped_as_unused(db):
    # Editing it on What Wren knows is a use: a memory they fixed by hand must stay.
    from app.memory.compact import droppable
    from app.memory.store import update_memory_text

    conn, a, _ = db
    minor = remember(conn, a, _session(conn, a, 8), "The user drinks lattes.", axis(8), importance=1)
    with as_user(conn, a):
        update_memory_text(conn, a, minor, "The user drinks oat milk lattes.", axis(8))
    row = row_of(conn, a, minor)
    assert row.last_used_at is not None and not droppable(row, datetime(2027, 1, 15, tzinfo=UTC), None)


TALKED = [{"id": "x:t01", "speaker": "wren", "text": "Hi."}, {"id": "x:t02", "speaker": "user", "text": "It went fine."}]


def _talk_on(conn, user, day, *, extracted):
    query = ("insert into public.sessions (user_id, mode, started_at, transcript, extracted_at)"
             " values (%s, 'checkin', %s, %s, %s) returning id")
    started = datetime(2026, 10, day, 18, tzinfo=UTC)
    return conn.execute(query, (user, started, Jsonb(TALKED), started if extracted else None)).fetchone()[0]


def test_a_row_rewritten_after_its_event_is_reported_on_not_due(db):
    # Extraction writes pipeline news to the pipeline, never to memories: a row from a later talk is the evidence.
    conn, a, _ = db
    later = _talk_on(conn, a, 12, extracted=True)
    row = interview(conn, a, "Sprout Social", date(2026, 10, 10), time(14, 0))
    conn.execute("update public.pipeline set source_session = %s where id = %s", (later, row))
    assert followups(conn, a, datetime(2026, 10, 20, 18, tzinfo=UTC)) == ([], [])


def test_a_later_session_not_yet_extracted_holds_a_follow_up_back(db):
    conn, a, _ = db
    row = interview(conn, a, "Sprout Social", date(2026, 10, 10), time(14, 0))
    talk = _talk_on(conn, a, 12, extracted=False)  # extraction failed, was rate-limited or hasn't run
    now = datetime(2026, 10, 20, 18, tzinfo=UTC)
    assert followups(conn, a, now) == ([], [])
    conn.execute("update public.sessions set extracted_at = now() where id = %s", (talk,))
    assert followups(conn, a, now) == ([row], [])


def test_events_from_before_follow_ups_shipped_are_never_marked(db):
    # The opener asked about recent events before this shipped, and nothing recorded it.
    conn, a, _ = db
    before = interview(conn, a, "Velloway Analytics", date(2026, 10, 10), time(14, 0))
    after = interview(conn, a, "Corvid Labs", date(2026, 10, 14), time(9, 0))
    now = datetime(2026, 10, 20, 18, tzinfo=UTC)
    assert followups(conn, a, now, since=datetime(2026, 10, 12, tzinfo=UTC)) == ([after], [])
    assert set(followups(conn, a, now)[0]) == {before, after}


def test_compaction_users_can_be_limited_to_users_active_in_the_last_week(db):
    # Compaction runs only for people who used Wren lately: a session with something they said.
    conn, a, b = db
    remember(conn, a, _session(conn, a, 8), "a's story", axis(0))
    remember(conn, b, _session(conn, b, 8), "b's story", axis(1))
    _talk_on(conn, a, 14, extracted=True)  # a talked on October 14
    _session(conn, b, 14)  # b's session on the 14th has no user turn: Wren spoke, they never did
    active = compaction_users(conn, active_since=datetime(2026, 10, 10, tzinfo=UTC))
    assert a in active and b not in active
    assert {a, b} <= set(compaction_users(conn))  # no limit: everyone with memories or interviews
