"""Nightly compaction: merge near-duplicate memories, let newer facts supersede older ones, drop minor memories nobody
used, and mark past interviews for a "how did it go?" follow-up. Design: docs/superpowers/specs/2026-12-12-compaction-design.md.
Prompt: prompts/compact.md.

Memories of one kind that sit close in embedding space form groups (group_pairs). One Gemini call per user judges
every group (judge), and the code checks what it proposes before anything is written (plan_actions): labels must
exist and share a group, a memory takes part in one action at most, and only a memory said later can supersede.
The code, not the model, sets a merged memory's kind, importance, entities, turns and session.
"""

import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from google.genai import errors
from pydantic import BaseModel

from app.config import Settings
from app.memory import store
from app.mock import same_company
from app.memory.llm import generate_json
from app.memory.types import MEMORY_KINDS, MemoryRow

PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "compact.md"
KINDS = MEMORY_KINDS
SIMILARITY = 0.80  # cosine similarity that joins two memories of one kind into a group
MAX_GROUP = 8  # a bigger group is skipped and counted: one prompt shouldn't weigh a dozen memories at once
MAX_MERGED_CHARS = 300
DROP_MAX_IMPORTANCE = 2
DROP_AFTER = timedelta(days=30)
FOLLOWUP_WITHIN = timedelta(days=30)
RETRY_AFTER_S = 30.0  # one more try after a Gemini server error
JUDGE_TIMEOUT_MS = 180_000  # gemini-4-hydrogen took 41 s on a two-memory prompt; the client's default is 60 s
ACTIVE_WITHIN = timedelta(days=7)  # a run compacts only users with a session this recent (the owner's call, 2026-12-12)


def _distinct(values: Iterable[str], *, ignore_case: bool = False) -> tuple[str, ...]:
    seen, kept = set(), []
    for value in values:
        key = value.casefold() if ignore_case else value
        if key not in seen:
            seen.add(key)
            kept.append(value)
    return tuple(kept)


@dataclass(frozen=True)
class Merge:
    """Memories that say the same thing, and the one text that replaces them."""

    members: tuple[MemoryRow, ...]
    text: str

    @property
    def newest(self) -> MemoryRow:
        return max(self.members, key=lambda m: (m.said_at, m.created_at))

    @property
    def kind(self) -> str:
        return self.members[0].kind

    @property
    def importance(self) -> int:
        return max(m.importance for m in self.members)

    @property
    def entities(self) -> tuple[str, ...]:
        return _distinct((e for m in self.members for e in m.entities), ignore_case=True)

    @property
    def source_turns(self) -> tuple[str, ...]:
        return _distinct(t for m in self.members for t in m.source_turns)

    @property
    def source_session(self) -> str | None:
        return self.newest.source_session

    @property
    def said_at(self) -> datetime:
        return self.newest.said_at

    @property
    def last_used_at(self) -> datetime | None:
        used = [m.last_used_at for m in self.members if m.last_used_at is not None]
        return max(used) if used else None


class Supersede(NamedTuple):
    old: MemoryRow
    new: MemoryRow


class FollowUp(NamedTuple):
    """A pipeline row to mark as a "how did it go?" follow-up, or to settle: its id, company and when it happened."""

    id: str
    company: str
    at: datetime


@dataclass(frozen=True)
class Plan:
    merges: tuple[Merge, ...] = ()
    supersedes: tuple[Supersede, ...] = ()
    drops: tuple[MemoryRow, ...] = ()
    groups: int = 0
    too_big: int = 0
    refused: int = 0  # actions the model proposed and the code refused
    due: tuple[FollowUp, ...] = ()  # rows to mark as follow-ups
    settled: tuple[FollowUp, ...] = ()  # due rows talked about since: marked asked


class MergeJudgement(BaseModel):
    members: list[str]
    text: str


class SupersedeJudgement(BaseModel):
    old: str
    new: str


class GroupJudgement(BaseModel):
    group: str
    merges: list[MergeJudgement]
    supersedes: list[SupersedeJudgement]


class Judgement(BaseModel):
    groups: list[GroupJudgement]


