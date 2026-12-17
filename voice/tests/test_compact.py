from datetime import datetime, timedelta, timezone

from app.memory.compact import (
    DROP_AFTER,
    MAX_MERGED_CHARS,
    GroupJudgement,
    Judgement,
    Merge,
    MergeJudgement,
    SupersedeJudgement,
    droppable,
    group_pairs,
    judge_prompt,
    plan_actions,
)
from app.memory.types import MemoryRow

UTC = timezone.utc
DAY0 = datetime(2026, 10, 1, 18, tzinfo=UTC)


def mem(id, text="The user led the consulting club project.", *, kind="story", importance=3, day=0, entities=(),
        turns=(), session=None, used=None, created=None) -> MemoryRow:
    said = DAY0 + timedelta(days=day)
    return MemoryRow(id, kind, text, tuple(entities), importance, tuple(turns), session or f"s{day}", said,
                     created or said, used)


def judged(*groups: GroupJudgement) -> Judgement:
    return Judgement(groups=list(groups))


def group(name, merges=(), supersedes=()) -> GroupJudgement:
    return GroupJudgement(
        group=name,
        merges=[MergeJudgement(members=list(members), text=text) for members, text in merges],
        supersedes=[SupersedeJudgement(old=old, new=new) for old, new in supersedes],
    )


def test_pairs_join_into_groups_and_oversized_groups_are_counted_not_returned():
    assert group_pairs([("a", "b"), ("b", "c"), ("d", "e")], max_size=2) == ([["d", "e"]], 1)
    assert group_pairs([("e", "d"), ("b", "a"), ("c", "b")]) == ([["a", "b", "c"], ["d", "e"]], 0)
    assert group_pairs([]) == ([], 0)


def test_the_prompt_labels_every_memory_and_shows_no_ids():
    a = mem("0b8d1f4e-aaaa", "The user cut donor churn by 12 percent.", day=0, importance=4, entities=("Corvid",))
    b = mem("0b8d1f4e-bbbb", "The user cut donor churn by 15 percent.", day=7)
    c = mem("0b8d1f4e-cccc", "Velloway moved the screen to Friday.", kind="episode", day=3)
    prompt, labels = judge_prompt([[a, b], [c]])
    assert labels == {"M1": a, "M2": b, "M3": c}
    assert "G1\n[M1] story · said 2026-10-01 · importance 4 · The user cut donor churn by 12 percent." in prompt
    assert "[M2] story · said 2026-10-08 · importance 3 · The user cut donor churn by 15 percent." in prompt
    assert "G2\n[M3] episode · said 2026-10-04 · importance 3 · Velloway moved the screen to Friday." in prompt
    assert "0b8d1f4e" not in prompt and "Corvid" not in prompt


def labelled(*groups):
    prompt, labels = judge_prompt([list(g) for g in groups])
    return [list(g) for g in groups], labels


def test_plan_refuses_unknown_and_cross_group_labels():
    a, b, c, d = mem("a"), mem("b", day=1), mem("c", day=2), mem("d", day=3)
    groups, labels = labelled([a, b], [c, d])
    merges, supersedes, refused = plan_actions(groups, labels, judged(
        group("G1", merges=[(["M1", "M9"], "The user led it.")], supersedes=[("M2", "M3")]),
        group("G2", supersedes=[("M3", "M4")]),
    ))
    assert merges == [] and supersedes == [(c, d)] and refused == 2


def test_plan_uses_each_memory_once_first_action_wins():
    a, b, c = mem("a"), mem("b", day=1), mem("c", day=2)
    groups, labels = labelled([a, b, c])
    merges, supersedes, refused = plan_actions(groups, labels, judged(
        group("G1", merges=[(["M1", "M2"], "The user led the consulting club project.")],
              supersedes=[("M2", "M3"), ("M1", "M3")]),
    ))
    assert [m.members for m in merges] == [(a, b)] and supersedes == [] and refused == 2


