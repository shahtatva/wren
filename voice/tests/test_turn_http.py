import json
from uuid import UUID

import psycopg
from starlette.testclient import TestClient

from app.conversation import Background, Conversation
from app.main import app
from app.memory.live import NoMemory
from app.voice.protocol import USER_TEXT_MAX
from app.memory.types import SearchHit, Used
from app.mock import Mock, Target
from app.turn import CRISIS_LINE
from tests.voice_fakes import (
    ORIGIN, PLAN, SPROUT_JOB, USER, FakeAuth, FakeChat, FlakyMemory, RecallingMemory, RecordingMemory, SavingMemory, make_runtime,
)

SIGNED_IN = UUID("0b8d1f4e-9c2a-4f6e-8a1d-3e5f7a9b1c2d")


def lines(response):
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def test_post_turn_streams_ndjson_through_run_turn():
    memory = RecordingMemory()
    chat = FakeChat([["Hi there. ", "What's up?"]])
    app.state.runtime = make_runtime(chat, memory=memory)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            response = client.post("/turn", json={"text": "hello"}, headers={"origin": ORIGIN})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/x-ndjson")
        out = lines(response)
        assert out[0]["type"] == "session" and out[0]["session_id"]
        assert [m["text"] for m in out if m["type"] == "segment"] == ["Hi there.", "What's up?"]
        assert out[-1]["type"] == "end" and out[-1]["metrics"]["outcome"] == "complete"
        assert chat.calls[0][-1] == {"role": "user", "content": "hello"}
        assert [t["speaker"] for t in memory.appended] == ["user", "wren"]
    finally:
        app.state.runtime = None


def test_post_turn_continues_a_known_session():
    chat = FakeChat([["One."], ["Two."]])
    app.state.runtime = make_runtime(chat)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            first = lines(client.post("/turn", json={"text": "first"}, headers={"origin": ORIGIN}))
            session_id = first[0]["session_id"]
            second = lines(client.post("/turn", json={"text": "second", "session_id": session_id}, headers={"origin": ORIGIN}))
        assert second[0]["session_id"] == session_id
        assert [m["content"] for m in chat.calls[1][1:]] == ["first", "One.", "second"]
    finally:
        app.state.runtime = None


def test_post_turn_hands_off_and_keeps_the_mock_across_requests():
    memory = RecordingMemory()
    chat = FakeChat([["[mock: Sprout]"], ["Okay. ", "Why Sprout?"]])
    app.state.runtime = make_runtime(chat, memory=memory)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            first = lines(client.post("/turn", json={"text": "Can we practice for Sprout?"}, headers={"origin": ORIGIN}))
            session_id = first[0]["session_id"]
            client.post("/turn", json={"text": "I studied information management.", "session_id": session_id}, headers={"origin": ORIGIN})
        assert [m["on"] for m in first if m["type"] == "mock"] == [True]
        assert [m.get("role") for m in first if m["type"] == "segment"] == [None, "interviewer", "interviewer"]
        assert "running a mock interview" in chat.calls[1][0]["content"]
        assert [(r["speaker"], r.get("as")) for r in memory.appended] == [
            ("user", None), ("wren", None), ("wren", "interviewer"), ("user", None), ("wren", "interviewer")]
        assert memory.appended[3]["mock"] == 1
        assert [r.get("q") for r in memory.appended] == [None, None, 1, None, None]  # a follow-up isn't a planned question
    finally:
        app.state.runtime = None


def test_post_turn_opens_the_interview_for_the_job_the_page_names():
    memory, chat = RecordingMemory(Background(jobs=(SPROUT_JOB,))), FakeChat([])
    app.state.runtime = make_runtime(chat, memory=memory)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            body = {"text": "Okay, ready.", "job": SPROUT_JOB.id}
            out = lines(client.post("/turn", json=body, headers={"origin": ORIGIN}))
            assert client.post("/turn", json={**body, "job": "x" * 65}, headers={"origin": ORIGIN}).status_code == 422
        said = [m["text"] for m in out if m["type"] == "segment"]
        assert said[:2] == ["Hi, I'm Wren, an AI.", "I'll play the interviewer for Sprout Social."] and said[-1] == PLAN[0].text
        assert memory.modes == ["mock"] and chat.calls == []
    finally:
        app.state.runtime = None