def group_pairs(pairs: Iterable[tuple[str, str]], max_size: int = MAX_GROUP) -> tuple[list[list[str]], int]:
    """Join similar pairs into groups (connected pairs share a group). Groups come sorted by their smallest id, with
    their members sorted. Returns the groups no bigger than max_size, and how many bigger ones were left out."""
    parent: dict[str, str] = {}

    def root(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        ra, rb = root(a), root(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    members: dict[str, list[str]] = {}
    for x in parent:
        members.setdefault(root(x), []).append(x)
    groups = sorted((sorted(g) for g in members.values()), key=lambda g: g[0])
    kept = [g for g in groups if len(g) <= max_size]
    return kept, len(groups) - len(kept)


def judge_prompt(groups: list[list[MemoryRow]]) -> tuple[str, dict[str, MemoryRow]]:
    """The prompt, and what each label stands for. Labels (M1, M2, ...) run across the whole prompt. The model sees
    kind, date, importance and text: never ids or entities."""
    labels: dict[str, MemoryRow] = {}
    blocks = []
    for g, rows in enumerate(groups, start=1):
        lines = [f"G{g}"]
        for row in rows:
            label = f"M{len(labels) + 1}"
            labels[label] = row
            lines.append(f"[{label}] {row.kind} · said {row.said_at:%Y-%m-%d} · importance {row.importance} · {row.text}")
        blocks.append("\n".join(lines))
    return PROMPT_FILE.read_text(encoding="utf-8").format(groups="\n\n".join(blocks)), labels


def plan_actions(
    groups: list[list[MemoryRow]], labels: dict[str, MemoryRow], judgement: Judgement
) -> tuple[list[Merge], list[Supersede], int]:
    """What the code accepts from the model's judgement, in its order, and how many actions it refused."""
    group_of = {row.id: g for g, rows in enumerate(groups) for row in rows}
    used: set[str] = set()
    merges: list[Merge] = []
    supersedes: list[Supersede] = []
    refused = 0

    def rows(names: Sequence[str]) -> list[MemoryRow] | None:
        found = [labels.get(name) for name in names]
        if any(row is None for row in found) or len({row.id for row in found}) != len(found):
            return None
        if len({group_of.get(row.id) for row in found}) != 1 or any(row.id in used for row in found):
            return None
        return found

    for group in judgement.groups:
        for merge in group.merges:
            members, text = rows(merge.members), " ".join(merge.text.split())
            if not members or len(members) < 2 or len({m.kind for m in members}) != 1 or not text or len(text) > MAX_MERGED_CHARS:
                refused += 1
                continue
            used.update(m.id for m in members)
            merges.append(Merge(tuple(members), text))
        for supersede in group.supersedes:
            pair = rows([supersede.old, supersede.new])
            if not pair or pair[1].said_at <= pair[0].said_at:
                refused += 1
                continue
            used.update(m.id for m in pair)
            supersedes.append(Supersede(*pair))
    return merges, supersedes, refused


def droppable(memory: MemoryRow, now: datetime, tracked_since: datetime | None) -> bool:
    """A minor memory no reply ever used, said at least DROP_AFTER ago. Only one created after usage tracking shipped
    (tracked_since; None means always tracked) can be known to be unused. Never one that replaced others: dropping it
    deletes them too (else they'd turn current again), and they may be protected, or more important than it."""
    return (
        memory.importance <= DROP_MAX_IMPORTANCE
        and not memory.replaced
        and memory.last_used_at is None
        and now - memory.said_at >= DROP_AFTER
        and (tracked_since is None or memory.created_at >= tracked_since)
    )


def judge(prompt: str, settings: Settings, *, sleep: Callable[[float], None] = time.sleep) -> Judgement:
    """One Gemini call: GEMINI_COMPACT_MODEL, or Flash when that's empty. A server error (an overloaded model, which
    the first real dry run met) is tried once more after RETRY_AFTER_S. A rate limit isn't: the quota won't come back
    within the night's run, so that user waits for the next night."""
    model = settings.gemini_compact_model or settings.gemini_flash_model
    try:
        return generate_json(prompt, Judgement, settings, model=model, timeout_ms=JUDGE_TIMEOUT_MS)
    except errors.ServerError:
        sleep(RETRY_AFTER_S)
    return generate_json(prompt, Judgement, settings, model=model, timeout_ms=JUDGE_TIMEOUT_MS)


def followup_changes(
    conn, user_id, now: datetime, *, since: datetime | None = None, schema: str = "public"
) -> tuple[list[FollowUp], list[FollowUp]]:
    """Which pipeline rows become "how did it go?" follow-ups (due), and which due ones were talked about since and
    are settled (asked).

    Talked about: a current memory from a session after the event names the company, by the app's company match
    (whole words, so "Velloway" counts for "Velloway Analytics"), or the row itself came from a session after the
    event (extraction writes pipeline news to the pipeline, never to memories). A later session that isn't extracted
    yet holds a row back: what was said there isn't known. An event before `since` (when this shipped) is never
    marked, since the opener asked about recent events before then and nothing recorded it."""
    candidates = store.followup_candidates(conn, user_id, now, FOLLOWUP_WITHIN, schema=schema)
    if not candidates:
        return [], []
    first = min(after for _, _, _, after, _, _ in candidates)
    mentions = store.mentions_after(conn, user_id, first, schema=schema)
    pending = store.unextracted_after(conn, user_id, first, schema=schema)
    due, settled = [], []
    for row_id, company, at, after, state, reported_at in candidates:
        talked = (reported_at is not None and reported_at > after) or any(
            said > after and any(same_company(name, company) for name in names) for said, names in mentions
        )
        waiting = any(started > after for started in pending)
        if state is None and not talked and not waiting and (since is None or at >= since):
            due.append(FollowUp(row_id, company, at))
        elif state == "due" and talked:
            settled.append(FollowUp(row_id, company, at))
    return due, settled


def _said_order(row: MemoryRow) -> tuple:
    return (row.said_at, row.kind, row.text, row.id)


@dataclass(frozen=True)
class UserReport:
    """One user's run, in counts only: what it proposed in a dry run, what it wrote with apply."""

    groups: int = 0
    too_big: int = 0
    merges: int = 0
    merged: int = 0  # memories merged away
    supersedes: int = 0
    drops: int = 0
    followups: int = 0
    settled: int = 0  # due follow-ups talked about since, marked asked
    refused: int = 0
    skipped: int = 0


def compact_user(
    conn,
    user_id,
    *,
    now: datetime,
    judge: Callable[[str], Judgement],
    embed: Callable[[list[str]], list[list[float]]],
    apply: bool,
    tracked_since: datetime | None,
    drops: bool = True,
    followups: bool = True,
    similarity: float = SIMILARITY,
    schema: str = "public",
    writing: Callable[[], AbstractContextManager] | None = None,
) -> tuple[UserReport, Plan]:
    """Compact one user's memories: group them, judge the groups (one call, none without groups), plan the drops and
    follow-ups, and with apply write it all. Reads run on conn as it is (the owner, filtering by user). The write
    runs inside writing() (the live job passes as_user, so RLS applies) after the merged texts are embedded."""
    rows = store.compaction_memories(conn, user_id, KINDS, schema=schema)
    by_id = {row.id: row for row in rows}
    ids, too_big = group_pairs(store.similar_pairs(conn, user_id, similarity, KINDS, schema=schema))
    # Oldest said first, within a group and across groups, so the model reads each story in order, and the prompt
    # doesn't depend on ids (evals cache the judgement by its prompt, and their ids are new every run). A row that
    # changed between the two reads leaves its group, and a group left with one member isn't sent.
    groups = sorted(
        (g for g in (sorted((by_id[i] for i in group if i in by_id), key=_said_order) for group in ids) if len(g) >= 2),
        key=lambda g: _said_order(g[0]),
    )
    merges: list[Merge] = []
    supersedes: list[Supersede] = []
    refused = 0
    if groups:
        prompt, labels = judge_prompt(groups)
        merges, supersedes, refused = plan_actions(groups, labels, judge(prompt))
    touched = {m.id for merge in merges for m in merge.members} | {m.id for pair in supersedes for m in pair}
    dropped = tuple(row for row in rows if drops and row.id not in touched and droppable(row, now, tracked_since))
    due, settled = followup_changes(conn, user_id, now, since=tracked_since, schema=schema) if followups else ([], [])
    plan = Plan(tuple(merges), tuple(supersedes), dropped, len(groups), too_big, refused, tuple(due), tuple(settled))
    report = UserReport(
        groups=len(groups), too_big=too_big, merges=len(merges), merged=sum(len(m.members) for m in merges),
        supersedes=len(supersedes), drops=len(dropped), followups=len(due), settled=len(settled), refused=refused,
    )
    if not apply or not (merges or supersedes or dropped or due or settled):
        return report, plan
    embeddings = embed([merge.text for merge in merges]) if merges else []
    with writing() if writing is not None else nullcontext():
        counts = store.apply_compaction(
            conn, user_id, plan, embeddings, [f.id for f in due], settled=[f.id for f in settled], schema=schema,
        )
    return replace(
        report, merges=counts.merges, merged=counts.merged, supersedes=counts.supersedes, drops=counts.drops,
        followups=counts.followups, settled=counts.settled, skipped=counts.skipped,
    ), plan