def test_a_supersede_needs_the_new_memory_said_strictly_later():
    old, new = mem("old", day=0), mem("new", day=5)
    same_a, same_b = mem("x", day=2, session="s"), mem("y", day=2, session="s")
    groups, labels = labelled([old, new], [same_a, same_b])
    _, supersedes, refused = plan_actions(groups, labels, judged(
        group("G1", supersedes=[("M2", "M1")]),  # "new" is the older one
        group("G2", supersedes=[("M3", "M4")]),  # the same session
    ))
    assert supersedes == [] and refused == 2
    _, supersedes, refused = plan_actions(groups, labels, judged(group("G1", supersedes=[("M1", "M2")])))
    assert supersedes == [(old, new)] and refused == 0


def test_a_merge_needs_two_members_and_a_text_of_at_most_300_characters():
    a, b, c, d = mem("a"), mem("b", day=1), mem("c", day=2), mem("d", day=3)
    groups, labels = labelled([a, b, c, d])
    merges, _, refused = plan_actions(groups, labels, judged(group("G1", merges=[
        (["M1"], "Only one member."),
        (["M1", "M1"], "The same member twice."),
        (["M2", "M3"], "   "),
        (["M3", "M4"], "x" * (MAX_MERGED_CHARS + 1)),
        (["M1", "M2"], "  The user led   the project.  "),
    ])))
    assert refused == 4
    assert [(m.members, m.text) for m in merges] == [((a, b), "The user led the project.")]


def test_a_merge_takes_the_highest_importance_union_of_entities_and_turns_and_the_newest_session():
    used_late, used_early = DAY0 + timedelta(days=20), DAY0 + timedelta(days=9)
    a = mem("a", importance=2, day=0, entities=("Corvid Labs", "Tableau"), turns=("s0:t02",), session="s0", used=used_early)
    b = mem("b", importance=4, day=6, entities=("corvid labs", "Priya"), turns=("s6:t03", "s0:t02"), session="s6")
    c = mem("c", importance=1, day=3, entities=(), turns=("s3:t01",), session="s3", used=used_late)
    merge = Merge((a, b, c), "The user built a Tableau dashboard for Corvid Labs.")
    assert merge.kind == "story" and merge.importance == 4
    assert merge.entities == ("Corvid Labs", "Tableau", "Priya")
    assert merge.source_turns == ("s0:t02", "s6:t03", "s3:t01")
    assert merge.source_session == "s6" and merge.said_at == b.said_at
    assert merge.last_used_at == used_late
    assert Merge((mem("p"), mem("q", day=1)), "t").last_used_at is None


def test_droppable_needs_low_importance_no_use_thirty_days_and_tracked_creation():
    now = DAY0 + DROP_AFTER
    tracked = DAY0 - timedelta(days=1)
    minor = mem("m", importance=2, day=0)
    assert droppable(minor, now, tracked)  # exactly thirty days
    assert droppable(minor, now, None)  # None: every memory's use was tracked
    assert not droppable(mem("m", importance=3), now, tracked)
    assert not droppable(mem("m", importance=1, used=DAY0 + timedelta(days=2)), now, tracked)
    assert not droppable(minor, now - timedelta(seconds=1), tracked)
    assert not droppable(mem("m", importance=1, created=tracked - timedelta(days=1)), now, tracked)


def test_compact_user_calls_no_model_without_groups_and_writes_nothing_in_a_dry_run(monkeypatch):
    from app.memory import compact, store

    rows = [mem("a", importance=1, day=0), mem("b", day=1), mem("c", day=2)]
    pairs: list[tuple[str, str]] = []
    monkeypatch.setattr(store, "compaction_memories", lambda conn, user_id, kinds, schema="public": rows)
    monkeypatch.setattr(store, "similar_pairs", lambda conn, user_id, threshold, kinds, schema="public": pairs)
    monkeypatch.setattr(compact, "followup_changes",
                        lambda conn, user_id, now, since=None, schema="public": ([compact.FollowUp("p1", "Velloway", DAY0)], []))

    def no_write(*args, **kwargs):
        raise AssertionError("a dry run wrote something")

    monkeypatch.setattr(store, "apply_compaction", no_write)
    calls = []

    def judge(prompt):
        calls.append(prompt)
        return Judgement(groups=[group("G1", supersedes=[("M1", "M2")])])

    now = DAY0 + DROP_AFTER
    report, plan = compact.compact_user(None, "u", now=now, judge=judge, embed=no_write, apply=False, tracked_since=None)
    assert calls == [] and (report.groups, report.drops, report.followups) == (0, 1, 1)
    assert plan.drops == (rows[0],)

    pairs.append(("b", "c"))
    report, plan = compact.compact_user(None, "u", now=now, judge=judge, embed=no_write, apply=False, tracked_since=None)
    assert len(calls) == 1 and (report.groups, report.supersedes) == (1, 1) and plan.supersedes == ((rows[1], rows[2]),)
    report, _ = compact.compact_user(None, "u", now=now, judge=judge, embed=no_write, apply=False, tracked_since=None,
                                     drops=False, followups=False)
    assert (report.drops, report.followups) == (0, 0)


