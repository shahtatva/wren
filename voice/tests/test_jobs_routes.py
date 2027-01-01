"""The jobs routes, against a fake memory and planner: who may call them, what they return, and when they plan."""

import asyncio
import logging
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, time
from types import SimpleNamespace
from uuid import UUID, uuid4

import psycopg
import pytest
from starlette.testclient import TestClient

from app.main import app
from app.memory.live import MemoryOff, NoMemory
from app.memory.types import Job, JobFields, PipelineEntry, Plan, Practice
from tests.voice_fakes import ORIGIN, PLAN, USER, FakeAuth, FakeChat, make_runtime

TOKEN = "good-token"
BODY = {
    "company": "Sprout Social", "role": "BDR", "interview_type": "hiring_manager", "description": "Call offices.\nThey want grit.",
}
JOB = Job(str(uuid4()), JobFields(**BODY), "You'd call offices.", PLAN)
SPROUT = PipelineEntry("sprout social, inc.", "BDR", "recruiter screen", date(2027, 1, 8), time(11, 0), None, str(uuid4()))
VELLOWAY = PipelineEntry("Velloway", None, "Final panel", date(2027, 1, 12), None, "Bring numbers.", str(uuid4()))
SAVED = {"id": JOB.id, **BODY, "questions": 5, "planned": True, "next_date": "2027-01-08", "next_time": "11:00"}


class JobsMemory(NoMemory):
    """Memory that's on and holds one job, or none. It records what it was asked to change, and every call raises
    `fail` when it's set."""

    def __init__(self, saved: Job | None = None, fail: Exception | None = None):
        super().__init__("test")
        self.status, self.saved, self.fail, self.calls = "on", saved, fail, []

    def _call(self, *call):
        self.calls.append(call)
        if self.fail:
            raise self.fail

    async def practice(self, user_id, now):
        self._call("practice", user_id)
        return Practice((self.saved,) if self.saved else (), (SPROUT, VELLOWAY))

    async def load_job(self, user_id, job_id):
        self._call("load_job", user_id, job_id)
        return self.saved if self.saved and str(job_id) == self.saved.id else None

    async def save_job(self, user_id, fields, plan, job_id=None):
        self._call("save_job", user_id, fields, job_id)
        self.saved = Job(str(job_id or JOB.id), fields, plan.summary if plan else None, plan.questions if plan else ())
        return self.saved

    async def delete_job(self, user_id, job_id):
        self._call("delete_job", user_id, job_id)
        return self.saved is not None and str(job_id) == self.saved.id


@contextmanager
def serve(memory=None, *, saved=None, plan=Plan("You'd call offices.", PLAN), adult=True, host="203.0.113.9"):
    """The voice server, called from `host`, with a planner that keeps the fields it was given in `planned`."""
    memory, planned = memory if memory is not None else JobsMemory(saved), []

    async def planner(fields):
        planned.append(fields)
        return plan

    app.state.runtime = make_runtime(FakeChat([]), memory=memory, auth=FakeAuth({TOKEN: USER}), adult=adult)
    app.state.runtime.planner = planner
    try:
        with TestClient(app, client=(host, 50000)) as http:
            def call(method, path, body=None, token=TOKEN, origin=ORIGIN):
                headers = {"origin": origin} if origin else {}
                if token:
                    headers["authorization"] = f"Bearer {token}"
                return http.request(method, path, json=body, headers=headers)

            yield SimpleNamespace(call=call, memory=memory, planned=planned)
    finally:
        app.state.runtime = None


ROUTES = [
    ("GET", "/jobs", None),
    ("POST", "/jobs", BODY),
    ("PATCH", f"/jobs/{JOB.id}", BODY),
    ("DELETE", f"/jobs/{JOB.id}", None),
]


def test_the_list_has_the_jobs_and_the_interviews_that_have_none():
    with serve(saved=JOB) as server:
        response = server.call("GET", "/jobs")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "jobs": [SAVED],
        "interviews": [{  # Sprout's is the job's own date, whatever case its name is in
            "id": VELLOWAY.id, "company": "Velloway", "role": None, "interview_type": "final_round",
            "next_date": "2027-01-12", "next_time": None,
        }],
    }


def test_with_no_jobs_every_interview_is_listed():
    with serve() as server:
        listed = server.call("GET", "/jobs").json()
    assert listed["jobs"] == [] and [i["interview_type"] for i in listed["interviews"]] == ["recruiter_screen", "final_round"]


def test_saving_a_job_plans_it_and_tells_the_page_only_how_many():
    with serve() as server:
        response = server.call("POST", "/jobs", BODY)
    assert response.status_code == 200 and response.json() == SAVED
    assert server.planned == [JOB.fields] and ("save_job", USER, JOB.fields, None) in server.memory.calls


