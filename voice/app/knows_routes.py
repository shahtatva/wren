"""The "What Wren knows" routes: the page reads and corrects what Wren remembers. Design:
docs/superpowers/specs/2026-11-11-perch-ui-design.md ("The voice server's side").

- GET /knows: the profile, the current interviews with the dates they replaced, and the current memories.
- PATCH /knows/memories/{id} {text}: the owner's text, embedded again. DELETE removes it and its older versions.
- PATCH /knows/pipeline/{id}: corrects an interview in place. DELETE removes it and its history.
- PATCH /knows/profile: name, background and target roles. Only the fields sent change.

Each route admits the caller as POST /turn does (a signed-in adult, or the loopback dev identity) and
runs as that user, so RLS scopes every row. Refusals are JSON {code, message}. What the owner wrote is
never logged (page_calls.py).
"""

from dataclasses import replace
from datetime import date, time
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from app.memory.types import InterviewFields, KnownInterview, KnownMemory, Knows, Profile, Source
from app.page_calls import answer, when
from app.runtime import Runtime, get_runtime

router = APIRouter(prefix="/knows")

Role = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class MemoryEdit(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class InterviewEdit(BaseModel):
    """Every field the page can correct, each one required (null where it allows), because the row is
    rewritten whole: a field left out would otherwise wipe it. A blank role or note means there isn't one."""

    company: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    role: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None
    stage: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    next_date: date | None
    next_time: time | None
    notes: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None

    @field_validator("role", "notes")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return value or None

    def fields(self) -> InterviewFields:
        return InterviewFields(self.company, self.role, self.stage, self.next_date, self.next_time, self.notes)


class ProfileEdit(BaseModel):
    """Only the fields the page sends change. A blank name clears it."""

    display_name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = None
    summary: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None
    target_roles: Annotated[list[Role], Field(max_length=10)] | None = None

    @model_validator(mode="after")
    def _names_a_field(self) -> "ProfileEdit":
        if not self.model_fields_set:
            raise ValueError("name at least one field to change")
        return self

    def changes(self) -> dict[str, object]:
        empty = {"display_name": None, "summary": "", "target_roles": []}  # what each field holds when cleared
        return {name: getattr(self, name) or empty[name] for name in self.model_fields_set}


def _source(source: Source) -> dict:
    return {"mode": source.mode, "at": source.at.isoformat()}


def _memory(memory: KnownMemory) -> dict:
    return {"id": memory.id, "kind": memory.kind, "text": memory.text, "source": _source(memory.source)}


def _interview(interview: KnownInterview) -> dict:
    fields = interview.fields
    return {
        "id": interview.id, "company": fields.company, "role": fields.role, "stage": fields.stage,
        **when(fields.next_date, fields.next_time), "notes": fields.notes, "source": _source(interview.source),
        "moved_from": [when(day, at) for day, at in interview.moved_from],
    }


def _profile(profile: Profile | None) -> dict | None:
    if profile is None:
        return None
    return {"display_name": profile.display_name, "summary": profile.summary, "target_roles": list(profile.target_roles)}


def _knows(knows: Knows) -> dict:
    return {
        "timezone": knows.timezone,
        "profile": _profile(knows.profile),
        "pipeline": [_interview(interview) for interview in knows.pipeline],
        "memories": [_memory(memory) for memory in knows.memories],
        "saving": knows.saving,
    }


def _saving_here(runtime: Runtime, user_id: UUID) -> bool:
    """Whether this server is still saving one of the user's talks: the page ended it and it's still held here, or the
    extraction job has it queued. The page asks moments after "end", often before the session's end reaches the
    database, which is all load_knows can see."""
    job = runtime.extraction
    return runtime.registry.ended_for(user_id) or (job is not None and job.pending_for(user_id))


@router.get("")
async def read_knows(request: Request) -> Response:
    async def work(user_id, memory):
        knows = await memory.knows(user_id)
        if not knows.saving and _saving_here(get_runtime(request.app), user_id):
            knows = replace(knows, saving=True)
        return _knows(knows)

    return await answer(request, "knows: read", work, write=False)


@router.patch("/memories/{memory_id}")
async def edit_memory(memory_id: UUID, body: MemoryEdit, request: Request) -> Response:
    async def work(user_id, memory):
        edited = await memory.edit_memory(user_id, memory_id, body.text)
        return _memory(edited) if edited else None

    return await answer(request, "knows: edit memory", work)


@router.delete("/memories/{memory_id}")
async def delete_memory(memory_id: UUID, request: Request) -> Response:
    return await answer(request, "knows: delete memory", lambda user_id, memory: memory.delete_memory(user_id, memory_id))


@router.patch("/pipeline/{interview_id}")
async def edit_interview(interview_id: UUID, body: InterviewEdit, request: Request) -> Response:
    async def work(user_id, memory):
        edited = await memory.edit_interview(user_id, interview_id, body.fields())
        return _interview(edited) if edited else None

    return await answer(request, "knows: edit interview", work)


@router.delete("/pipeline/{interview_id}")
async def delete_interview(interview_id: UUID, request: Request) -> Response:
    return await answer(request, "knows: delete interview", lambda user_id, memory: memory.delete_interview(user_id, interview_id))


@router.patch("/profile")
async def edit_profile(body: ProfileEdit, request: Request) -> Response:
    async def work(user_id, memory):
        return _profile(await memory.edit_profile(user_id, body.changes()))

    return await answer(request, "knows: edit profile", work)