def test_post_turn_answers_a_crisis_with_the_crisis_line():
    chat = FakeChat([["[mock: Sprout]"]])
    app.state.runtime = make_runtime(chat)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            alone = lines(client.post("/turn", json={"text": "I want to die."}, headers={"origin": ORIGIN}))
            assert chat.calls == []
            first = lines(client.post("/turn", json={"text": "Can we practice for Sprout?"}, headers={"origin": ORIGIN}))
            session_id = first[0]["session_id"]
            in_role = lines(client.post("/turn", json={"text": "I want to die.", "session_id": session_id}, headers={"origin": ORIGIN}))
        assert [m["text"] for m in alone if m["type"] == "segment"] == [CRISIS_LINE]
        assert alone[-1]["metrics"]["switch"] == "crisis"
        assert [m["text"] for m in in_role if m["type"] == "segment"] == ["Stepping out.", "It's me again.", CRISIS_LINE]
        assert [m["on"] for m in in_role if m["type"] == "mock"] == [False]
        assert in_role[-1]["metrics"]["switch"] == "step_out:crisis"
        assert len(chat.calls) == 1  # Wren's cue: the crisis turns had no model call
    finally:
        app.state.runtime = None


def test_post_turn_keeps_a_whole_reply_when_saving_it_fails():
    memory = FlakyMemory(failures=2)
    app.state.runtime = make_runtime(FakeChat([["Hi there. ", "What's up?"]]), memory=memory)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            out = lines(client.post("/turn", json={"text": "hello"}, headers={"origin": ORIGIN}))
        assert [m["type"] for m in out] == ["session", "segment", "segment", "end"]  # no "I lost my train of thought"
        assert out[-1]["metrics"]["outcome"] == "complete" and memory.tries == 2
    finally:
        app.state.runtime = None


def test_post_turn_tries_a_failed_save_once_more():
    memory = FlakyMemory(failures=1)
    app.state.runtime = make_runtime(FakeChat([["Hi there."]]), memory=memory)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            out = lines(client.post("/turn", json={"text": "hello"}, headers={"origin": ORIGIN}))
        session_id = out[0]["session_id"]
        assert memory.appended == [
            {"id": f"{session_id}:t01", "speaker": "user", "text": "hello"},
            {"id": f"{session_id}:t02", "speaker": "wren", "text": "Hi there."},
        ]
    finally:
        app.state.runtime = None


def test_post_turn_keeps_what_was_shown_of_a_step_out_whose_answer_fails():
    memory = RecordingMemory()
    chat = FakeChat([["[mock: Sprout]"], [], ["Sure."]], fail={1: ConnectionError("every chat model failed")})
    app.state.runtime = make_runtime(chat, memory=memory)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            started = lines(client.post("/turn", json={"text": "Can we practice for Sprout?"}, headers={"origin": ORIGIN}))
            body = {"text": "Wren, hold on.", "session_id": started[0]["session_id"]}
            failed = lines(client.post("/turn", json=body, headers={"origin": ORIGIN}))
            client.post("/turn", json={**body, "text": "Are you there?"}, headers={"origin": ORIGIN})
        assert [m["type"] for m in failed] == ["session", "mock", "segment", "segment", "error", "end"]
        assert [(r["speaker"], r["text"], r.get("mock"), r.get("as")) for r in memory.appended[3:5]] == [
            ("user", "Wren, hold on.", 1, None),
            ("wren", "Stepping out. It's me again.", None, None),
        ]
        # Wren goes on from what was shown, and the interviewer doesn't come back.
        assert any("Stepping out. It's me again." in m["content"] for m in chat.calls[2])
        assert "running a mock interview" not in chat.calls[2][0]["content"]
    finally:
        app.state.runtime = None


def resume_once_memory_is_back(memory):
    """A turn while the database is down, then one more in the same conversation once `memory` is up.
    Returns the session id and the second turn's lines."""
    runtime = make_runtime(FakeChat([["Noted."], ["Got it."]]), memory=NoMemory("database unreachable (OperationalError)"))
    app.state.runtime = runtime
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            first = lines(client.post("/turn", json={"text": "My Sprout screen is Thursday."}, headers={"origin": ORIGIN}))
            assert first[0]["memory"] == "off: database unreachable (OperationalError)"
            runtime.memory.memory = memory
            body = {"text": "And Corvid on Monday.", "session_id": first[0]["session_id"]}
            return first[0]["session_id"], lines(client.post("/turn", json=body, headers={"origin": ORIGIN}))
    finally:
        app.state.runtime = None


def test_post_turn_saves_a_conversation_that_began_with_memory_off_once_memory_is_back():
    memory = SavingMemory()
    session_id, second = resume_once_memory_is_back(memory)
    assert second[0] == {"type": "session", "session_id": session_id, "memory": "on"}
    assert memory.saved == [(session_id, [
        {"id": f"{session_id}:t01", "speaker": "user", "text": "My Sprout screen is Thursday."},
        {"id": f"{session_id}:t02", "speaker": "wren", "text": "Noted."},
    ])]
    assert [t["id"] for t in memory.appended] == [f"{session_id}:t03", f"{session_id}:t04"]