def test_a_job_that_cant_be_planned_is_saved_all_the_same():
    with serve(plan=None) as server:
        response = server.call("POST", "/jobs", BODY)
    assert response.status_code == 200 and (response.json()["planned"], response.json()["questions"]) == (False, 5)


def test_an_edit_plans_again_only_when_it_has_to():
    with serve(saved=JOB) as server:
        assert server.call("PATCH", f"/jobs/{JOB.id}", BODY).json() == SAVED
        assert server.planned == []  # nothing changed
        assert server.call("PATCH", f"/jobs/{JOB.id}", {**BODY, "role": "AE"}).json() == {**SAVED, "role": "AE"}
        assert [fields.role for fields in server.planned] == ["AE"]
        assert server.call("PATCH", f"/jobs/{uuid4()}", BODY).status_code == 404 and len(server.planned) == 1
    with serve(saved=replace(JOB, questions=())) as server:
        server.call("PATCH", f"/jobs/{JOB.id}", BODY)
        assert len(server.planned) == 1  # never planned, so saving it again is the retry


def test_a_job_deleted_while_it_was_being_planned_is_a_404():
    class Gone(JobsMemory):
        async def save_job(self, user_id, fields, plan, job_id=None):
            return None

    with serve(Gone(JOB)) as server:
        assert server.call("PATCH", f"/jobs/{JOB.id}", {**BODY, "role": "AE"}).status_code == 404


def test_a_delete_answers_204_then_404():
    with serve(saved=JOB) as server:
        assert server.call("DELETE", f"/jobs/{JOB.id}").status_code == 204
        response = server.call("DELETE", f"/jobs/{uuid4()}")
        assert response.status_code == 404 and response.json()["code"] == "not_found"
        assert ("delete_job", USER, UUID(JOB.id)) in server.memory.calls


@pytest.mark.parametrize("change", [
    {"company": " "}, {"role": ""}, {"description": "\n "}, {"company": "x" * 201}, {"role": "x" * 201},
    {"description": "x" * 20_001}, {"interview_type": "phone"},
])
def test_a_job_keeps_to_its_limits_and_is_never_cut(change):
    with serve(saved=JOB) as server:
        assert server.call("POST", "/jobs", {**BODY, **change}).status_code == 422
        assert server.call("PATCH", f"/jobs/{JOB.id}", {**BODY, **change}).status_code == 422
        assert server.planned == [] and server.memory.calls == []
        assert server.call("POST", "/jobs", {**BODY, "description": "x" * 20_000}).status_code == 200


@pytest.mark.parametrize("field", list(BODY))
def test_a_job_is_always_sent_whole(field):
    with serve(saved=JOB) as server:
        body = {key: value for key, value in BODY.items() if key != field}
        assert server.call("PATCH", f"/jobs/{JOB.id}", body).status_code == 422 and server.memory.calls == []


@pytest.mark.parametrize("method, path, body", ROUTES)
def test_only_a_signed_in_adult_on_the_page_gets_in(method, path, body):
    for options, call, status in (
        ({}, {"token": None}, 401), ({}, {"origin": "https://elsewhere.example"}, 403), ({"adult": False}, {}, 403),
        ({"memory": NoMemory("no schema")}, {}, 503),
    ):
        with serve(**options) as server:
            response = server.call(method, path, body, **call)
            assert response.status_code == status and server.planned == []
            assert getattr(server.memory, "calls", []) == []
    assert response.json()["code"] == "memory_off"


@pytest.mark.parametrize("method, path, body", ROUTES)
def test_a_database_that_fails_is_a_503_and_nothing_of_the_job_is_logged(method, path, body, caplog):
    caplog.set_level(logging.DEBUG)
    failing = psycopg.OperationalError("Failing row contains (Sprout Social, Call offices.)")
    with serve(JobsMemory(JOB, fail=failing)) as server:
        response = server.call(method, path, body)
    assert response.status_code == 503 and response.json()["code"] == ("unavailable" if method == "GET" else "not_saved")
    assert "Sprout" not in caplog.text and "offices" not in caplog.text
    assert server.planned == []  # a plan takes seconds, so nothing waits on one that can't be saved


@pytest.mark.parametrize("call", ["practice", "load_job", "save_job", "delete_job"])
def test_with_memory_off_every_job_call_refuses(call):
    arguments = {"practice": (None,), "load_job": (None,), "save_job": (None, None), "delete_job": (None,)}[call]
    with pytest.raises(MemoryOff):
        asyncio.run(getattr(NoMemory("no schema"), call)(USER, *arguments))