def test_judge_tries_once_more_after_a_server_error_and_never_after_a_rate_limit(monkeypatch):
    from google.genai import errors

    from app.memory import compact

    calls, waits = [], []
    answers = [errors.ServerError(503, {"error": {"code": 503, "message": "overloaded"}}), Judgement(groups=[])]

    def generate(prompt, schema, settings, model, timeout_ms=None):
        assert timeout_ms == compact.JUDGE_TIMEOUT_MS
        calls.append(model)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(compact, "generate_json", generate)
    settings = type("S", (), {"gemini_compact_model": "", "gemini_flash_model": "flash"})()
    assert compact.judge("p", settings, sleep=waits.append) == Judgement(groups=[])
    assert calls == ["flash", "flash"] and waits == [compact.RETRY_AFTER_S]

    answers[:] = [errors.ClientError(429, {"error": {"code": 429, "message": "quota"}})]
    try:
        compact.judge("p", settings, sleep=waits.append)
        raise AssertionError("a rate limit was retried")
    except errors.ClientError:
        pass
    assert waits == [compact.RETRY_AFTER_S]


def test_the_prompt_is_the_same_whatever_the_ids(monkeypatch):
    # Eval runs insert the same memories under new random ids each time, and cache the judgement by its prompt.
    from app.memory import compact, store

    def run(ids):
        rows = [mem(ids[0], "The user cut churn by 15 percent.", day=7), mem(ids[1], "The user cut churn by 12 percent.", day=0),
                mem(ids[2], "Velloway moved the screen to Friday.", kind="episode", day=3),
                mem(ids[3], "Velloway's screen is on Thursday.", kind="episode", day=1)]
        pairs = [(min(ids[0], ids[1]), max(ids[0], ids[1])), (min(ids[2], ids[3]), max(ids[2], ids[3]))]
        monkeypatch.setattr(store, "compaction_memories", lambda conn, user_id, kinds, schema="public": rows)
        monkeypatch.setattr(store, "similar_pairs", lambda conn, user_id, threshold, kinds, schema="public": pairs)
        prompts = []
        compact.compact_user(None, "u", now=DAY0, judge=lambda p: prompts.append(p) or Judgement(groups=[]), embed=None,
                             apply=False, tracked_since=None, followups=False)
        return prompts[0]

    first, second = run(["a1", "a2", "a3", "a4"]), run(["z4", "b3", "c2", "a1"])
    assert first == second
    assert first.index("12 percent") < first.index("15 percent") < first.index("Thursday") < first.index("Friday")


def test_a_memory_that_replaced_others_is_never_dropped():
    # Dropping it deletes the versions it replaced too: a merge's protected members, or an important fact a minor
    # correction superseded. So only a memory that replaced nothing can be dropped.
    now = DAY0 + DROP_AFTER
    merged = MemoryRow("m", "episode", "The user likes oat milk lattes.", (), 1, (), "s0", DAY0, DAY0, None, replaced=True)
    assert not droppable(merged, now, None)


def test_the_prompt_merges_a_one_detail_correction_and_never_hides_a_fact_still_true():
    from app.memory.compact import PROMPT_FILE

    prompt = PROMPT_FILE.read_text(encoding="utf-8")
    assert "corrects one detail" in prompt and "keeps every other detail" in prompt
    assert "rejection" not in prompt.lower() or "still true" in prompt
