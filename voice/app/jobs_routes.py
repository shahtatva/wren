"""The jobs routes: the Practice page lists the jobs someone is going for, and saves, corrects and deletes them. Design:
docs/superpowers/specs/2026-12-31-guided-mock-design.md.

- GET /jobs: the saved jobs, newest first, and the upcoming interviews at companies that have none.
- POST /jobs: plans its questions from the description, then saves it. A job that couldn't be planned is saved too, and
  its mock asks the standard questions.
- PATCH /jobs/{id}: the whole form. It's planned again only if something changed, or if it never was.
- DELETE /jobs/{id}.

A job goes out with how many questions its mock asks, never the questions: the interviewer asks them. Admission and
refusals are page_calls', as for /knows. Planning takes seconds and every user shares one database connection, so it
never runs inside a transaction.
"""

from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, StringConstraints

from app.memory.types import InterviewType, Job, JobFields, PipelineEntry, Plan, Practice
from app.mock import same_company
from app.page_calls import answer, when
from app.questions import interview_type, standard_questions
from app.runtime import get_runtime

router = APIRouter(prefix="/jobs")

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class JobForm(BaseModel):
    """The whole form, every time. The page says so when a post is too long: it's refused here, never cut."""

    company: Name
    role: Name
    interview_type: InterviewType
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000)]

    def fields(self) -> JobFields:
        return JobFields(self.company, self.role, self.interview_type, self.description)


def _job(job: Job, interviews: tuple[PipelineEntry, ...]) -> dict:
    """interviews are soonest first, so its date is its company's next one."""
    fields = job.fields
    interview = next((entry for entry in interviews if same_company(fields.company, entry.company)), None)
    return {
        "id": job.id, "company": fields.company, "role": fields.role, "interview_type": fields.interview_type,
        "description": fields.description, "planned": bool(job.questions),
        "questions": len(job.questions or standard_questions(None)) + 1,  # the closer is the last one
        **when(interview.next_date if interview else None, interview.next_time if interview else None),
    }


def _interview(entry: PipelineEntry) -> dict:
    return {
        "id": entry.id, "company": entry.company, "role": entry.role, "interview_type": interview_type(entry.stage),
        **when(entry.next_date, entry.next_time),
    }


def _practice(practice: Practice) -> dict:
    companies = [job.fields.company for job in practice.jobs]
    return {
        "jobs": [_job(job, practice.interviews) for job in practice.jobs],
        "interviews": [
            _interview(entry) for entry in practice.interviews
            if not any(same_company(company, entry.company) for company in companies)
        ],
    }


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _plan(request: Request, fields: JobFields) -> Plan | None:
    planner = get_runtime(request.app).planner
    return await planner(fields) if planner is not None else None


@router.get("")
async def list_jobs(request: Request) -> Response:
    async def work(user_id, memory):
        return _practice(await memory.practice(user_id, _now()))

    return await answer(request, "listing the jobs", work, write=False)


@router.post("")
async def add_job(body: JobForm, request: Request) -> Response:
    async def work(user_id, memory):
        practice = await memory.practice(user_id, _now())  # first: with no database, nobody waits for a plan
        job = await memory.save_job(user_id, body.fields(), await _plan(request, body.fields()))
        return _job(job, practice.interviews)

    return await answer(request, "saving a job", work)


@router.patch("/{job_id}")
async def edit_job(job_id: UUID, body: JobForm, request: Request) -> Response:
    async def work(user_id, memory):
        job, fields = await memory.load_job(user_id, job_id), body.fields()
        if job is not None and (fields != job.fields or not job.questions):
            job = await memory.save_job(user_id, fields, await _plan(request, fields), job_id)
        return None if job is None else _job(job, (await memory.practice(user_id, _now())).interviews)

    return await answer(request, "editing a job", work)


@router.delete("/{job_id}")
async def delete_job(job_id: UUID, request: Request) -> Response:
    return await answer(request, "deleting a job", lambda user_id, memory: memory.delete_job(user_id, job_id))