def test_post_turn_says_memory_is_off_when_a_memory_off_conversation_cant_be_saved():
    memory = SavingMemory(error=psycopg.OperationalError("down"))
    _, second = resume_once_memory_is_back(memory)
    assert second[0]["memory"] == "off: session save failed (OperationalError)"
    assert second[-1]["metrics"]["outcome"] == "complete" and memory.appended == []


def test_post_turn_without_identity_is_401():
    app.state.runtime = make_runtime(FakeChat([["x"]]))
    try:
        with TestClient(app, client=("192.168.1.20", 50000)) as client:
            assert client.post("/turn", json={"text": "hi"}, headers={"origin": ORIGIN}).status_code == 401
    finally:
        app.state.runtime = None


def test_post_turn_ignores_a_non_bearer_authorization_header():
    app.state.runtime = make_runtime(FakeChat([["Hi."]]))
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            response = client.post("/turn", json={"text": "hi"}, headers={"origin": ORIGIN, "authorization": "Basic abc"})
        assert response.status_code == 200
    finally:
        app.state.runtime = None


def post_signed_in(text="hello", token="good-token", **options):
    memory = RecordingMemory()
    app.state.runtime = make_runtime(
        FakeChat([["Hi there."]]), memory=memory, auth=FakeAuth({"good-token": SIGNED_IN}), dev_user=None, **options,
    )
    try:
        with TestClient(app, client=("203.0.113.9", 50000)) as client:
            headers = {"origin": ORIGIN, "authorization": f"Bearer {token}"}
            return client.post("/turn", json={"text": text}, headers=headers), memory
    finally:
        app.state.runtime = None


def test_post_turn_accepts_a_bearer_token():
    response, memory = post_signed_in()
    assert response.status_code == 200 and lines(response)[-1]["metrics"]["outcome"] == "complete"
    assert memory.opened == [SIGNED_IN]


def test_post_turn_with_an_unknown_token_is_401_with_a_message():
    response, _ = post_signed_in(token="junk")
    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized" and response.json()["message"]


def test_post_turn_without_age_confirmation_is_403():
    response, memory = post_signed_in(adult=False)
    assert response.status_code == 403
    assert response.json()["code"] == "age_unconfirmed" and response.json()["message"]
    assert memory.opened == []


def test_post_turn_when_the_age_check_cant_answer_is_503():
    response, _ = post_signed_in(adult=psycopg.OperationalError("down"))
    assert response.status_code == 503 and response.json()["code"] == "age_check_failed"


def test_post_turn_never_restarts_an_interview_the_voice_socket_hasnt_saved_yet():
    # The line dropped on question one, the server hasn't noticed, and they type with the page's job named again.
    runtime = make_runtime(FakeChat([]), memory=RecordingMemory(Background(jobs=(SPROUT_JOB,))))
    convo = Conversation("s1", USER, "checkin", "UTC", runtime.memory.memory.background)
    convo.take_job(SPROUT_JOB.id)
    convo.mock = mock = Mock(1, "Dana", "recruiter", Target("Sprout Social", questions=PLAN))
    runtime.registry.put(convo)
    app.state.runtime = runtime
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            body = {"text": "Okay, ready.", "job": SPROUT_JOB.id, "session_id": "s1"}
            out = lines(client.post("/turn", json=body, headers={"origin": ORIGIN}))
        assert [m["text"] for m in out if m["type"] == "segment"] == [mock.introduction(), PLAN[0].text] and convo.mock is mock
    finally:
        app.state.runtime = None


def test_post_turn_takes_a_pasted_job_description():
    # Live session aff96a67 (2026-12-10): a pasted job description was refused at the old 2,000-character cap.
    chat = FakeChat([["Got it."]])
    app.state.runtime = make_runtime(chat)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            fits = client.post("/turn", json={"text": "x" * USER_TEXT_MAX}, headers={"origin": ORIGIN})
            over = client.post("/turn", json={"text": "x" * (USER_TEXT_MAX + 1)}, headers={"origin": ORIGIN})
        assert fits.status_code == 200 and chat.calls[0][-1]["content"] == "x" * USER_TEXT_MAX
        # The page reads this shape to say the message is too long (web/lib/voice/client.ts).
        assert over.status_code == 422
        [problem] = over.json()["detail"]
        assert problem["type"] == "string_too_long" and problem["loc"] == ["body", "text"]
    finally:
        app.state.runtime = None


def test_a_saved_text_turn_carries_its_memory_ids():
    memory = RecallingMemory([SearchHit("m1", "story", "The consulting club story", ("s1:t04",), 0.04)])
    app.state.runtime = make_runtime(FakeChat([["Noted."]]), memory=memory)
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            client.post("/turn", json={"text": "Tell me my story"}, headers={"origin": ORIGIN})
        assert memory.used == [Used(("m1",), None)]
    finally:
        app.state.runtime = None
