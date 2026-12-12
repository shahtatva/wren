"""Nightly compaction: merge near-duplicate memories, let newer facts supersede older ones, drop minor memories nobody
used, and mark past interviews for a "how did it go?" follow-up. Design: docs/superpowers/specs/2026-12-12-compaction-design.md.
Prompt: prompts/compact.md.

Memories of one kind that sit close in embedding space form groups (group_pairs). One Gemini call per user judges
every group (judge), and the code checks what it proposes before anything is written (plan_actions): labels must
exist and share a group, a memory takes part in one action at most, and only a memory said later can supersede.
The code, not the model, sets a merged memory's kind, importance, entities, turns and session.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from pydantic import BaseModel

from app.config import Settings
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


@dataclass(frozen=True)
class Plan:
    merges: tuple[Merge, ...] = ()
    supersedes: tuple[Supersede, ...] = ()
    drops: tuple[MemoryRow, ...] = ()
    groups: int = 0
    too_big: int = 0
    refused: int = 0  # actions the model proposed and the code refused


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
    (tracked_since; None means always tracked) can be known to be unused."""
    return (
        memory.importance <= DROP_MAX_IMPORTANCE
        and memory.last_used_at is None
        and now - memory.said_at >= DROP_AFTER
        and (tracked_since is None or memory.created_at >= tracked_since)
    )


def judge(prompt: str, settings: Settings) -> Judgement:
    """One Gemini call: GEMINI_COMPACT_MODEL, or Flash when that's empty."""
    model = getattr(settings, "gemini_compact_model", "") or settings.gemini_flash_model
    return generate_json(prompt, Judgement, settings, model=model)
