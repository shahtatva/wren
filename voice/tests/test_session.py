import asyncio
import json
import logging
import math
import threading
import time
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime
from uuid import UUID

import psycopg
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.conversation import Background, HistoryTurn
from app.main import app
from app.memory.live import MemoryProvider, NoMemory
from app.memory.types import Profile, SearchHit, Used
from app.voice import clock
from app.voice.events import SpeechStarted, Transcript
from app.voice.protocol import USER_TEXT_MAX, Hello
from app.turn import CRISIS_LINE as WRENS_CRISIS_LINE  # this file's CRISIS_LINE is the user's words
from app.voice.session import MUTED_LINE, VoiceSession
from app.voice.tuning import Tuning
from tests.voice_fakes import (
    FAST,
    ORIGIN,
    PLAN,
    SPROUT_JOB,
    USER,
    FakeAuth,
    FakeChat,
    FakeStt,
    FakeTts,
    FlakyMemory,
    RecallingMemory,
    RecordingMemory,
    USER,
    SavingMemory,
    Wire,
    make_runtime,
    play,
    send_audio,
    send_silence,
    voice_session,
)

OPENING = ["Hi, I'm Wren, an AI. ", "How's the week going?"]  # a first session: it says Wren is an AI


def final(text, start, end, speech_final=True):
    return Transcript(text, True, speech_final, start, end)


def interim(text, start=0.0, end=0.5):
    return Transcript(text, False, False, start, end)


def finalized(text: str = "", start: float = 0.0, end: float = 0.0) -> Transcript:
    """Deepgram's answer to the session's Finalize: a final whose window runs past all the audio sent so far."""
    return Transcript(text, True, False, start, end, from_finalize=True, through=math.inf)


def test_bad_origin_is_refused_before_accept():
    app.state.runtime = make_runtime(FakeChat([OPENING]))
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            with pytest.raises(WebSocketDisconnect) as refused:
                with client.websocket_connect("/ws", headers={"origin": "https://elsewhere.example"}):
                    pass
            assert refused.value.code == 1008
    finally:
        app.state.runtime = None


def test_a_missing_hello_closes_the_socket():
    app.state.runtime = make_runtime(FakeChat([OPENING]))
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as ws:
                assert Wire(ws).next(timeout=3) == {"type": "_closed", "code": 4400}
    finally:
        app.state.runtime = None


def test_without_an_identity_the_hello_is_refused():
    app.state.runtime = make_runtime(FakeChat([OPENING]))
    try:
        with TestClient(app, client=("192.168.1.20", 50000)) as client:  # not loopback
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as ws:
                ws.send_json({"type": "hello"})
                wire = Wire(ws)
                assert wire.next()["code"] == "unauthorized"
                assert wire.next() == {"type": "_closed", "code": 4401}
    finally:
        app.state.runtime = None


SIGNED_IN = UUID("0b8d1f4e-9c2a-4f6e-8a1d-3e5f7a9b1c2d")
AWAY = "203.0.113.9"  # not loopback: only a token gets in


def signed_in_runtime(**options):
    return make_runtime(FakeChat([OPENING]), auth=FakeAuth({"good-token": SIGNED_IN}), dev_user=None, **options)


def refused_hello(runtime, client_host=AWAY, **hello):
    """Send a hello and return the error and the close that follow it."""
    app.state.runtime = runtime
    try:
        with TestClient(app, client=(client_host, 50000)) as client:
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as ws:
                ws.send_json({"type": "hello", **hello})
                wire = Wire(ws)
                return wire.next(), wire.next()
    finally:
        app.state.runtime = None


def test_hello_with_a_valid_token_starts_a_session():
    memory = RecordingMemory()
    with voice_session(signed_in_runtime(memory=memory), client_host=AWAY, token="good-token") as (_, _, ready):
        assert ready["type"] == "ready"
    assert memory.opened == [SIGNED_IN]


def test_an_unknown_token_is_refused_for_good():
    error, closed = refused_hello(signed_in_runtime(), token="junk")
    assert error["code"] == "unauthorized" and error["message"] and closed == {"type": "_closed", "code": 4401}


def test_hello_without_age_confirmation_is_refused():
    error, closed = refused_hello(signed_in_runtime(adult=False), token="good-token")
    assert error["code"] == "age_unconfirmed" and error["message"] and closed == {"type": "_closed", "code": 4401}


def test_an_unanswered_age_check_closes_with_the_retry_code():
    error, closed = refused_hello(signed_in_runtime(adult=psycopg.OperationalError("down")), token="good-token")
    assert error["code"] == "age_check_failed" and error["message"] and closed == {"type": "_closed", "code": 4503}


def test_too_many_token_lookups_close_with_the_retry_code():
    runtime = make_runtime(FakeChat([OPENING]), auth=FakeAuth({}, throttled=True), dev_user=None)
    error, closed = refused_hello(runtime, token="good-token")
    assert error["code"] == "unavailable" and error["message"] and closed == {"type": "_closed", "code": 4503}


class FlakyPostgres:
    """Up, until `error` is set: then every call raises it, like an unreachable database."""

    def __init__(self):
        self.error = None

    def unavailable_reason(self, user_id):
        if self.error:
            raise self.error
        return None

    async def age_confirmed(self, user_id):
        if self.error:
            raise self.error
        return True


def test_a_remembered_adult_starts_while_the_database_is_down():
    postgres = FlakyPostgres()
    runtime = signed_in_runtime()
    runtime.memory = MemoryProvider(postgres=postgres)
    assert asyncio.run(runtime.memory.age_confirmed(SIGNED_IN))  # an earlier session's check
    postgres.error = psycopg.OperationalError("down")
    with voice_session(runtime, client_host=AWAY, token="good-token") as (_, _, ready):
        assert ready["memory"].startswith("off: database unreachable")


def test_the_dev_identity_skips_the_age_check():
    with voice_session(make_runtime(FakeChat([OPENING]), adult=False)) as (_, _, ready):
        assert ready["type"] == "ready"


def test_a_refused_hello_never_logs_its_token(caplog):
    caplog.set_level(logging.DEBUG)
    refused_hello(signed_in_runtime(), token="secret-token-value")
    refused_hello(signed_in_runtime(adult=False), token="good-token")
    refused_hello(signed_in_runtime(adult=psycopg.OperationalError("down")), token="good-token")
    assert caplog.records
    assert "secret-token-value" not in caplog.text and "good-token" not in caplog.text


def test_opening_then_voice_turn_streams_segments_audio_and_metrics():
    stt, tts = FakeStt(), FakeTts()
    chat = FakeChat([OPENING, ["Friday works. ", "Want to prep tonight?"]])
    with voice_session(make_runtime(chat, stt=stt, tts=tts)) as (ws, wire, ready):
        assert ready["voice"] is True and ready["memory"] == "off: test" and ready["resumed"] is False
        opening = play(ws, wire, turn=1)
        assert [m["text"] for m in opening] == ["Hi, I'm Wren, an AI.", "How's the week going?"]
        assert {(t, s) for t, s, _ in wire.audio} == {(1, 0), (1, 1)}

        send_silence(ws, stt, 1.0)
        stt.emit(final("Sprout moved to Friday.", 0.2, 0.8))
        user, _ = wire.until("user_turn")
        assert user == {"type": "user_turn", "turn": 2, "text": "Sprout moved to Friday."}
        reply = play(ws, wire, turn=2)
        assert [m["text"] for m in reply] == ["Friday works.", "Want to prep tonight?"]
        said = ["Hi, I'm Wren, an AI.", "How's the week going?", "Friday works.", "Want to prep tonight?"]
        assert tts.spoken == [(text, False) for text in said]  # no mock: every line is in Wren's own voice
        assert chat.calls[1][-1] == {"role": "user", "content": "Sprout moved to Friday."}


def test_metrics_carry_speech_end_first_token_first_audio():
    stt = FakeStt()
    with voice_session(make_runtime(FakeChat([OPENING, ["Got it."]]), stt=stt)) as (ws, wire, _):
        play(ws, wire, turn=1)
        send_silence(ws, stt, 1.0)
        stt.emit(final("Sprout moved.", 0.2, 0.8))
        metrics, _ = wire.until("metrics", turn=2)
        stamps = [datetime.fromisoformat(metrics[k].replace("Z", "+00:00")) for k in ("speech_end_at", "first_token_at", "first_audio_at")]
        assert stamps == sorted(stamps)
        assert metrics["ttfa_ms"] >= 0 and metrics["input"] == "voice" and metrics["model"] == "fake-chat"


def test_silence_after_speech_asks_deepgram_to_finalize():
    stt = FakeStt()
    with voice_session(make_runtime(FakeChat([OPENING]), stt=stt)) as (ws, wire, _):
        loud = (b"\x00\x30" * 320)  # 20 ms at RMS ~12k
        for _ in range(10):
            ws.send_bytes(loud)
        send_silence(ws, stt, 0.5)
        deadline = time.monotonic() + 3
        while stt.finalized == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert stt.finalized == 1


def speaking_session(chat, **runtime):
    """A session whose opening has played, so the next reply is the one under test."""
    stt = FakeStt()
    rt = make_runtime(chat, stt=stt, **runtime)
    session = voice_session(rt)
    ws, wire, ready = session.__enter__()
    play(ws, wire, turn=1)
    return session, ws, wire, ready, stt, rt


def test_barge_in_confirmed_cancels_and_trims_history():
    chat = FakeChat([OPENING, ["First sentence here is long enough to cut. ", "Second one. "]], hang_after={1: 2})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Give me feedback"})
        wire.until("segment_end", turn=2, seg=1)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 100, "onset_ms": 120})
        wire.quiet(0.1)
        stt.emit(interim("wait I meant Monday"))
        wire.until("interrupt", turn=2)
        metrics, _ = wire.until("metrics", turn=2, outcome="interrupted")
        assert metrics["barge_in_ms"] == 120
        convo = rt.registry.get(ready["session_id"])
        wren = convo.turns[-1]
        assert (wren.speaker, wren.text, wren.interrupted) == ("wren", "First sentence here is", True)
        assert 1 in chat.cancelled
    finally:
        session.__exit__(None, None, None)


def test_backchannel_during_pause_resumes():
    chat = FakeChat([OPENING, ["Lead with the number. ", "Then the result. "]], hang_after={1: 2})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Feedback please"})
        wire.until("segment_end", turn=2, seg=1)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        wire.quiet(0.1)
        stt.emit(interim("mm-hmm"))
        resumed, seen = wire.until("resume", turn=2, timeout=2)
        assert not [m for m in seen if m["type"] == "interrupt"]
        assert chat.cancelled == []
    finally:
        session.__exit__(None, None, None)


def test_a_pause_holds_while_the_user_is_still_talking():
    chat = FakeChat([OPENING, ["Lead with the number. ", "Then the result. "]], hang_after={1: 2})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Feedback please"})
        wire.until("segment_end", turn=2, seg=1)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        for _ in range(30):  # 600 ms of talking, twice the confirm window, before any words arrive
            ws.send_bytes(b"\x00\x30" * 320)
            time.sleep(0.02)
        assert not [m for m in wire.quiet(0.05) if m["type"] == "resume"]
        send_silence(ws, stt, 0.4)
        stt.emit(finalized())  # Deepgram's answer to the Finalize that silence sends: no words in the murmur
        wire.until("resume", turn=2, timeout=2)
    finally:
        session.__exit__(None, None, None)


def test_echo_during_playback_is_never_committed():
    chat = FakeChat([OPENING, ["You lost me around the second project. ", "Lead with the result."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "How was that?"})
        wire.until("reply_end", turn=2)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        send_silence(ws, stt, 1.0)
        stt.emit(final("lost me around the second project", 0.1, 0.9))
        assert not [m for m in wire.quiet(0.4) if m["type"] in ("user_turn", "interrupt")]
        for seg in (0, 1):
            ws.send_json({"type": "playback", "turn": 2, "seg": seg, "event": "end"})
        wire.until("metrics", turn=2, outcome="complete")
        send_silence(ws, stt, 0.5)
        stt.emit(final("Monday works.", 1.1, 1.4))
        user, _ = wire.until("user_turn")
        assert user["text"] == "Monday works."
    finally:
        session.__exit__(None, None, None)


def test_speech_while_thinking_merges_into_one_user_turn():
    chat = FakeChat([OPENING, ["never said"], ["Monday it is."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_silence(ws, stt, 1.5)
        stt.emit(final("Sprout moved my screen", 0.1, 0.9))
        wire.until("user_turn", turn=2, text="Sprout moved my screen")
        send_audio(ws, stt, LOUD, 0.3)  # they're still talking, at the phone
        stt.emit(SpeechStarted(1.0))
        stt.emit(interim("to Monday", 1.0, 1.2))
        end, _ = wire.until("reply_end", turn=2)
        assert end["outcome"] == "continued"
        stt.emit(final("to Monday.", 1.0, 1.4))
        merged, _ = wire.until("user_turn", turn=3)
        assert merged["text"] == "Sprout moved my screen to Monday."
        wire.until("reply_end", turn=3)
        assert chat.calls[2][-1]["content"] == "Sprout moved my screen to Monday."
        assert 1 in chat.cancelled
    finally:
        session.__exit__(None, None, None)


LOUD = b"\x00\x30" * 320  # 20 ms of voice-level audio


def test_resumed_speech_while_thinking_merges_before_any_words_arrive():
    chat = FakeChat([OPENING, ["never said"], ["Monday it is."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("Can you help me tighten my", 0.1, 0.9))
        wire.until("user_turn", turn=2)
        for _ in range(15):  # they keep talking; Deepgram's words for it are still a second away
            ws.send_bytes(LOUD)
        end, _ = wire.until("reply_end", turn=2)
        assert end["outcome"] == "continued"
        stt.emit(final("tell me about yourself?", 1.0, 1.6))
        merged, _ = wire.until("user_turn", turn=3)
        assert merged["text"] == "Can you help me tighten my tell me about yourself?"
    finally:
        session.__exit__(None, None, None)


def test_a_final_that_arrives_after_speech_resumed_does_not_split_the_turn():
    chat = FakeChat([OPENING, ["Thursday it is."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_silence(ws, stt, 1.0)
        send_audio(ws, stt, LOUD, 0.1)  # the silence detector hears them talking again
        stt.emit(final("I have a screening scheduled for", 0.1, 0.9))  # a final for the pause before it
        assert not [m for m in wire.quiet(0.3) if m["type"] == "user_turn"]
        send_silence(ws, stt, 0.4)
        stt.emit(final("Thursday.", 1.0, 1.4))
        user, seen = wire.until("user_turn")
        assert user == {"type": "user_turn", "turn": 2, "text": "I have a screening scheduled for Thursday."}
        assert not [m for m in wire.quiet(0.3) if m["type"] == "user_turn"]
    finally:
        session.__exit__(None, None, None)


def test_a_crisis_line_gets_no_think_hold():
    holds = {"think_checkin_s": 5.0, "think_checkin_unfinished_s": 5.0, "think_mock_s": 5.0, "think_mock_unfinished_s": 5.0}
    chat = FakeChat([OPENING, ["I'm here with you."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, **holds))
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(Transcript("I want to die and", True, False, 0.1, 0.9, from_finalize=True))  # sounds unfinished
        wire.until("user_turn", turn=2, timeout=0.5)
    finally:
        session.__exit__(None, None, None)


GATED = replace(FAST, speak_checkin_s=0.8, speak_checkin_unfinished_s=2.0)


def test_a_ready_reply_waits_for_the_gate():
    chat = FakeChat([OPENING, ["Thursday works."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=GATED)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("I have a screen on Thursday.", 0.1, 0.9))
        early = wire.quiet(0.5)  # the reply is ready by now, and waits
        assert not [m for m in early if m["type"] in ("user_turn", "segment")] and not wire.audio[-1][0] == 2
        user, _ = wire.until("user_turn", turn=2, timeout=2)
        assert user["text"] == "I have a screen on Thursday."
        wire.until("segment", turn=2)
        metrics, _ = wire.until("metrics", turn=2)
        assert metrics["speak_after_ms"] == 800 and metrics["unfinished"] is False and metrics["gate_wait_ms"] > 0
        assert metrics["ttfa_ms"] >= 750
        assert any(turn == 2 for turn, _, _ in wire.audio)
    finally:
        session.__exit__(None, None, None)


def test_owner_voice_during_the_gate_merges_without_the_page_seeing_it():
    chat = FakeChat([OPENING, ["never heard"], ["Acme, got it."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=GATED)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("I have a screen with", 0.1, 0.9))  # sounds unfinished: the gate is 2 s
        seen = wire.quiet(0.5)
        for _ in range(15):  # they go on after a thinking pause
            ws.send_bytes(LOUD)
        send_silence(ws, stt, 0.4)
        stt.emit(final("Acme on Thursday.", 1.0, 1.3))
        user, more = wire.until("user_turn", turn=3, timeout=4)
        seen += more
        assert user["text"] == "I have a screen with Acme on Thursday."
        assert not [m for m in seen if m.get("turn") == 2 and m["type"] in ("user_turn", "segment", "reply_end", "interrupt")]
        assert [m["outcome"] for m in seen if m["type"] == "metrics" and m["turn"] == 2] == ["continued"]  # the debug panel's
        assert not [a for a in wire.audio if a[0] == 2]
    finally:
        session.__exit__(None, None, None)


def test_a_one_second_pause_after_a_finished_sounding_sentence_keeps_the_floor():
    # The browser sample: about a second's pause after "with Dolan.", which Nova-3 closes with a period, so the words
    # sound finished. The owner's real mid-turn pauses ran a median 1.33 s (14 of them, 2026-12-11 to 12-19).
    chat = FakeChat([OPENING, ["Never heard."], ["Thursday with Dolan, got it."]])
    tuning = replace(FAST, speak_checkin_s=Tuning().speak_checkin_s)  # the real check-in gate
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=tuning)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("I have a recruiter screening with Dolan.", 0.1, 0.9))
        seen = wire.quiet(1.0)  # a thinking pause: the reply is ready by now, and waits
        assert not [m for m in seen if m.get("turn") == 2 and m["type"] in ("user_turn", "segment")]
        for _ in range(15):  # they go on
            ws.send_bytes(LOUD)
        send_silence(ws, stt, 0.4)
        stt.emit(final("Scheduled for Thursday.", 1.0, 1.6))
        user, _ = wire.until("user_turn", turn=3, timeout=4)
        assert user["text"] == "I have a recruiter screening with Dolan. Scheduled for Thursday."
    finally:
        session.__exit__(None, None, None)


def test_a_slow_reply_goes_out_as_soon_as_it_is_ready():
    chat = FakeChat([OPENING, ["Thursday works."]], delay_before={1: 1.5})
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=GATED)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("I have a screen on Thursday.", 0.1, 0.9))
        t0 = time.monotonic()
        wire.until("user_turn", turn=2, timeout=2)  # the gate opened, and the page shows the turn
        assert 0.6 <= time.monotonic() - t0 <= 1.3
        metrics, _ = wire.until("metrics", turn=2, timeout=3)  # sent with the first audio
        assert time.monotonic() - t0 <= 1.5 + 0.3  # no wait added once it's ready
        assert metrics["gate_wait_ms"] == 0
    finally:
        session.__exit__(None, None, None)


SLOW_GATES = {f"speak_{mode}{kind}_s": 3.0 for mode in ("checkin", "mock") for kind in ("", "_unfinished")}


def test_typed_turns_and_the_opening_skip_the_gate():
    stt = FakeStt()
    chat = FakeChat([OPENING, ["Sure."]])
    with voice_session(make_runtime(chat, stt=stt, tuning=replace(FAST, **SLOW_GATES))) as (ws, wire, _):
        t0 = time.monotonic()
        play(ws, wire, turn=1)
        assert time.monotonic() - t0 < 1.0 and any(turn == 1 for turn, _, _ in wire.audio)
        ws.send_json({"type": "user_text", "text": "Can we practice?"})
        t0 = time.monotonic()
        wire.until("user_turn", turn=2, timeout=0.2)
        metrics, _ = wire.until("metrics", turn=2)
        assert time.monotonic() - t0 < 1.0 and metrics["speak_after_ms"] is None and metrics["gate_wait_ms"] is None


def test_a_crisis_line_skips_the_gate():
    gates = {**SLOW_GATES, "speak_checkin_s": 5.0, "speak_checkin_unfinished_s": 5.0}
    chat = FakeChat([OPENING, ["I'm here with you."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, **gates))
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("I want to die", 0.1, 0.9))
        wire.until("user_turn", turn=2, timeout=0.3)
        wire.until("segment", turn=2, timeout=1)
    finally:
        session.__exit__(None, None, None)


def test_room_talk_during_the_gate_cancels_nothing():
    chat = FakeChat([OPENING, ["Sure, Thursday."]], delay_before={0: 1.0})
    session, ws, wire, stt = room_session(chat, speak_checkin_s=0.8, speak_checkin_unfinished_s=2.0)
    try:
        send_silence(ws, stt, 0.4)
        stt.emit(final("Sprout moved my screen to Thursday.", 0.1, 0.3))
        send_audio(ws, stt, ROOM, 0.6, pace=True)  # people nearby talk while the reply waits at the gate
        end, seen = wire.until("reply_end", turn=2, timeout=4)
        assert end["outcome"] == "complete"
        assert not [m for m in seen if m.get("outcome") == "continued"]
    finally:
        session.__exit__(None, None, None)


def test_closing_during_the_gate_saves_only_the_owners_words():
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["Thursday works."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, memory=memory, tuning=replace(FAST, **SLOW_GATES))
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("I have a screen on Thursday.", 0.1, 0.9))
        wire.quiet(0.3)  # the reply is ready and waiting
        ws.close()
        _wait_for(lambda: memory.closed and len(memory.appended) > 1, seconds=3)  # the save can land after the close
        time.sleep(0.2)  # and nothing more comes
        assert memory.closed == [ready["session_id"]]
        after_opening = [(t["speaker"], t["text"]) for t in memory.appended[1:]]
        assert after_opening == [("user", "I have a screen on Thursday.")]
    finally:
        try:
            session.__exit__(None, None, None)
        except Exception:
            pass


class SlowPage:
    """A page on a slow link: the user's turn takes a while to leave, as when the socket's buffer is full."""

    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        message = json.loads(text)
        if message["type"] == "user_turn":
            await asyncio.sleep(0.3)
        self.sent.append(message)

    async def send_bytes(self, data):
        self.sent.append({"type": "_audio"})

    async def close(self, code=None):
        pass


def test_a_reply_that_ends_while_the_gate_is_opening_still_reaches_the_page():
    # Checkpoint review 1, finding 1: the ticker opened the gate on a slow link, the reply (with no audio, as
    # when text-to-speech is down) finished meanwhile, and everything after the user's turn was lost.
    async def scenario():
        chat = FakeChat([OPENING, ["Thursday works."]], delay_before={1: 0.35})
        rt = make_runtime(chat, tts=FakeTts(error=RuntimeError("aura down")), tuning=replace(FAST, speak_checkin_s=0.3))
        page = SlowPage()
        session = VoiceSession(page, rt, USER, Hello(type="hello"))
        await session._start()
        for _ in range(100):  # the opening has no audio, so it finishes on its own
            if session.reply is None:
                break
            await asyncio.sleep(0.01)
        ticker = asyncio.create_task(session._ticker())
        await session._start_reply("I have a screen on Thursday.", "voice", speech_end=clock.now())
        await asyncio.sleep(1.5)
        ticker.cancel()
        return [m["type"] for m in page.sent if m.get("turn") == session._turn]

    seen = asyncio.run(scenario())
    assert seen[:2] == ["user_turn", "segment"] and "reply_end" in seen, seen


def test_people_talking_nearby_dont_hold_a_finished_turn():
    # Checkpoint review 1, finding 2: the silence detector hears the room's talkers too, and only the owner's
    # own voice going on should hold a commit.
    chat = FakeChat([OPENING, ["Thursday works."]], delay_before={0: 1.0})
    session, ws, wire, stt = room_session(chat)
    stop = threading.Event()

    def room():
        while not stop.is_set():
            ws.send_bytes(ROOM)
            time.sleep(0.02)

    talker = threading.Thread(target=room, daemon=True)
    try:
        talker.start()
        time.sleep(0.3)  # the silence detector hears the room now
        t0 = time.monotonic()
        stt.emit(final("I have a screen on Thursday.", 0.1, 0.9))  # Deepgram's speech_final
        wire.until("user_turn", turn=2, timeout=3)
        assert time.monotonic() - t0 < 0.3
    finally:
        stop.set()
        talker.join()
        session.__exit__(None, None, None)


def test_a_typed_message_while_thinking_records_no_pause():
    chat = FakeChat([OPENING, ["never said"], ["Got it."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("Sprout moved my screen", 0.1, 0.9))
        wire.until("user_turn", turn=2)
        ws.send_json({"type": "user_text", "text": "to Monday."})
        metrics, _ = wire.until("metrics", turn=3)
        assert metrics["pauses_ms"] == []  # typing isn't a thinking pause
    finally:
        session.__exit__(None, None, None)


def test_a_room_backchannel_while_thinking_does_not_cancel_the_reply():
    # D05 (code review 2026-12-09): a "Yeah." from the room while Wren prepares a reply was a new turn.
    chat = FakeChat([OPENING, ["Thursday works."], ["never asked"]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=GATED)
    try:
        send_silence(ws, stt, 1.0)  # no voice of the owner's in the last heard_you_s
        stt.emit(final("I have a screen on Thursday.", 0.1, 0.9))
        stt.emit(final("Yeah.", 1.0, 1.2))
        end, seen = wire.until("reply_end", turn=2, timeout=3)
        assert end["outcome"] == "complete"
        assert [m["text"] for m in seen if m["type"] == "user_turn"] == ["I have a screen on Thursday."]
        assert not [m for m in wire.quiet(0.3) if m["type"] == "user_turn"] and len(chat.calls) == 2
    finally:
        session.__exit__(None, None, None)


def test_a_commit_while_thinking_merges_instead_of_interrupting():
    chat = FakeChat([OPENING, ["never said"], ["Got it."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_audio(ws, stt, LOUD, 0.3)  # the owner, at the phone
        send_silence(ws, stt, 0.4)
        stt.emit(final("Sprout moved my screen", 0.1, 0.7))
        wire.until("user_turn", turn=2)
        stt.emit(final("Okay.", 0.8, 1.0))  # no real words, but their voice was just heard: it's theirs
        merged, seen = wire.until("user_turn", turn=3)
        assert merged["text"] == "Sprout moved my screen Okay."
        assert not [m for m in seen if m["type"] == "interrupt"]
        assert [m["outcome"] for m in seen if m["type"] == "reply_end" and m["turn"] == 2] == ["continued"]
    finally:
        session.__exit__(None, None, None)


def cough_after_a_commit(ws, wire, stt):
    """A turn commits, then a short sound counts as the owner going on, and Nova-3 sends an interim for it and
    an empty final (D09, code review 2026-12-09)."""
    send_silence(ws, stt, 1.0)
    stt.emit(final("Sprout moved my screen", 0.1, 0.9))
    wire.until("user_turn", turn=2)
    for _ in range(15):
        ws.send_bytes(LOUD)
    wire.until("reply_end", turn=2, outcome="continued")
    stt.emit(interim("hmm", 1.0, 1.2))
    stt.emit(final("", 1.0, 1.3))
    wire.quiet(0.1)


def test_a_cough_after_a_commit_still_gets_an_answer():
    chat = FakeChat([OPENING, ["never said"], ["Got it."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        cough_after_a_commit(ws, wire, stt)
        send_silence(ws, stt, 2.0)
        again, _ = wire.until("user_turn", turn=3, timeout=3)
        assert again["text"] == "Sprout moved my screen"
    finally:
        session.__exit__(None, None, None)


def test_closing_with_a_pending_prefix_saves_it():
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["never said"], ["Got it."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat, memory=memory)
    try:
        cough_after_a_commit(ws, wire, stt)
        ws.close()  # before the turn is answered on its own
        _wait_for(lambda: memory.closed and len(memory.appended) > 1, seconds=3)
        assert ("user", "Sprout moved my screen") in [(t["speaker"], t["text"]) for t in memory.appended]
    finally:
        try:
            session.__exit__(None, None, None)
        except Exception:
            pass


def test_stop_listening_gets_no_think_hold_and_no_gate():
    waits = {f"{clock_}_{mode}{kind}_s": 5.0 for clock_ in ("think", "speak") for mode in ("checkin", "mock")
             for kind in ("", "_unfinished")}
    chat = FakeChat([OPENING, ["Okay."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, **waits))
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(Transcript("Stop listening.", True, False, 0.1, 0.9, from_finalize=True))
        wire.until("user_turn", turn=2, timeout=0.5)
    finally:
        session.__exit__(None, None, None)


def reconnecting_session(chat, **runtime):
    """A speaking_session whose speech-to-text can connect again, as after a mute: `connections` holds each one."""
    connections: list[FakeStt] = []

    async def connect():
        connections.append(FakeStt())
        return connections[-1]

    rt = make_runtime(chat, stt_factory=connect, **runtime)
    session = voice_session(rt)
    ws, wire, ready = session.__enter__()
    play(ws, wire, turn=1)
    return session, ws, wire, ready, connections, rt


def say(ws, stt, text):
    send_silence(ws, stt, 1.0)
    stt.emit(final(text, 0.1, 0.9))


def test_spoken_stop_listening_mutes():
    chat = FakeChat([OPENING, ["never asked"]])
    session, ws, wire, ready, connections, rt = reconnecting_session(chat)
    try:
        say(ws, connections[0], "Stop listening.")
        mic, before = wire.until("mic")
        assert mic == {"type": "mic", "on": False, "reason": "asked"}
        assert not [m for m in before if m["type"] == "user_turn"]
        user, _ = wire.until("user_turn", turn=2)
        assert user["text"] == "Stop listening."
        segment, _ = wire.until("segment", turn=2)
        assert segment["text"] == MUTED_LINE and "role" not in segment
        assert len(chat.calls) == 1  # the opening's: no model call for the mute
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "end"})
        metrics, _ = wire.until("metrics", turn=2, outcome="complete")
        assert metrics["switch"] == "mute"
        off, _ = wire.until("voice", timeout=2)
        assert off == {"type": "voice", "available": False, "reason": "muted"}
        for _ in range(15):  # they talk, muted
            ws.send_bytes(LOUD)
        connections[0].emit(final("hello there", 1.0, 1.4))  # late words from before the mute: dropped
        assert not [m for m in wire.quiet(0.5) if m["type"] == "user_turn"]
        convo = rt.registry.get(ready["session_id"])
        assert [(t.speaker, t.text) for t in convo.turns[-2:]] == [("user", "Stop listening."), ("wren", MUTED_LINE)]
    finally:
        session.__exit__(None, None, None)


def test_the_conversation_knows_whether_the_mic_is_on():
    # The owner's phone check (de0a6951): after a mute and a tap on Unmute, Wren still thought it couldn't hear.
    chat = FakeChat([OPENING, ["never asked"]])
    session, ws, wire, ready, connections, rt = reconnecting_session(chat)
    convo = rt.registry.get(ready["session_id"])
    try:
        assert convo.mic_on is True
        say(ws, connections[0], "Stop listening.")
        wire.until("mic")
        assert convo.mic_on is False
        ws.send_json({"type": "mic", "on": True})  # a tap on Unmute
        wire.quiet(0.3)
        assert convo.mic_on is True
        ws.send_json({"type": "mic", "on": False})  # a tap on Mute
        wire.quiet(0.3)
        assert convo.mic_on is False
    finally:
        session.__exit__(None, None, None)
    assert convo.mic_on is None  # no socket: nobody can be heard, and nobody muted anything


def test_typed_stop_listening_mid_reply_mutes():
    chat = FakeChat([OPENING, ["Okay so here is the thing. ", "And more."]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Tell me"})
        wire.until("segment_end", turn=2, seg=0)
        ws.send_json({"type": "user_text", "text": "stop listening"})
        _, seen = wire.until("segment", turn=3)
        kinds = [(m["type"], m.get("turn")) for m in seen if m["type"] in ("interrupt", "mic", "segment")]
        assert kinds == [("interrupt", 2), ("mic", None), ("segment", 3)]
        assert seen[-1]["text"] == MUTED_LINE
    finally:
        session.__exit__(None, None, None)


def test_stop_listening_in_a_mock_keeps_the_mock():
    chat = FakeChat([OPENING, ["[mock: Sprout]"], ["Okay. ", "Why Sprout?"]])
    session, ws, wire, ready, connections, rt = reconnecting_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
        play(ws, wire, turn=2)
        say(ws, connections[0], "Stop listening.")
        segments = play(ws, wire, turn=3)
        assert [(s["text"], s.get("role")) for s in segments] == [(MUTED_LINE, None)]  # Wren's line, not the interviewer's
        convo = rt.registry.get(ready["session_id"])
        assert convo.mock.on is True
        assert convo.turns[-2].mock is None  # a control, not an answer: the interviewer never sees it
        ws.send_json({"type": "mic", "on": True})
        ws.send_json({"type": "user_text", "text": "I studied information management."})
        segments = play(ws, wire, turn=4)
        assert [s.get("role") for s in segments] == ["interviewer", "interviewer"]
        assert "Stop listening." not in [m["content"] for m in chat.calls[2]]
    finally:
        session.__exit__(None, None, None)


def test_a_question_about_muting_goes_to_the_model():
    chat = FakeChat([OPENING, ["You can tap Mute, or say stop listening."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        say(ws, stt, "Why can't I mute you?")
        _, seen = wire.until("reply_end", turn=2)
        assert len(chat.calls) == 2 and not [m for m in seen if m["type"] == "mic"]
    finally:
        session.__exit__(None, None, None)


def test_unmute_by_tap_reconnects_hearing():
    chat = FakeChat([OPENING, ["Got it."]])
    session, ws, wire, ready, connections, rt = reconnecting_session(chat)
    try:
        say(ws, connections[0], "Stop listening.")
        play(ws, wire, turn=2)
        wire.until("voice", available=False, reason="muted", timeout=2)
        ws.send_json({"type": "mic", "on": True})
        wire.until("voice", available=True, timeout=2)
        say(ws, connections[-1], "My screen moved to Monday.")
        user, _ = wire.until("user_turn", turn=3)
        assert user["text"] == "My screen moved to Monday." and len(connections) == 2
    finally:
        session.__exit__(None, None, None)


def test_a_crisis_said_just_before_a_tap_mute_still_reaches_wren():
    # Checkpoint review 2, finding 1: Nova-3's final lands about a second after the words, so after the tap.
    chat = FakeChat([OPENING, ["Okay so here is the thing. ", "And more."], ["I'm really glad you told me."]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Tell me"})
        wire.until("segment_end", turn=2, seg=0)  # Wren is speaking
        ws.send_json({"type": "mic", "on": False})  # the owner taps Mute right after saying it
        time.sleep(0.1)
        stt.emit(final("I want to kill myself.", 0.1, 0.9))
        user, _ = wire.until("user_turn", turn=3, timeout=2)
        assert user["text"] == "I want to kill myself."
        assert not [m for m in wire.quiet(0.3) if m["type"] == "mic"]  # and the mic stays off: no silent unmute
    finally:
        session.__exit__(None, None, None)


def test_stop_listening_said_over_wren_mutes_without_a_page_pause():
    # Checkpoint review 2, finding 2: Chrome turns speech over Wren down, so the page often never pauses.
    chat = FakeChat([OPENING, ["Okay so here is the thing. ", "And more."]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Tell me"})
        wire.until("segment_end", turn=2, seg=0)
        stt.emit(final("Stop listening.", 0.1, 0.9))
        wire.until("mic", timeout=2)
    finally:
        session.__exit__(None, None, None)


def test_mute_said_over_wren_with_a_page_pause_mutes():
    chat = FakeChat([OPENING, ["Okay so here is the thing. ", "And more."]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Tell me"})
        wire.until("segment_end", turn=2, seg=0)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        time.sleep(0.05)
        stt.emit(final("Mute.", 0.1, 0.9))  # one word, and not a stop word: still a request
        wire.until("mic", timeout=2)
    finally:
        session.__exit__(None, None, None)


def test_wrens_own_words_about_muting_never_mute():
    chat = FakeChat([OPENING, ["You can tap Mute, or say stop listening. ", "Either works."]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "How do I mute you?"})
        wire.until("segment_end", turn=2, seg=0)
        stt.emit(final("stop listening", 0.1, 0.9))  # the speakers' echo of Wren's own line
        assert not [m for m in wire.quiet(0.5) if m["type"] in ("mic", "interrupt")]
    finally:
        session.__exit__(None, None, None)


def test_an_answer_split_by_a_pause_before_stop_listening_does_not_mute():
    # Checkpoint review 2, finding 3: "not in an answer", and the owner pauses mid-sentence.
    chat = FakeChat([OPENING, ["never said"], ["That's a good habit."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_audio(ws, stt, LOUD, 0.3)
        send_silence(ws, stt, 0.4)
        stt.emit(final("When the office gets loud, I just learned to", 0.1, 0.7))
        wire.until("user_turn", turn=2)
        for _ in range(15):  # they go on after a thinking pause
            ws.send_bytes(LOUD)
        wire.until("reply_end", turn=2, outcome="continued")
        stt.emit(final("stop listening.", 1.0, 1.4))
        user, seen = wire.until("user_turn", turn=3)
        assert not [m for m in seen if m["type"] == "mic"], "a false mute"
        assert user["text"] == "When the office gets loud, I just learned to stop listening."
    finally:
        session.__exit__(None, None, None)


def test_stop_listening_after_a_finished_sentence_still_mutes():
    chat = FakeChat([OPENING, ["never said"]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_audio(ws, stt, LOUD, 0.3)
        send_silence(ws, stt, 0.4)
        stt.emit(final("I have a screen on Thursday.", 0.1, 0.7))
        wire.until("user_turn", turn=2)
        for _ in range(15):
            ws.send_bytes(LOUD)
        wire.until("reply_end", turn=2, outcome="continued")
        stt.emit(final("Stop listening.", 1.0, 1.4))
        wire.until("mic", timeout=2)
    finally:
        session.__exit__(None, None, None)


def test_a_merge_on_a_commit_records_no_pause_it_cant_time():
    # Checkpoint review 2, finding 4: from a commit, the time since their last word includes the new words.
    chat = FakeChat([OPENING, ["never said"], ["Got it."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_audio(ws, stt, LOUD, 0.3)
        send_silence(ws, stt, 0.4)
        stt.emit(final("Sprout moved my screen", 0.1, 0.7))
        wire.until("user_turn", turn=2)
        stt.emit(final("Okay.", 0.8, 1.0))
        metrics, _ = wire.until("metrics", turn=3)
        assert metrics["pauses_ms"] == []
    finally:
        session.__exit__(None, None, None)


def test_words_held_before_a_tap_mute_dont_join_the_next_turn():
    # Checkpoint review 2, finding 6.
    chat = FakeChat([OPENING, ["Got it."]])
    session, ws, wire, ready, connections, rt = reconnecting_session(chat)
    try:
        send_silence(ws, connections[0], 1.0)
        connections[0].emit(final("I was going to", 0.1, 0.9, speech_final=False))  # held for the rest
        wire.quiet(0.1)
        ws.send_json({"type": "mic", "on": False})
        wire.until("voice", available=False, reason="muted", timeout=2)
        ws.send_json({"type": "mic", "on": True})
        wire.until("voice", available=True, timeout=2)
        say(ws, connections[-1], "My screen moved to Monday.")
        user, _ = wire.until("user_turn", turn=2)
        assert user["text"] == "My screen moved to Monday."
    finally:
        session.__exit__(None, None, None)


def test_words_held_when_hearing_drops_dont_join_the_next_turn():
    chat = FakeChat([OPENING, ["Got it."]])
    session, ws, wire, ready, connections, rt = reconnecting_session(chat)
    try:
        send_silence(ws, connections[0], 1.0)
        connections[0].emit(final("I was going to", 0.1, 0.9, speech_final=False))
        connections[0].emit(None)  # Deepgram hangs up
        wire.until("voice", available=False, reason="stt_closed", timeout=2)
        wire.until("voice", available=True, timeout=3)  # the retry, a second later
        say(ws, connections[-1], "My screen moved to Monday.")
        user, _ = wire.until("user_turn", turn=2)
        assert user["text"] == "My screen moved to Monday."
    finally:
        session.__exit__(None, None, None)


CRISIS_LINE = "I want to kill myself."
CRISIS_REPLY = ["I'm really glad you told me."]


def test_a_crisis_held_at_a_tap_mute_still_reaches_wren():
    # Final review C1: the endpoint held the owner's words, waiting for the rest of the turn, when they tapped Mute.
    chat = FakeChat([OPENING, CRISIS_REPLY])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final(CRISIS_LINE, 0.1, 0.9, speech_final=False))  # held for the rest of the turn
        wire.quiet(0.1)
        ws.send_json({"type": "mic", "on": False})
        user, _ = wire.until("user_turn", turn=2, timeout=2)
        assert user["text"] == CRISIS_LINE
    finally:
        session.__exit__(None, None, None)


def test_a_crisis_held_when_hearing_drops_still_reaches_wren():
    chat = FakeChat([OPENING, CRISIS_REPLY])
    session, ws, wire, ready, connections, rt = reconnecting_session(chat)
    try:
        send_silence(ws, connections[0], 1.0)
        connections[0].emit(final(CRISIS_LINE, 0.1, 0.9, speech_final=False))
        connections[0].emit(None)  # Deepgram hangs up before the turn commits
        user, _ = wire.until("user_turn", turn=2, timeout=2)
        assert user["text"] == CRISIS_LINE
    finally:
        session.__exit__(None, None, None)


def test_a_tap_mute_keeps_hearing_long_enough_for_the_last_words():
    # Final review C1, related: closing speech-to-text at once lost the final for words said just before the tap.
    chat = FakeChat([OPENING, CRISIS_REPLY])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_silence(ws, stt, 1.0)
        ws.send_json({"type": "mic", "on": False})  # Wren is listening, and the owner taps Mute mid-sentence
        wire.quiet(0.5)
        assert stt.finalized >= 1, "the tap asks Deepgram for what it has"
        stt.emit(final(CRISIS_LINE, 0.1, 0.9))  # its final, half a second later
        user, _ = wire.until("user_turn", turn=2, timeout=2)
        assert user["text"] == CRISIS_LINE
        wire.until("voice", available=False, reason="muted", timeout=4)  # then it lets go
    finally:
        session.__exit__(None, None, None)


def test_a_crisis_said_softly_while_a_reply_waits_at_its_gate_reaches_wren():
    # Final review I2: the owner's voice wasn't clearly louder than the room, so the words were taken for the room's.
    chat = FakeChat([OPENING, ["never said"], CRISIS_REPLY])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=GATED)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("I have a screen on Thursday.", 0.1, 0.9))  # waits at its 0.8 s gate
        stt.emit(final(CRISIS_LINE, 1.0, 1.4))
        user, _ = wire.until("user_turn", timeout=2)
        assert CRISIS_LINE in user["text"]
    finally:
        session.__exit__(None, None, None)


def test_closing_at_the_gate_saves_none_of_wrens_words_even_without_audio():
    # Final review I1: with text-to-speech down, a segment with no audio counted as played while it waited.
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["Thursday works."]])
    session, ws, wire, ready, stt, rt = speaking_session(
        chat, memory=memory, tts=FakeTts(error=RuntimeError("aura down")), tuning=replace(FAST, **SLOW_GATES),
    )
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("I have a screen on Thursday.", 0.1, 0.9))
        wire.quiet(0.3)  # the reply is ready and waiting
        ws.close()
        _wait_for(lambda: memory.closed and len(memory.appended) > 1, seconds=3)
        time.sleep(0.2)
        assert [(t["speaker"], t["text"]) for t in memory.appended[1:]] == [("user", "I have a screen on Thursday.")]
    finally:
        try:
            session.__exit__(None, None, None)
        except Exception:
            pass


def test_unmuting_during_the_mute_line_stops_it():
    # Final review minor 4: Wren went on saying "I've stopped listening" with the mic back on.
    chat = FakeChat([OPENING])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        say(ws, stt, "Stop listening.")
        wire.until("segment", turn=2)  # the line is going out, not yet played
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "mic", "on": True})
        wire.until("interrupt", turn=2, timeout=2)
    finally:
        session.__exit__(None, None, None)


def test_stop_listening_never_cuts_off_an_answer_to_a_crisis():
    chat = FakeChat([OPENING, ["I'm really glad you told me. ", "Please call nine eight eight."]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": CRISIS_LINE})
        wire.until("segment_end", turn=2, seg=0)
        ws.send_json({"type": "user_text", "text": "stop listening"})
        mic, seen = wire.until("mic", timeout=2)
        assert mic["on"] is False
        later = wire.quiet(0.5)
        assert not [m for m in seen + later if m["type"] == "interrupt"]
        assert not [m for m in later if m.get("text") == MUTED_LINE]
    finally:
        session.__exit__(None, None, None)


@pytest.mark.parametrize("page_paused", [False, True])
def test_saying_stop_listening_never_cuts_off_the_crisis_line(page_paused):
    # The owner's live check, 2026-12-18: typed, "stop listening" kept the crisis line going. Said out loud, it was
    # taken as an interruption first, so the line was cut and Wren said the muted line instead.
    chat = FakeChat([OPENING])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": CRISIS_LINE})
        wire.until("segment_end", turn=2, seg=0)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        if page_paused:  # the page heard their voice and paused Wren
            ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 400, "onset_ms": 450})
            wire.quiet(0.1)
        stt.emit(final("Stop listening.", 0.1, 0.9))
        mic, seen = wire.until("mic", timeout=2)
        later = wire.quiet(1.0)
        assert mic["on"] is False
        assert not [m for m in seen + later if m["type"] in ("interrupt", "user_turn")]
        assert not [m for m in seen + later if m.get("text") == MUTED_LINE]
        if page_paused:
            assert [m for m in seen + later if m["type"] == "resume" and m["turn"] == 2]  # the line plays on
    finally:
        session.__exit__(None, None, None)


def test_a_crisis_waiting_for_the_rest_of_the_turn_is_answered_when_they_ask_to_mute():
    # Wren's line for it is slow to start, so they go on before any of it plays, and their words wait.
    chat = FakeChat([OPENING])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tts=FakeTts(hang_once={WRENS_CRISIS_LINE}))
    try:
        send_audio(ws, stt, LOUD, 0.3)
        send_silence(ws, stt, 0.4)
        stt.emit(final("I want to die.", 0.1, 0.7))
        wire.until("user_turn", turn=2)
        for _ in range(15):  # they go on
            ws.send_bytes(LOUD)
        wire.until("reply_end", turn=2, outcome="continued")
        stt.emit(final("Stop listening.", 1.0, 1.4))
        user, seen = wire.until("user_turn", turn=3, timeout=2)
        assert user["text"] == "I want to die." and [m for m in seen if m["type"] == "mic"]
        segment, _ = wire.until("segment", turn=3, timeout=2)
        assert segment["text"] == WRENS_CRISIS_LINE and len(chat.calls) == 1  # Wren answers it, muted or not
    finally:
        session.__exit__(None, None, None)


def test_a_merged_turn_records_the_pause_it_absorbed():
    chat = FakeChat([OPENING, ["never said"], ["Monday it is."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("Can you help me tighten my", 0.1, 0.9))
        wire.until("user_turn", turn=2)
        for _ in range(15):  # they go on after a pause, before Deepgram's words for it arrive
            ws.send_bytes(LOUD)
        wire.until("reply_end", turn=2, outcome="continued")
        stt.emit(final("tell me about yourself?", 1.0, 1.6))
        metrics, _ = wire.until("metrics", turn=3)
        assert len(metrics["pauses_ms"]) == 1 and metrics["pauses_ms"][0] >= 0
    finally:
        session.__exit__(None, None, None)


def test_a_long_noise_while_thinking_recommits_the_first_part():
    chat = FakeChat([OPENING, ["never said"], ["Got it."]], hang_before={1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        send_silence(ws, stt, 1.0)
        stt.emit(final("Sprout moved my screen", 0.1, 0.9))
        wire.until("user_turn", turn=2)
        for _ in range(15):  # 300 ms of their voice, long enough to be them
            ws.send_bytes(LOUD)
        wire.until("reply_end", turn=2, outcome="continued")
        send_silence(ws, stt, 0.4)  # quiet again, and no words ever come
        again, _ = wire.until("user_turn", turn=3, timeout=3)
        assert again["text"] == "Sprout moved my screen"
    finally:
        session.__exit__(None, None, None)


ROOM = b"\x00\x06" * 320  # 20 ms of people talking a metre or two away: an eighth as loud as LOUD


def room_session(chat, **tuning):
    """A session that heard people talking nearby while Wren prepared its opening, then played it.
    The chat should delay the opening (delay_before={0: 1.0}) so the talk lands while Wren prepares."""
    stt = FakeStt()
    session = voice_session(make_runtime(chat, stt=stt, tuning=replace(FAST, **tuning)))
    ws, wire, ready = session.__enter__()
    send_audio(ws, stt, ROOM, 3.2)  # long enough for the server to trust what it learned
    send_silence(ws, stt, 0.4)  # a lull
    play(ws, wire, turn=1)
    return session, ws, wire, stt


def speaking_turn_2(ws, wire):
    """Reply 2 starts playing and keeps playing: the page never reports its end."""
    ws.send_json({"type": "user_text", "text": "Feedback please"})
    wire.until("segment_end", turn=2, seg=1)
    ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})


TWO_LINES = ["Lead with the number. ", "Then the result. "]


def test_room_talk_while_wren_prepares_doesnt_cancel_the_reply():
    session, ws, wire, stt = room_session(FakeChat([OPENING, ["Sure, let's start."]], delay_before={0: 1.0, 1: 1.0}))
    try:
        ws.send_json({"type": "user_text", "text": "Talk to me"})
        send_audio(ws, stt, ROOM, 0.6)  # still talking while Wren prepares its answer
        end, _ = wire.until("reply_end", turn=2, timeout=5)
        assert end["outcome"] == "complete"
    finally:
        session.__exit__(None, None, None)


def test_a_short_cough_while_wren_prepares_doesnt_cancel_the_reply():
    chat = FakeChat([OPENING, ["Got it."]], delay_before={1: 1.0})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Sprout moved my screen"})
        send_silence(ws, stt, 0.2)
        send_audio(ws, stt, LOUD, 0.1)  # a cough: too short to be the owner talking
        send_silence(ws, stt, 0.4)
        end, _ = wire.until("reply_end", turn=2, timeout=5)
        assert end["outcome"] == "complete"
    finally:
        session.__exit__(None, None, None)


def test_a_pause_with_no_words_resumes_despite_room_noise():
    session, ws, wire, stt = room_session(FakeChat([OPENING, TWO_LINES], delay_before={0: 1.0}), playback_grace_s=5.0)
    try:
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        send_audio(ws, stt, ROOM, 1.0, pace=True)  # the room keeps talking, and no words of theirs come
        wire.until("resume", turn=2, timeout=0.5)
    finally:
        session.__exit__(None, None, None)


def test_a_pause_ends_at_the_cap_even_while_voice_continues():
    chat = FakeChat([OPENING, TWO_LINES])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, playback_grace_s=8.0, pause_cap_s=1.0))
    try:
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        send_audio(ws, stt, LOUD, 1.6, pace=True)  # loud and steady, but no words ever come
        wire.until("resume", turn=2, timeout=0.5)
    finally:
        session.__exit__(None, None, None)


def test_background_words_while_wren_speaks_are_ignored(caplog):
    caplog.set_level(logging.INFO, logger="app.voice.session")
    chat = FakeChat([OPENING, TWO_LINES, ["Sure."]], delay_before={0: 1.0})
    session, ws, wire, stt = room_session(chat, playback_grace_s=5.0)
    try:
        speaking_turn_2(ws, wire)
        send_audio(ws, stt, ROOM, 0.3)
        stt.emit(final("did you see the game last night", 0.1, 0.9))
        assert not [m for m in wire.quiet(0.4) if m["type"] == "interrupt"]
        assert "ignored words while Wren spoke" in caplog.text and "game" not in caplog.text  # the live check can see misses
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "end"})
        ws.send_json({"type": "playback", "turn": 2, "seg": 1, "event": "start"})
        ws.send_json({"type": "playback", "turn": 2, "seg": 1, "event": "end"})
        wire.until("metrics", turn=2, outcome="complete")
        send_audio(ws, stt, LOUD, 0.3)
        send_silence(ws, stt, 0.4)
        stt.emit(final("Tell me more.", 1.0, 1.4))
        user, _ = wire.until("user_turn", turn=3)
        assert user["text"] == "Tell me more."  # the room's words never joined the owner's turn
    finally:
        session.__exit__(None, None, None)


def test_words_without_a_page_pause_dont_interrupt():
    # While Wren speaks, only the page's pause lets words in. The server's yardstick lags when talk
    # starts mid-session, and in the browser run that let the room's words cut Wren off.
    session, ws, wire, stt = room_session(FakeChat([OPENING, TWO_LINES], delay_before={0: 1.0}), playback_grace_s=5.0)
    try:
        speaking_turn_2(ws, wire)
        send_audio(ws, stt, LOUD, 0.3)
        stt.emit(final("Wait, stop.", 0.1, 0.4))
        assert not [m for m in wire.quiet(0.4) if m["type"] == "interrupt"]
    finally:
        session.__exit__(None, None, None)


def owner_turn_then_room(chat, room_s: float):
    """The owner says a turn at the phone; while Wren prepares the answer, the room talks for room_s."""
    session, ws, wire, stt = room_session(chat)
    send_audio(ws, stt, LOUD, 0.3)
    send_silence(ws, stt, 0.4)
    stt.emit(final("Sprout moved my screen", 0.1, 0.7))
    wire.until("user_turn", turn=2)
    send_audio(ws, stt, ROOM, room_s, pace=True)  # Deepgram's words for the rest lag behind
    return session, ws, wire, stt


def test_words_soon_after_your_voice_cancel_a_reply_being_prepared():
    chat = FakeChat([OPENING, ["never said"], ["Monday it is."]], delay_before={0: 1.0, 1: 4.0})
    session, ws, wire, stt = owner_turn_then_room(chat, 1.0)
    try:
        stt.emit(interim("to Monday", 1.0, 1.2))
        end, _ = wire.until("reply_end", turn=2, timeout=2)
        assert end["outcome"] == "continued"
    finally:
        session.__exit__(None, None, None)


def test_words_long_after_your_voice_dont_cancel_a_reply_being_prepared():
    chat = FakeChat([OPENING, ["Got it."]], delay_before={0: 1.0, 1: 4.0})
    session, ws, wire, stt = owner_turn_then_room(chat, 2.5)
    try:
        stt.emit(interim("did you see the game", 1.0, 1.2))
        end, _ = wire.until("reply_end", turn=2, timeout=4)
        assert end["outcome"] == "complete"
    finally:
        session.__exit__(None, None, None)


def test_room_talk_in_the_first_seconds_doesnt_replace_the_opening():
    stt = FakeStt()
    rt = make_runtime(FakeChat([OPENING, ["Sure."]], delay_before={0: 1.5}), stt=stt)
    with voice_session(rt) as (ws, wire, _):
        send_silence(ws, stt, 2.0)  # a quiet start...
        send_audio(ws, stt, ROOM, 0.3)  # ...then people nearby start talking
        stt.emit(final("Heads up.", 0.1, 0.5))
        end, _ = wire.until("reply_end", turn=1, timeout=5)
        assert end["outcome"] == "complete"


QUIET = b"\x00\x00" * 320  # 20 ms of silence


def test_a_pause_holds_through_the_gaps_between_words():
    chat = FakeChat([OPENING, TWO_LINES])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, playback_grace_s=8.0, pause_cap_s=5.0))
    try:
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        for _ in range(6):  # about 2 s of talking with the usual gaps between words, before any words arrive
            send_audio(ws, stt, LOUD, 0.2, pace=True)
            send_audio(ws, stt, QUIET, 0.16, pace=True)
        assert not [m for m in wire.quiet(0.05) if m["type"] == "resume"]
        send_silence(ws, stt, 0.6)
        stt.emit(finalized())  # Deepgram's answer to the Finalize that silence sends: no words in the murmur
        wire.until("resume", turn=2, timeout=2)
    finally:
        session.__exit__(None, None, None)


def test_a_pause_waits_for_the_words_of_speech_that_has_stopped():
    # The browser sample (2026-12-09 and 12-19): the page paused Wren for "scheduled for Thursday", the voice
    # stopped, and the server resumed before Nova-3's words came, then dropped them as the room's.
    chat = FakeChat([OPENING, TWO_LINES, ["Thursday, got it."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, playback_grace_s=8.0))
    try:
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        send_audio(ws, stt, LOUD, 0.5, pace=True)  # "scheduled for Thursday"
        send_silence(ws, stt, 0.4)
        assert not [m for m in wire.quiet(0.6) if m["type"] == "resume"]  # quiet, past the window, no words yet
        stt.emit(finalized("Scheduled for Thursday.", 0.0, 0.5))
        wire.until("interrupt", turn=2, timeout=2)
        user, _ = wire.until("user_turn", turn=3, timeout=2)
        assert user["text"] == "Scheduled for Thursday."
    finally:
        session.__exit__(None, None, None)


def test_a_pause_resumes_once_its_words_turn_out_to_be_a_backchannel():
    chat = FakeChat([OPENING, TWO_LINES])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, playback_grace_s=8.0, pause_cap_s=5.0))
    try:
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        send_audio(ws, stt, LOUD, 0.3, pace=True)
        send_silence(ws, stt, 0.4)
        assert not [m for m in wire.quiet(0.5) if m["type"] == "resume"]
        stt.emit(finalized("Mm-hmm.", 0.0, 0.3))
        resumed, seen = wire.until("resume", turn=2, timeout=0.5)  # with the words, long before the 5 s cap
        assert not [m for m in seen if m["type"] == "interrupt"]
    finally:
        session.__exit__(None, None, None)


def test_a_pause_whose_words_never_come_ends_at_the_cap():
    chat = FakeChat([OPENING, TWO_LINES])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, playback_grace_s=8.0, pause_cap_s=1.5))
    try:
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        paused_at = time.monotonic()
        send_audio(ws, stt, LOUD, 0.3, pace=True)
        send_silence(ws, stt, 0.4)
        wire.until("resume", turn=2, timeout=2)
        assert time.monotonic() - paused_at >= 1.4  # held to the cap: no final ever covered their voice
    finally:
        session.__exit__(None, None, None)


def test_a_pause_stops_waiting_for_words_when_speech_to_text_hangs_up():
    chat = FakeChat([OPENING, TWO_LINES])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=replace(FAST, playback_grace_s=8.0, pause_cap_s=5.0))
    try:
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        send_audio(ws, stt, LOUD, 0.3, pace=True)
        send_silence(ws, stt, 0.4)
        stt.emit(None)  # Deepgram hangs up before the words come, and this test allows no second connection
        wire.until("resume", turn=2, timeout=1.5)  # once they're quiet, not at the 5 s cap
    finally:
        session.__exit__(None, None, None)


def test_after_speech_to_text_reconnects_a_pause_doesnt_wait_for_the_old_streams_words():
    chat = FakeChat([OPENING, TWO_LINES])
    tuning = replace(FAST, playback_grace_s=8.0, pause_cap_s=5.0)
    session, ws, wire, ready, connections, rt = reconnecting_session(chat, tuning=tuning)
    try:
        send_audio(ws, connections[0], LOUD, 0.3)  # their voice, which the old stream never finalized:
        connections[0].emit(None)  # Deepgram hung up first
        wire.until("voice", available=True, timeout=3)  # the retry, a second later
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        wire.until("resume", turn=2, timeout=1.5)  # no voice since the reconnect: the window, not the cap
    finally:
        session.__exit__(None, None, None)


def test_in_a_noisy_room_a_pause_asks_nova_3_for_the_words():
    # Final review: steady room talk keeps the silence detector hearing speech, so it never sends Finalize, and the
    # pause would wait for words until the cap. Once the owner is quiet, the session asks for them itself.
    chat = FakeChat([OPENING, TWO_LINES], delay_before={0: 1.0})
    session, ws, wire, stt = room_session(chat, playback_grace_s=8.0, pause_cap_s=5.0)
    try:
        speaking_turn_2(ws, wire)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        asked = stt.finalized
        send_audio(ws, stt, LOUD, 0.3, pace=True)  # a cough, close to the phone
        send_audio(ws, stt, ROOM, 0.8, pace=True)  # and the room talks on
        assert stt.finalized > asked
        stt.emit(finalized())
        wire.until("resume", turn=2, timeout=1.0)  # with the words, long before the 5 s cap
    finally:
        session.__exit__(None, None, None)


def test_a_reconnect_keeps_what_the_room_sounded_like():
    connections: list[FakeStt] = []

    async def connect():
        connections.append(FakeStt())
        return connections[-1]

    runtime = make_runtime(FakeChat([OPENING, ["Sure, let's start."]], delay_before={0: 1.0, 1: 1.0}), stt_factory=connect)
    with voice_session(runtime) as (ws, wire, ready):
        send_audio(ws, connections[0], ROOM, 3.2)  # people talking nearby while the opening is prepared
        send_silence(ws, connections[0], 0.4)
        play(ws, wire, turn=1)
        session_id = ready["session_id"]
    with voice_session(runtime, session_id=session_id) as (ws, wire, ready):
        assert ready["resumed"] is True
        ws.send_json({"type": "user_text", "text": "Talk to me"})
        send_audio(ws, connections[1], ROOM, 0.6)  # the same people, still talking
        end, _ = wire.until("reply_end", timeout=5)  # a new socket counts turns from 1
        assert end["outcome"] == "complete"


def test_a_crisis_over_wren_interrupts_without_a_page_pause():
    chat = FakeChat([OPENING, TWO_LINES, ["I'm here with you."]], delay_before={0: 1.0})
    session, ws, wire, stt = room_session(chat, playback_grace_s=5.0)
    try:
        speaking_turn_2(ws, wire)
        stt.emit(final("I want to end my life.", 0.1, 0.9))  # the page missed them; this can't be dropped
        wire.until("interrupt", turn=2, timeout=2)
    finally:
        session.__exit__(None, None, None)


# D01 (code review 2026-12-09): every word of "I want to die" is in this reply, so the echo and backchannel filters
# took the crisis for Wren's own voice and dropped it. It isn't in Wren's order, so it's the owner's.
ECHO_HEAVY = ["I want to hear how it went first. ", "That's a hill to die on. "]


def test_a_crisis_over_an_echo_heavy_reply_interrupts_after_a_page_pause():
    chat = FakeChat([OPENING, ECHO_HEAVY], hang_after={1: 2})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "How was my answer?"})
        wire.until("segment_end", turn=2, seg=1)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 100, "onset_ms": 120})
        wire.quiet(0.1)
        stt.emit(final("I want to die.", 0.1, 0.9))
        wire.until("interrupt", turn=2, timeout=2)
        send_silence(ws, stt, 1.0)
        user, _ = wire.until("user_turn", turn=3, timeout=3)
        assert user["text"] == "I want to die."
        segment, _ = wire.until("segment", turn=3, timeout=2)
        assert segment["text"] == WRENS_CRISIS_LINE
    finally:
        session.__exit__(None, None, None)


def test_a_crisis_over_an_echo_heavy_reply_interrupts_without_a_page_pause():
    chat = FakeChat([OPENING, ECHO_HEAVY], delay_before={0: 1.0})
    session, ws, wire, stt = room_session(chat, playback_grace_s=5.0)
    try:
        speaking_turn_2(ws, wire)  # Wren is still speaking: the page never paused it
        stt.emit(final("I want to die.", 0.1, 0.9))
        wire.until("interrupt", turn=2, timeout=2)
        send_silence(ws, stt, 1.0)
        user, _ = wire.until("user_turn", turn=3, timeout=3)
        assert user["text"] == "I want to die."
    finally:
        session.__exit__(None, None, None)


@pytest.mark.parametrize("heard", [
    "thinking about suicide call or text nine eight eight",
    "If you're thinking about suicide, call or text 988.",  # smart_format writes the number as digits
])
def test_wrens_own_words_about_a_crisis_heard_back_never_interrupt_it(heard):
    # Without this, a reply that says "suicide" would cut itself off when the mic picks it up, and could loop.
    chat = FakeChat([OPENING, ["If you're thinking about suicide, call or text nine eight eight. "]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Some weeks are a lot."})
        wire.until("segment_end", turn=2, seg=0)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 900, "onset_ms": 950})
        wire.quiet(0.1)
        stt.emit(final(heard, 0.1, 0.9))  # the speakers, heard back
        later = wire.quiet(0.4)
        assert not [m for m in later if m["type"] in ("interrupt", "user_turn")]
    finally:
        session.__exit__(None, None, None)


def test_a_crisis_in_the_echo_tail_becomes_a_turn():
    chat = FakeChat([OPENING, ["I want to hear the story you'd die on. "]])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "What should I practice?"})
        play(ws, wire, turn=2)
        send_silence(ws, stt, 1.0)
        stt.emit(final("I want to die.", 0.1, 0.9))  # every word was in Wren's reply, but not in its order
        user, _ = wire.until("user_turn", turn=3, timeout=2)
        assert user["text"] == "I want to die."
    finally:
        session.__exit__(None, None, None)


def test_a_reply_finishes_even_if_the_browser_never_reports_playback():
    with voice_session(make_runtime(FakeChat([["I'm Wren, an AI."]]), stt=FakeStt())) as (ws, wire, _):
        wire.until("reply_end", turn=1)  # all audio sent; the page never says it played
        metrics, _ = wire.until("metrics", turn=1, outcome="complete", timeout=3)
        assert metrics["ttfa_ms"] is None


def test_echo_of_the_last_reply_right_after_it_ends_is_dropped():
    chat = FakeChat([OPENING, ["You lost me around the second project."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "How was that?"})
        play(ws, wire, turn=2)
        send_silence(ws, stt, 1.0)
        stt.emit(final("around the second project", 0.1, 0.9))  # Nova-3 catching up on the speakers' tail
        assert not [m for m in wire.quiet(0.4) if m["type"] == "user_turn"]
        stt.emit(final("Monday works.", 0.95, 0.99))
        user, _ = wire.until("user_turn")
        assert user["text"] == "Monday works."
    finally:
        session.__exit__(None, None, None)


def test_the_ticker_survives_an_unexpected_error(monkeypatch):
    from app.voice import endpoint

    calls = {"n": 0}
    real_poll = endpoint.EndOfTurn.poll

    def flaky_poll(self, now):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real_poll(self, now)

    monkeypatch.setattr(endpoint.EndOfTurn, "poll", flaky_poll)
    chat = FakeChat([OPENING, ["Lead with the number. ", "Then the result. "]], hang_after={1: 2})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Feedback please"})
        wire.until("segment_end", turn=2, seg=1)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 80, "onset_ms": 110})
        wire.until("resume", turn=2, timeout=2)  # the ticker is what resumes a pause
        assert calls["n"] > 1
    finally:
        session.__exit__(None, None, None)


def test_typed_text_interrupts_and_commits():
    chat = FakeChat([OPENING, ["Okay so here is the thing. ", "And more."]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Tell me"})
        wire.until("segment_end", turn=2, seg=0)
        ws.send_json({"type": "user_text", "text": "Actually, Tuesday."})
        wire.until("interrupt", turn=2)
        user, _ = wire.until("user_turn", turn=3)
        assert user["text"] == "Actually, Tuesday."
    finally:
        session.__exit__(None, None, None)


def test_stt_failure_switches_to_text_and_text_still_works():
    stt = FakeStt(fail=RuntimeError("deepgram hung up"))
    chat = FakeChat([OPENING, ["Text still works."]])
    with voice_session(make_runtime(chat, stt=stt)) as (ws, wire, ready):
        lost, _ = wire.until("voice")
        assert lost == {"type": "voice", "available": False, "reason": "stt_closed"}
        ws.send_json({"type": "user_text", "text": "hello"})
        user, _ = wire.until("user_turn", text="hello")
        segment, _ = wire.until("segment", turn=user["turn"])
        assert segment["text"] == "Text still works."


STALLED = {"type": "voice", "available": False, "reason": "stt_stalled"}


def test_a_stalled_deepgram_send_drops_hearing_and_keeps_the_session_going():
    stalled, fresh = FakeStt(hang={"send"}), FakeStt()
    connections = [stalled, fresh]

    async def connect():
        return connections.pop(0)

    chat = FakeChat([OPENING, ["Text still works."]])
    rt = make_runtime(chat, stt_factory=connect, tuning=replace(FAST, stt_send_timeout_s=0.2))
    with voice_session(rt) as (ws, wire, _):
        play(ws, wire, turn=1)
        ws.send_bytes(b"\x00" * 640)
        lost, _ = wire.until("voice", timeout=2)
        assert lost == STALLED and stalled.closed
        ws.send_json({"type": "user_text", "text": "hello"})
        _, seen = wire.until("reply_end", turn=2, outcome="complete")
        back = {"type": "voice", "available": True}
        if back not in seen:
            wire.until("voice", available=True, timeout=3)  # the usual retry, after a second


def test_a_stalled_keepalive_doesnt_freeze_the_ticker():
    stt = FakeStt(hang={"keep_alive"})
    chat = FakeChat([OPENING, ["Still here."]])
    rt = make_runtime(chat, stt=stt, tuning=replace(FAST, keepalive_s=0.1, stt_send_timeout_s=0.2))
    with voice_session(rt) as (ws, wire, _):
        lost, _ = wire.until("voice", timeout=2)  # no audio arrives, so the ticker sends a KeepAlive
        assert lost == STALLED
        ws.send_json({"type": "user_text", "text": "hello"})
        wire.until("reply_end", turn=2, outcome="complete")
        # Nobody reports playback, so only the ticker can finish the turn.
        wire.until("metrics", turn=2, outcome="complete", timeout=3)


def test_tts_failure_still_delivers_the_text():
    chat = FakeChat([["I'm Wren, an AI."]])  # a first session's opening says so
    with voice_session(make_runtime(chat, stt=FakeStt(), tts=FakeTts(error=RuntimeError("aura down")))) as (ws, wire, _):
        segment, _ = wire.until("segment", turn=1)
        end, _ = wire.until("segment_end", turn=1, seg=0)
        assert segment["text"] == "I'm Wren, an AI." and end["samples"] == 0
        wire.until("metrics", turn=1, outcome="complete")  # nothing to play, so the turn completes


def test_disconnect_mid_reply_cancels_and_saves_heard_text():
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["Okay so here is the thing. ", "And more."]], hang_after={1: 1})
    session, ws, wire, ready, stt, rt = speaking_session(chat, memory=memory)
    try:
        ws.send_json({"type": "user_text", "text": "hello"})
        wire.until("segment_end", turn=2, seg=0)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        wire.quiet(0.1)
        ws.close()
        deadline = time.monotonic() + 3
        while not memory.closed and time.monotonic() < deadline:
            time.sleep(0.02)
        assert memory.closed == [ready["session_id"]]
        wren = [t for t in memory.appended if t["speaker"] == "wren"][-1]
        assert wren.get("interrupted") is True
        assert wren["text"] and "Okay so here is the thing.".startswith(wren["text"])
        assert {"id": f"{ready['session_id']}:t02", "speaker": "user", "text": "hello"} in memory.appended
        assert 1 in chat.cancelled and stt.closed
    finally:
        try:
            session.__exit__(None, None, None)
        except Exception:
            pass


def test_reconnect_with_session_id_resumes_history():
    chat = FakeChat([OPENING, ["Noted."], ["You said hello there."]])
    runtime = make_runtime(chat, stt=None)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        ws.send_json({"type": "user_text", "text": "hello there"})
        play(ws, wire, turn=2)
        session_id = ready["session_id"]
    with voice_session(runtime, session_id=session_id) as (ws, wire, ready):
        assert ready["session_id"] == session_id and ready["resumed"] is True
        ws.send_json({"type": "user_text", "text": "what did I say?"})
        wire.until("reply_end")
    contents = [m["content"] for m in chat.calls[2]]
    assert "hello there" in contents and "Noted." in contents and len(chat.calls) == 3  # no second opening


def _wait_for(check, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)


def _talk_with_memory_off(runtime) -> str:
    """A first connection while the database is down: the opening, then one exchange. Returns the session id."""
    with voice_session(runtime) as (ws, wire, ready):
        assert ready["memory"] == "off: database unreachable (OperationalError)"
        play(ws, wire, turn=1)
        ws.send_json({"type": "user_text", "text": "My Sprout screen is Thursday."})
        play(ws, wire, turn=2)
        return ready["session_id"]


def test_a_failed_save_is_tried_once_more():
    memory = FlakyMemory(failures=1)
    runtime = make_runtime(FakeChat([OPENING]), stt=None, memory=memory)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        _wait_for(lambda: memory.appended, seconds=3)
    assert memory.tries == 2
    assert [(t["speaker"], t["text"]) for t in memory.appended] == [("wren", "Hi, I'm Wren, an AI. How's the week going?")]


def test_a_conversation_that_began_with_memory_off_is_saved_once_memory_is_back():
    chat = FakeChat([OPENING, ["Noted."], ["Got it."]])
    runtime = make_runtime(chat, stt=None, memory=NoMemory("database unreachable (OperationalError)"))
    session_id = _talk_with_memory_off(runtime)
    memory = runtime.memory.memory = SavingMemory(Background(Profile("Maya", "", (), "UTC")))  # the database is back
    with voice_session(runtime, session_id=session_id) as (ws, wire, ready):
        assert (ready["session_id"], ready["memory"], ready["resumed"]) == (session_id, "on", True)
        ws.send_json({"type": "user_text", "text": "And Corvid on Monday."})
        play(ws, wire, turn=1)
        _wait_for(lambda: len(memory.appended) == 2, seconds=3)
    assert memory.saved == [(session_id, [
        {"id": f"{session_id}:t01", "speaker": "wren", "text": "Hi, I'm Wren, an AI. How's the week going?"},
        {"id": f"{session_id}:t02", "speaker": "user", "text": "My Sprout screen is Thursday."},
        {"id": f"{session_id}:t03", "speaker": "wren", "text": "Noted."},
    ])]
    assert [(t["id"], t["text"]) for t in memory.appended] == [
        (f"{session_id}:t04", "And Corvid on Monday."), (f"{session_id}:t05", "Got it.")]
    assert "- Name: Maya" in chat.calls[2][0]["content"]  # the background loaded with it


def test_a_conversation_that_cant_be_saved_once_memory_is_back_says_memory_is_off():
    chat = FakeChat([OPENING, ["Noted."], ["Got it."]])
    runtime = make_runtime(chat, stt=None, memory=NoMemory("database unreachable (OperationalError)"))
    session_id = _talk_with_memory_off(runtime)
    memory = runtime.memory.memory = SavingMemory(error=psycopg.OperationalError("down"))
    with voice_session(runtime, session_id=session_id) as (ws, wire, ready):
        assert ready["memory"] == "off: session save failed (OperationalError)"
        ws.send_json({"type": "user_text", "text": "And Corvid on Monday."})
        play(ws, wire, turn=1)
        _wait_for(lambda: memory.appended, seconds=0.5)
    assert memory.appended == []  # nothing goes to a session the database doesn't have


def test_a_conversation_that_began_with_memory_on_isnt_saved_again_on_reconnect():
    chat = FakeChat([OPENING])
    memory = SavingMemory()
    runtime = make_runtime(chat, stt=None, memory=memory)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        session_id = ready["session_id"]
    with voice_session(runtime, session_id=session_id) as (ws, wire, ready):
        assert (ready["session_id"], ready["memory"], ready["resumed"]) == (session_id, "on", True)
    assert memory.saved == []


def test_pauses_extend_the_playback_deadline():
    chat = FakeChat([OPENING, ["Lead with the number and then the result."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Feedback please"})
        wire.until("reply_end", turn=2)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 50, "onset_ms": 100})
        for _ in range(50):  # about 1 s of murmuring: longer than the audio plus the grace
            ws.send_bytes(LOUD)
            time.sleep(0.02)
        send_silence(ws, stt, 0.4)
        stt.emit(finalized())  # Deepgram's answer to the Finalize that silence sends: no words in the murmur
        wire.until("resume", turn=2, timeout=3)
        assert not [m for m in wire.quiet(0.3) if m.get("outcome") == "complete"]  # the browser is still playing
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "end"})
        wire.until("metrics", turn=2, outcome="complete")
    finally:
        session.__exit__(None, None, None)


def test_a_twice_paused_reply_can_still_be_interrupted():
    chat = FakeChat([OPENING, ["Lead with the number and then the result."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Feedback please"})
        wire.until("reply_end", turn=2)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        for played in (40, 80):  # two pauses with no words, as echo on speakers causes
            ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": played, "onset_ms": 100})
            wire.until("resume", turn=2, timeout=3)
        wire.quiet(0.2)  # past the old deadline: 200 ms of audio plus 0.5 s of grace
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 120, "onset_ms": 100})
        stt.emit(interim("wait, I meant Monday"))
        wire.until("interrupt", turn=2)
    finally:
        session.__exit__(None, None, None)


def test_a_barge_in_for_a_finished_reply_gets_a_resume():
    with voice_session(make_runtime(FakeChat([OPENING]), stt=FakeStt())) as (ws, wire, _):
        play(ws, wire, turn=1)
        ws.send_json({"type": "barge_in", "turn": 1, "seg": 0, "played_ms": 300, "onset_ms": 100})
        wire.until("resume", turn=1, timeout=2)


def test_the_session_cap_closes_with_its_own_code():
    rt = make_runtime(FakeChat([OPENING]), stt=None, tuning=replace(FAST, session_cap_s=1.0))
    with voice_session(rt) as (ws, wire, _):
        over, _ = wire.until("error", code="session_over", timeout=3)
        assert over["message"].strip(), "the cap tells the user why the session ended"
        assert wire.next(timeout=3) == {"type": "_closed", "code": 4410}  # the page doesn't reconnect after it


def test_the_cap_mid_reply_saves_what_was_heard():
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["First sentence here is long enough to cut. ", "Second one. "]], hang_after={1: 2})
    rt = make_runtime(chat, stt=FakeStt(), memory=memory, tuning=replace(FAST, session_cap_s=1.5))
    with voice_session(rt) as (ws, wire, ready):
        play(ws, wire, turn=1)
        ws.send_json({"type": "user_text", "text": "Give me feedback"})
        wire.until("segment_end", turn=2, seg=1)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        wire.until("error", code="session_over", timeout=3)
        deadline = time.monotonic() + 3
        while not memory.closed and time.monotonic() < deadline:  # the shutdown saves, then closes the session
            time.sleep(0.02)
    assert memory.closed == [ready["session_id"]]
    wren = [t for t in memory.appended if t["speaker"] == "wren"][-1]
    assert wren["text"] == "First sentence here is long enough to cut." and wren.get("interrupted") is True


def test_a_cough_before_the_opening_plays_keeps_it():
    stt = FakeStt()
    rt = make_runtime(FakeChat([OPENING], delay_before={0: 0.3}), stt=stt)
    with voice_session(rt) as (ws, wire, _):
        for _ in range(5):  # 100 ms of noise while the opening is still being prepared
            ws.send_bytes(LOUD)
        send_silence(ws, stt, 0.4)
        segments = play(ws, wire, turn=1)
        assert [s["text"] for s in segments] == ["Hi, I'm Wren, an AI.", "How's the week going?"]


def test_words_before_the_opening_still_replace_it():
    stt = FakeStt()
    rt = make_runtime(FakeChat([OPENING, ["Sure. Start with your opener."]], hang_before={0}), stt=stt)
    with voice_session(rt) as (ws, wire, _):
        send_silence(ws, stt, 3.2)  # long enough to know the room is quiet
        send_audio(ws, stt, LOUD, 0.3)  # then the owner talks first
        stt.emit(final("Can we practice my Sprout answer?", 0.1, 0.9))
        end, _ = wire.until("reply_end", turn=1)
        assert end["outcome"] == "continued"
        user, _ = wire.until("user_turn", turn=2)
        assert user["text"] == "Can we practice my Sprout answer?"


def test_a_rejected_message_is_logged_without_its_text(caplog):
    with voice_session(make_runtime(FakeChat([OPENING]), stt=None)) as (ws, wire, _):
        play(ws, wire, turn=1)
        with caplog.at_level(logging.INFO, logger="app.voice.session"):
            ws.send_json({"type": "user_text", "text": "my private story " * 400})
            wire.quiet(0.2)
    assert "ignoring a bad client message" in caplog.text and "private story" not in caplog.text


def test_typed_text_over_the_cap_gets_a_too_long_error_and_the_session_goes_on():
    # Live session aff96a67 (2026-12-10): a pasted job description was dropped with no word to the page.
    chat = FakeChat([OPENING, ["Got it."]])
    with voice_session(make_runtime(chat, stt=None)) as (ws, wire, _):
        play(ws, wire, turn=1)
        ws.send_json({"type": "user_text", "text": "x" * (USER_TEXT_MAX + 1)})
        error, seen = wire.until("error")
        assert error["code"] == "too_long" and "6,000" in error["message"]
        assert not any(m["type"] == "user_turn" for m in seen), "nothing reached Wren"
        ws.send_json({"type": "user_text", "text": "Shorter, then."})
        user, _ = wire.until("user_turn", turn=2)
        assert user["text"] == "Shorter, then."


def test_a_second_barge_in_during_the_same_pause_changes_nothing():
    chat = FakeChat([OPENING, ["Lead with the number and then the result."]])
    tuning = replace(FAST, confirm_window_s=0.6, playback_grace_s=5.0)
    session, ws, wire, ready, stt, rt = speaking_session(chat, tuning=tuning)
    try:
        ws.send_json({"type": "user_text", "text": "Feedback please"})
        wire.until("reply_end", turn=2)
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 50, "onset_ms": 100})
        paused_at = time.monotonic()
        wire.quiet(0.4)
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 50, "onset_ms": 100})  # the same pause again
        assert not [m for m in wire.quiet(0.1) if m["type"] == "resume"]  # not taken for a stale one
        wire.until("resume", turn=2, timeout=2)
        assert time.monotonic() - paused_at < 0.9  # the window still runs from the first barge_in
    finally:
        session.__exit__(None, None, None)


def test_a_mock_hands_off_and_the_hold_follows_the_interviewer():
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["[mock: Sprout]"], ["Okay. ", "Why Sprout?"]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, memory=memory, tuning=replace(FAST, think_mock_s=0.4))
    try:
        ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
        mock, _ = wire.until("mock")
        assert mock["on"] is True and mock["company"] == "Sprout" and mock["title"] == "interviewer"
        segments = play(ws, wire, turn=2)
        assert segments[0]["text"] == "Okay, stepping into role." and "role" not in segments[0]
        assert [s.get("role") for s in segments[1:]] == ["interviewer", "interviewer"]
        send_silence(ws, stt, 1.0)
        stt.emit(final("I studied information management.", 0.2, 0.8))
        metrics, _ = wire.until("metrics", turn=3)
        assert metrics["mode"] == "mock" and metrics["endpoint_ms"] >= 400
        saved = [(r["speaker"], r.get("mock"), r.get("as")) for r in memory.appended]
        assert saved[1:4] == [("user", None, None), ("wren", None, None), ("wren", 1, "interviewer")]  # [0] is the opening
    finally:
        session.__exit__(None, None, None)


def test_role_segments_are_spoken_in_the_interviewer_voice():
    tts = FakeTts()
    chat = FakeChat([OPENING, ["[mock]"]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, tts=tts)
    try:
        ws.send_json({"type": "user_text", "text": "Let's practice."})
        play(ws, wire, turn=2)
        assert [in_role for _, in_role in tts.spoken[-3:]] == [False, True, True]
    finally:
        session.__exit__(None, None, None)


def test_a_handoff_cut_before_its_switch_line_is_undone():
    chat = FakeChat([OPENING, ["Sure, let's run the Sprout screen together. [mock]"]])
    tts = FakeTts(hang_once={"Walk me through your background."})  # the question is still being said
    session, ws, wire, ready, stt, rt = speaking_session(chat, tts=tts)
    try:
        ws.send_json({"type": "user_text", "text": "Can we practice?"})
        wire.until("segment_end", turn=2, seg=2)  # the introduction, in role, is synthesized too
        ws.send_json({"type": "playback", "turn": 2, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 100, "onset_ms": 120})
        wire.quiet(0.1)
        stt.emit(interim("wait, not tonight"))
        wire.until("interrupt", turn=2)
        wire.until("mock", on=False)
        assert rt.registry.get(ready["session_id"]).mock is None
    finally:
        session.__exit__(None, None, None)


def practice_runtime(chat=None, **options):
    """A server where SPROUT_JOB is saved."""
    memory = options.pop("memory", None) or RecordingMemory(Background(jobs=(SPROUT_JOB,)))
    return make_runtime(chat or FakeChat([]), memory=memory, **options)


def test_a_session_for_a_job_opens_on_its_interview():
    memory = RecordingMemory(Background(jobs=(SPROUT_JOB,)))
    with voice_session(practice_runtime(memory=memory, stt=None), job=SPROUT_JOB.id) as (ws, wire, ready):
        segments = play(ws, wire, turn=1)
        assert segments[0]["text"] == "Hi, I'm Wren, an AI." and segments[-1]["text"] == PLAN[0].text
        assert [s.get("role") for s in segments] == [None] * 4 + ["interviewer"] * 2
        _wait_for(lambda: memory.appended, seconds=3)
    assert memory.modes == ["mock"] and memory.appended[-1]["q"] == 1


def test_a_reconnect_with_the_same_job_never_restarts_the_interview():
    runtime = practice_runtime(FakeChat([["So you ran the floor. [move on]"]]), stt=None)
    with voice_session(runtime, job=SPROUT_JOB.id) as (ws, wire, ready):
        play(ws, wire, turn=1)
    with voice_session(runtime, session_id=ready["session_id"], job=SPROUT_JOB.id) as (ws, wire, ready):
        assert ready["resumed"] is True
        ws.send_json({"type": "user_text", "text": "I ran a store."})
        assert [s["text"] for s in play(ws, wire, turn=1)] == ["So you ran the floor.", PLAN[1].text]  # the new socket's first turn


def test_a_practice_picked_up_after_a_restart_never_opens_again():
    said = [HistoryTurn("s:t01", "wren", "Hi, I'm Wren, an AI."), HistoryTurn("s:t02", "wren", PLAN[0].text, mock=1, in_role=True, q=1)]
    memory = RecordingMemory(Background(jobs=(SPROUT_JOB,)), said)  # this server never saw the session, and its turns are saved
    with voice_session(practice_runtime(memory=memory, stt=None), session_id="s", job=SPROUT_JOB.id) as (ws, wire, ready):
        assert ready["resumed"] is True
        assert not [m for m in wire.quiet(0.3) if m["type"] == "segment"]


def test_a_reconnect_before_anything_was_heard_opens_from_the_top():
    runtime = practice_runtime(stt=None, tuning=replace(FAST, playback_grace_s=5.0))
    with voice_session(runtime, job=SPROUT_JOB.id) as (ws, wire, ready):
        wire.until("reply_end", turn=1)  # it all went out, and the page never played it
    with voice_session(runtime, session_id=ready["session_id"], job=SPROUT_JOB.id) as (ws, wire, ready):
        assert ready["resumed"] is False
        segments = play(ws, wire, turn=1)
        assert segments[0]["text"] == "Hi, I'm Wren, an AI." and segments[-1]["text"] == PLAN[0].text


def test_a_start_cut_off_before_its_hand_off_begins_again():
    stt = FakeStt()
    with voice_session(practice_runtime(stt=stt), job=SPROUT_JOB.id) as (ws, wire, ready):
        wire.until("reply_end", turn=1)
        ws.send_json({"type": "playback", "turn": 1, "seg": 0, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 1, "seg": 0, "played_ms": 100, "onset_ms": 120})
        wire.quiet(0.1)
        stt.emit(interim("sounds good let's begin"))
        wire.until("interrupt", turn=1)
        wire.until("mock", on=False)
        stt.emit(final("Sounds good, let's begin.", 0.1, 0.9))
        segments = play(ws, wire, turn=2)
        assert segments[0]["text"] == "Hi, I'm Wren, an AI." and segments[-1]["text"] == PLAN[0].text


def playing(ws, seg: int, first: int = 0):
    """The page has played turn 1's segments from `first` up to this one, which is playing now."""
    for before in range(first, seg):
        ws.send_json({"type": "playback", "turn": 1, "seg": before, "event": "start"})
        ws.send_json({"type": "playback", "turn": 1, "seg": before, "event": "end"})
    ws.send_json({"type": "playback", "turn": 1, "seg": seg, "event": "start"})


@pytest.mark.parametrize("late", [False, True])
def test_wrens_own_step_out_line_heard_back_changes_nothing(late):
    stt = FakeStt()
    runtime = practice_runtime(stt=stt, tuning=replace(FAST, playback_grace_s=5.0))
    with voice_session(runtime, job=SPROUT_JOB.id) as (ws, wire, ready):
        wire.until("reply_end", turn=1)
        playing(ws, 2)
        send_silence(ws, stt, 1.0)  # the speakers' echo of its third line is in here
        if late:  # Nova-3's words lag the audio: by now Wren has gone on, and the line ended a while ago
            playing(ws, 4, first=2)
            wire.quiet(0.5)
        ws.send_json({"type": "barge_in", "turn": 1, "seg": 4 if late else 2, "played_ms": 50, "onset_ms": 100})
        stt.emit(final("say step out any time and I'm back", 0.1, 0.9))
        seen = wire.quiet(0.8)
        assert "resume" in [m["type"] for m in seen]
        assert not [m for m in seen if m["type"] in ("interrupt", "user_turn", "mock")]
        assert runtime.registry.get(ready["session_id"]).mock.on is True


@pytest.mark.parametrize("seg, words", [(4, "Wren, step out."), (5, "Step out."), (5, "Could you step out?")])
def test_step_out_works_while_the_opening_that_says_it_still_plays(seg, words):
    stt = FakeStt()
    runtime = practice_runtime(FakeChat([["Sure. What's up?"]]), stt=stt, tuning=replace(FAST, playback_grace_s=5.0))
    with voice_session(runtime, job=SPROUT_JOB.id) as (ws, wire, ready):
        wire.until("reply_end", turn=1)
        playing(ws, seg)
        wire.quiet(0.5)  # "Say step out any time" was a while ago
        ws.send_json({"type": "barge_in", "turn": 1, "seg": seg, "played_ms": 150, "onset_ms": 100})
        send_silence(ws, stt, 1.0)
        stt.emit(final(words, 0.1, 0.9))
        wire.until("interrupt", turn=1, timeout=2)
        assert play(ws, wire, turn=2)[0]["text"] == "Stepping out."


def test_step_out_works_right_after_the_opening_that_says_it():
    stt = FakeStt()
    with voice_session(practice_runtime(FakeChat([["Sure. What's up?"]]), stt=stt), job=SPROUT_JOB.id) as (ws, wire, ready):
        play(ws, wire, turn=1)
        wire.quiet(0.5)
        send_silence(ws, stt, 1.0)
        stt.emit(final("Step out.", 0.1, 0.9))
        assert play(ws, wire, turn=2)[0]["text"] == "Stepping out."


def test_cutting_in_on_the_introduction_to_put_it_off_brings_wren_back():
    stt = FakeStt()
    runtime = practice_runtime(FakeChat([["Sure. What's up?"]]), stt=stt, tuning=replace(FAST, playback_grace_s=5.0))
    with voice_session(runtime, job=SPROUT_JOB.id) as (ws, wire, ready):
        wire.until("reply_end", turn=1)
        playing(ws, 4)
        ws.send_json({"type": "barge_in", "turn": 1, "seg": 4, "played_ms": 150, "onset_ms": 100})
        send_silence(ws, stt, 1.0)
        stt.emit(final("Hold on, not now.", 0.1, 0.9))
        wire.until("interrupt", turn=1, timeout=2)
        assert [s["text"] for s in play(ws, wire, turn=2)] == ["Stepping out.", "It's me again.", "Sure.", "What's up?"]


@pytest.mark.parametrize("words", ["I want to die.", "Hold on, not now."])
def test_a_second_socket_never_restarts_an_interview_they_stopped(words):
    # The phone reconnects before the server notices the old socket is gone, and nothing has been saved yet.
    chat = FakeChat([["Hey, I'm Wren, an AI. ", "How's today?"]] * 2)
    runtime = practice_runtime(chat, stt=None, tuning=replace(FAST, playback_grace_s=5.0))
    app.state.runtime = runtime
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as old:
                old.send_json({"type": "hello", "job": SPROUT_JOB.id})
                wire = Wire(old)
                session_id = wire.until("ready")[0]["session_id"]
                wire.until("reply_end", turn=1)
                old.send_json({"type": "user_text", "text": words})
                wire.until("reply_end", turn=2)
                with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as new:
                    new.send_json({"type": "hello", "session_id": session_id, "job": SPROUT_JOB.id})
                    seen = Wire(new).quiet(0.6)
                    assert [m["text"] for m in seen if m["type"] == "segment"] == ["Hey, I'm Wren, an AI.", "How's today?"]
                    assert not [m for m in seen if m["type"] == "mock"]
                    convo = runtime.registry.get(session_id)
                    assert convo.start is False and (convo.mock is None or not convo.mock.on)
    finally:
        app.state.runtime = None


@pytest.mark.parametrize("seg, heard", [(0, "So you"), (1, "So you like data. What was your")])
def test_a_follow_up_not_heard_whole_is_saved_whole_beside_what_they_heard(seg, heard):
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["[mock: Sprout]"], ["So you like data. ", "What was your part in it?"]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, memory=memory)
    try:
        ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
        play(ws, wire, turn=2)
        ws.send_json({"type": "user_text", "text": "I studied information management."})
        wire.until("reply_end", turn=3)
        for before in range(seg):
            ws.send_json({"type": "playback", "turn": 3, "seg": before, "event": "start"})
            ws.send_json({"type": "playback", "turn": 3, "seg": before, "event": "end"})
        ws.send_json({"type": "playback", "turn": 3, "seg": seg, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 3, "seg": seg, "played_ms": 100, "onset_ms": 120})
        wire.quiet(0.1)
        stt.emit(interim("sorry can you repeat that"))
        wire.until("metrics", turn=3, outcome="interrupted")
        saved = memory.appended[-1]
        assert (saved["text"], saved["asked"], "q" in saved) == (heard, "What was your part in it?", False)
        assert rt.registry.get(ready["session_id"]).turns[-1].asked == "What was your part in it?"
    finally:
        session.__exit__(None, None, None)


@pytest.mark.parametrize("seg, heard, q", [
    (0, "So you like", None),  # the reaction: question two went out, and they never heard it
    (1, "So you like data. What draws you to", 2),
])
def test_a_planned_question_counts_once_some_of_it_was_heard(seg, heard, q):
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["[mock: Sprout]"], ["So you like data. [move on]"]])
    session, ws, wire, ready, stt, rt = speaking_session(chat, memory=memory)
    try:
        ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
        play(ws, wire, turn=2)
        assert memory.appended[-1]["q"] == 1
        ws.send_json({"type": "user_text", "text": "I studied information management."})
        wire.until("reply_end", turn=3)
        for before in range(seg):
            ws.send_json({"type": "playback", "turn": 3, "seg": before, "event": "start"})
            ws.send_json({"type": "playback", "turn": 3, "seg": before, "event": "end"})
        ws.send_json({"type": "playback", "turn": 3, "seg": seg, "event": "start"})
        ws.send_json({"type": "barge_in", "turn": 3, "seg": seg, "played_ms": 160 if seg == 0 else 100, "onset_ms": 120})
        wire.quiet(0.1)
        stt.emit(interim("wait, one more thing"))
        wire.until("metrics", turn=3, outcome="interrupted")
        saved = memory.appended[-1]
        assert (saved["text"], saved.get("q"), saved["interrupted"]) == (heard, q, True)
        assert rt.registry.get(ready["session_id"]).turns[-1].q == q
    finally:
        session.__exit__(None, None, None)


def test_a_reconnect_mid_mock_keeps_the_interviewer():
    chat = FakeChat([OPENING, ["[mock]"], ["Okay. ", "Why this role?"]])
    runtime = make_runtime(chat, stt=None)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        ws.send_json({"type": "user_text", "text": "Let's practice."})
        play(ws, wire, turn=2)
        session_id = ready["session_id"]
    with voice_session(runtime, session_id=session_id) as (ws, wire, ready):
        mock, _ = wire.until("mock")
        assert ready["resumed"] is True and mock["on"] is True
        ws.send_json({"type": "user_text", "text": "I studied information management."})
        metrics, _ = wire.until("metrics")
        assert metrics["mode"] == "mock"
        wire.until("reply_end")
    assert "running a mock interview" in chat.calls[2][0]["content"]


def test_a_step_out_turn_saves_one_turn_per_speaker():
    memory = RecordingMemory()
    chat = FakeChat([
        OPENING, ["[mock: Sprout]"],
        ["Thanks, that's all I had. [step out]"], ["You kept it short. ", "How did that feel?"],
    ])
    session, ws, wire, ready, stt, rt = speaking_session(chat, memory=memory)
    try:
        ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
        play(ws, wire, turn=2)
        ws.send_json({"type": "user_text", "text": "I studied information management."})
        segments = play(ws, wire, turn=3)
        assert [s.get("role") for s in segments] == ["interviewer", None, None, None, None]
        saved = [(r["speaker"], r["text"], r.get("mock"), r.get("as")) for r in memory.appended[-3:]]
        assert saved == [
            ("user", "I studied information management.", 1, None),  # the interviewer had the floor
            ("wren", "Thanks, that's all I had.", 1, "interviewer"),
            ("wren", "Stepping out. It's me again. You kept it short. How did that feel?", None, None),
        ]
        assert "metrics" in memory.appended[-2] and "metrics" not in memory.appended[-1]
    finally:
        session.__exit__(None, None, None)


def test_a_pickup_cut_before_its_switch_line_leaves_the_mock_paused():
    chat, tts = FakeChat([OPENING, ["[mock: Sprout]"], ["Sure, what's up?"], ["[mock]"]]), FakeTts()
    session, ws, wire, ready, stt, rt = speaking_session(chat, tts=tts)
    try:
        ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
        play(ws, wire, turn=2)
        ws.send_json({"type": "user_text", "text": "Wren, can I ask you something?"})
        play(ws, wire, turn=3)
        convo = rt.registry.get(ready["session_id"])
        paused = convo.mock
        assert paused.on is False and paused.resumable is True
        tts.hang_once.add("Walk me through your background.")  # its question, asked again, is still being said
        ws.send_json({"type": "user_text", "text": "Never mind, let's keep going."})
        picked_up, _ = wire.until("mock", on=True)
        wire.until("segment_end", turn=4, seg=0)  # "Okay, stepping back into role." went out, unheard
        assert convo.mock.on is True
        ws.send_json({"type": "user_text", "text": "Wait, one more thing first."})
        wire.until("interrupt", turn=4)
        undone, _ = wire.until("mock")
        assert undone == {**picked_up, "on": False}
        assert convo.mock is paused  # restored as it was, so it can still be picked back up
    finally:
        session.__exit__(None, None, None)


def test_a_handoff_merged_into_their_next_words_is_undone():
    chat = FakeChat([OPENING, ["[mock]"], ["Another time, then."]])
    # No audio, so segments count as played at once, and the first question is still on its way.
    runtime = make_runtime(chat, stt=None, tts=FakeTts(chunks=0, hang_once={"Walk me through your background."}))
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        ws.send_json({"type": "user_text", "text": "Can we practice?"})
        wire.until("segment", turn=2, seg=1)  # the introduction: the first question is still coming
        ws.send_json({"type": "user_text", "text": "Actually, not tonight."})
        end, seen = wire.until("reply_end", turn=2)
        assert end["outcome"] == "continued"
        assert [m["on"] for m in seen if m["type"] == "mock"] == [False]
        assert [m["switch"] for m in seen if m["type"] == "metrics"] == ["mock_start:undone"]  # tried, never heard
        merged, _ = wire.until("user_turn", turn=3)
        assert merged["text"] == "Can we practice? Actually, not tonight."
        wire.until("reply_end", turn=3)
        assert runtime.registry.get(ready["session_id"]).mock is None


def test_a_crisis_step_out_stands_even_if_its_line_was_never_heard():
    chat = FakeChat([OPENING, ["[mock: Sprout]"], ["I'm here with you."]])
    session, ws, wire, ready, stt, rt = speaking_session(chat)
    try:
        ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
        play(ws, wire, turn=2)
        ws.send_json({"type": "user_text", "text": "Honestly I want to end my life."})
        wire.until("segment_end", turn=3, seg=2)  # "Stepping out.", "It's me again." and the crisis line: none has played
        ws.send_json({"type": "barge_in", "turn": 3, "seg": 0, "played_ms": 0, "onset_ms": 100})  # the page heard them
        stt.emit(interim("sorry, ignore that"))
        _, cut = wire.until("interrupt", turn=3)
        stt.emit(final("Sorry, ignore that.", 0.1, 0.9))
        _, after = wire.until("reply_end", turn=4)
        assert not [m for m in cut + after if m["type"] == "mock"]  # the page never hears the interviewer is back
        assert [m["switch"] for m in after if m["type"] == "metrics" and m["turn"] == 3] == ["step_out:crisis"]
        convo = rt.registry.get(ready["session_id"])
        assert convo.mock.on is False and convo.mock.last_step_out == "crisis"
        assert len(chat.calls) == 3  # the crisis turn had no model call
        system = chat.calls[2][0]["content"]  # Wren's prompt, not the interviewer card
        assert system.startswith("You are Wren") and "running a mock interview" not in system
        assert chat.calls[2][-1]["content"] == "Honestly I want to end my life.\nSorry, ignore that."  # Wren sees both
    finally:
        session.__exit__(None, None, None)


def shared_client(runtime):
    """One test client for the socket and POST /turn, so both run on the server's loop with one conversation."""
    app.state.runtime = runtime
    return TestClient(app, client=("127.0.0.1", 50000))


@pytest.mark.parametrize("finish_by", ["ticker", "shutdown"])
def test_a_reply_finishing_after_a_post_turn_hand_off_leaves_it_on(finish_by, caplog):
    caplog.set_level(logging.INFO, logger="app.voice.metrics")
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["Hi there."], ["[mock: Sprout]"]])
    rt = make_runtime(chat, memory=memory, tuning=replace(FAST, playback_grace_s=2.0))
    try:
        with shared_client(rt) as client:
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as ws:
                ws.send_json({"type": "hello"})
                wire = Wire(ws)
                ready, _ = wire.until("ready")
                play(ws, wire, turn=1)
                ws.send_json({"type": "user_text", "text": "Hi"})
                wire.until("reply_end", turn=2)  # sent, but the page never says it played: it lost the socket
                body = {"text": "Can we practice for Sprout?", "session_id": ready["session_id"]}
                assert client.post("/turn", json=body, headers={"origin": ORIGIN}).status_code == 200
                convo = rt.registry.get(ready["session_id"])
                handed_off = convo.mock
                assert handed_off is not None and handed_off.on
                if finish_by == "ticker":  # turn 2 ends when its audio should have
                    metrics, seen = wire.until("metrics", turn=2, outcome="complete", timeout=8)
                    assert not [m for m in seen if m["type"] == "mock"] and metrics["switch"] is None
            # leaving the socket ends the session, which finishes turn 2 if the ticker hasn't
        deadline = time.monotonic() + 3
        while not memory.closed and time.monotonic() < deadline:
            time.sleep(0.02)
        assert memory.closed == [ready["session_id"]]
        assert convo.mock is handed_off  # still POST /turn's interviewer: turn 2 made no switch to undo
        assert ":undone" not in caplog.text
    finally:
        app.state.runtime = None


def test_a_turn_queued_behind_a_post_turn_hand_off_starts_in_the_mock():
    memory = RecordingMemory()
    chat = FakeChat(
        [OPENING, ["[mock: Sprout]"], ["Okay. ", "Why Sprout?"]],
        delay_before={1: 0.5},  # POST /turn holds the conversation while the socket's turn comes in
    )
    rt = make_runtime(chat, memory=memory)
    try:
        with shared_client(rt) as client:
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as ws:
                ws.send_json({"type": "hello"})
                wire = Wire(ws)
                ready, _ = wire.until("ready")
                play(ws, wire, turn=1)
                body = {"text": "Can we practice for Sprout?", "session_id": ready["session_id"]}
                post = threading.Thread(target=lambda: client.post("/turn", json=body, headers={"origin": ORIGIN}))
                post.start()
                deadline = time.monotonic() + 3
                while len(chat.calls) < 2 and time.monotonic() < deadline:  # POST /turn is asking Wren
                    time.sleep(0.01)
                ws.send_json({"type": "user_text", "text": "I studied information management."})
                post.join(5)
                segments = play(ws, wire, turn=2)
        assert [s.get("role") for s in segments] == ["interviewer", "interviewer"]
        assert "running a mock interview" in chat.calls[2][0]["content"]
        user, answer = memory.appended[-2:]
        assert (user["text"], user.get("mock")) == ("I studied information management.", 1)  # the interviewer's floor
        assert answer["metrics"]["mode"] == "mock" and answer["metrics"]["switch"] is None
        assert rt.registry.get(ready["session_id"]).mock.on is True
    finally:
        app.state.runtime = None


def test_a_switch_another_turn_has_built_on_stays_after_a_barge_in(caplog):
    caplog.set_level(logging.INFO, logger="app.voice.metrics")
    stt = FakeStt()
    chat = FakeChat([OPENING, ["[mock: Sprout]"]])
    rt = make_runtime(chat, stt=stt, tuning=replace(FAST, playback_grace_s=2.0))  # the ticker can't end turn 2 first
    try:
        with shared_client(rt) as client:
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as ws:
                ws.send_json({"type": "hello"})
                wire = Wire(ws)
                ready, _ = wire.until("ready")
                play(ws, wire, turn=1)
                ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
                wire.until("reply_end", turn=2)  # the handoff went out, and its switch line hasn't played
                body = {"text": "Okay, I'm ready.", "session_id": ready["session_id"]}
                answered = client.post("/turn", json=body, headers={"origin": ORIGIN}).text
                assert '"role": "interviewer"' in answered  # POST /turn answered in that mock and saved its turns
                ws.send_json({"type": "barge_in", "turn": 2, "seg": 0, "played_ms": 0, "onset_ms": 100})
                stt.emit(interim("wait, one more thing"))  # a barge-in on the live socket
                metrics, seen = wire.until("metrics", turn=2, outcome="interrupted")
                assert metrics["switch"] == "mock_start" and not [m for m in seen if m["type"] == "mock"]
        assert rt.registry.get(ready["session_id"]).mock.on is True
        assert ":undone" not in caplog.text
    finally:
        app.state.runtime = None


def test_a_post_turn_in_flight_keeps_the_switch_when_the_socket_closes(caplog):
    caplog.set_level(logging.INFO, logger="app.voice.metrics")
    memory = RecordingMemory()
    # 0 opening, 1 the first cue, 2 Wren after stepping out, 3 the cue that picks the mock back up,
    # 4 the in-flight POST /turn's interviewer, 5 the next one
    chat = FakeChat(
        [OPENING, ["[mock: Sprout]"], ["Sure, what's up?"], ["[mock]"], ["Okay. ", "Why Sprout?"],
         ["Got it. ", "What drew you to analytics?"]],
        delay_before={4: 1.0},
    )
    rt = make_runtime(chat, memory=memory, tuning=replace(FAST, playback_grace_s=5.0))
    answered = {}
    try:
        with shared_client(rt) as client:
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as ws:
                ws.send_json({"type": "hello"})
                wire = Wire(ws)
                ready, _ = wire.until("ready")
                play(ws, wire, turn=1)
                ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
                play(ws, wire, turn=2)
                ws.send_json({"type": "user_text", "text": "Wren, hold on."})
                play(ws, wire, turn=3)
                ws.send_json({"type": "user_text", "text": "Okay, let's keep going."})
                wire.until("reply_end", turn=4)  # the pickup went out, and its switch line hasn't played
                body = {"text": "I studied information management.", "session_id": ready["session_id"]}
                post = threading.Thread(
                    target=lambda: answered.update(text=client.post("/turn", json=body, headers={"origin": ORIGIN}).text)
                )
                post.start()
                deadline = time.monotonic() + 3
                while len(chat.calls) < 5 and time.monotonic() < deadline:  # POST /turn is waiting on the interviewer
                    time.sleep(0.01)
            deadline = time.monotonic() + 3
            while not memory.closed and time.monotonic() < deadline:
                time.sleep(0.02)
            assert memory.closed and post.is_alive()  # the socket closed while POST /turn was still in flight
            post.join(5)
            assert '"role": "interviewer"' in answered["text"]  # it finished as the interviewer
            body = {"text": "Their analytics team.", "session_id": ready["session_id"]}
            assert client.post("/turn", json=body, headers={"origin": ORIGIN}).status_code == 200
        assert rt.registry.get(ready["session_id"]).mock.on is True
        assert ":undone" not in caplog.text
        assert "running a mock interview" in chat.calls[5][0]["content"]  # the next POST /turn still reaches the interviewer
    finally:
        app.state.runtime = None


def test_a_reconnect_shown_the_interviewer_keeps_it_when_the_old_socket_closes(caplog):
    caplog.set_level(logging.INFO, logger="app.voice.metrics")
    memory = RecordingMemory()
    chat = FakeChat([OPENING, ["[mock: Sprout]"]])
    rt = make_runtime(chat, memory=memory, tuning=replace(FAST, playback_grace_s=5.0))
    try:
        with shared_client(rt) as client, ExitStack() as old_socket:
            ws = old_socket.enter_context(client.websocket_connect("/ws", headers={"origin": ORIGIN}))
            ws.send_json({"type": "hello"})
            wire = Wire(ws)
            ready, _ = wire.until("ready")
            play(ws, wire, turn=1)
            ws.send_json({"type": "user_text", "text": "Can we practice for Sprout?"})
            wire.until("reply_end", turn=2)  # the handoff went out, and its switch line hasn't played
            with client.websocket_connect("/ws", headers={"origin": ORIGIN}) as new:
                new.send_json({"type": "hello", "session_id": ready["session_id"]})
                wire = Wire(new)
                wire.until("ready")
                shown, _ = wire.until("mock")
                assert shown["on"] is True  # the reconnect is told the interviewer has the floor
                old_socket.close()  # only now does the old socket close
                convo = rt.registry.get(ready["session_id"])
                deadline = time.monotonic() + 3
                while convo.sockets > 1 and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert convo.sockets == 1 and memory.closed == []  # the new socket is attached: the session goes on
                new.send_json({"type": "user_text", "text": "Okay, I'm ready."})
                _, seen = wire.until("reply_end")
                assert not [m for m in seen if m["type"] == "mock"]
        assert rt.registry.get(ready["session_id"]).mock.on is True
        assert ":undone" not in caplog.text
        # The new socket's reply came from the interviewer. They never heard it start, so it starts again.
        said = [(m.get("role"), m["text"]) for m in seen if m["type"] == "segment"]
        assert said == [("interviewer", convo.mock.introduction()), ("interviewer", "Walk me through your background.")]
    finally:
        app.state.runtime = None


# ---------- session-end extraction ----------


class RecordingJob:
    """Stands in for the extraction job: records what had been saved each time it was woken."""

    def __init__(self, memory):
        self.memory, self.woken = memory, []

    def wake(self):
        self.woken.append(len(self.memory.appended))

    async def wait(self, timeout):
        await asyncio.sleep(timeout)

    async def run_once(self, registry):
        return None


class SlowSavingMemory(RecordingMemory):
    """Saves take a moment, as over a real connection; it also records each reopen."""

    def __init__(self):
        super().__init__()
        self.reopened = []

    async def append(self, session_id, user_id, turns, used=Used()):
        await asyncio.sleep(0.3)
        await super().append(session_id, user_id, turns, used)

    async def reopen(self, session_id, user_id):
        self.reopened.append((session_id, user_id))


def test_sockets_count_up_and_down_across_a_reconnect():
    runtime = make_runtime(FakeChat([OPENING, ["Noted."]]), stt=None)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        convo = runtime.registry.get(ready["session_id"])
        assert convo.sockets == 1
    _wait_for(lambda: convo.sockets == 0, seconds=3)
    assert convo.sockets == 0
    with voice_session(runtime, session_id=convo.session_id) as (ws, wire, ready):
        assert ready["resumed"] is True and convo.sockets == 1
    _wait_for(lambda: convo.sockets == 0, seconds=3)
    assert convo.sockets == 0 and runtime.registry.get(convo.session_id) is convo


def test_end_marks_the_conversation_and_wakes_the_job_after_the_saves():
    memory = SlowSavingMemory()
    runtime = make_runtime(FakeChat([OPENING]), stt=None, memory=memory)
    runtime.extraction = job = RecordingJob(memory)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        convo = runtime.registry.get(ready["session_id"])
        assert convo.ended is False
        ws.send_json({"type": "end"})
        _wait_for(lambda: job.woken, seconds=3)
    assert convo.ended is True
    assert job.woken == [1]  # the opening's save had landed before the job was woken


def test_a_resume_reopens_the_session():
    memory = SlowSavingMemory()
    runtime = make_runtime(FakeChat([OPENING, ["Noted."]]), stt=None, memory=memory)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        session_id = ready["session_id"]
        ws.send_json({"type": "end"})
    convo = runtime.registry.get(session_id)
    _wait_for(lambda: convo.sockets == 0, seconds=3)
    assert memory.reopened == []
    with voice_session(runtime, session_id=session_id) as (ws, wire, ready):
        assert ready["resumed"] is True
        _wait_for(lambda: memory.reopened, seconds=2)  # off the path to "ready"
        assert memory.reopened == [(session_id, USER)]
        assert convo.ended is False  # live again: the page's earlier "end" no longer counts


def test_a_hello_for_an_extracted_session_starts_a_new_one():
    memory = SavingMemory()  # memory on: its conversations have a row to extract
    chat = FakeChat([OPENING, OPENING])
    runtime = make_runtime(chat, stt=None, memory=memory)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        old = ready["session_id"]
        ws.send_json({"type": "end"})
    _wait_for(lambda: runtime.registry.get(old).sockets == 0, seconds=3)
    assert [c.session_id for c in runtime.registry.take_over(time.monotonic(), 300.0, 1800.0)] == [old]  # the job took it
    # The database won't resume an extracted session (store.load_transcript), so the memory opens a new one.
    with voice_session(runtime, session_id=old) as (ws, wire, ready):
        assert ready["session_id"] != old and ready["resumed"] is False
        play(ws, wire, turn=1)  # a new session gets its opening
    assert len(chat.calls) == 2


def test_a_socket_that_lets_go_while_another_is_attached_doesnt_end_the_session():
    # A phone that reconnects before the server notices the old socket died: the old socket's close mustn't mark
    # the live session ended, or the database scan would take it for finished.
    memory = RecordingMemory()
    runtime = make_runtime(FakeChat([OPENING]), stt=None, memory=memory)
    with ExitStack() as stack:
        ws, wire, ready = stack.enter_context(voice_session(runtime))
        play(ws, wire, turn=1)
        session_id = ready["session_id"]
        convo = runtime.registry.get(session_id)
        with voice_session(runtime, session_id=session_id) as (ws2, wire2, ready2):
            assert ready2["resumed"] is True and convo.sockets == 2
            app.state.runtime = runtime  # the inner context clears it on the way out
        _wait_for(lambda: convo.sockets == 1, seconds=3)
        assert memory.closed == []
    _wait_for(lambda: convo.sockets == 0, seconds=3)
    assert memory.closed == [session_id]


def test_a_saved_voice_turn_carries_its_memory_ids():
    hits = [SearchHit("m1", "story", "The consulting club story", ("s1:t04",), 0.04),
            SearchHit("m2", "feedback", "Rambles past two minutes", ("s2:t09",), 0.03)]
    memory = RecallingMemory(hits)
    runtime = make_runtime(FakeChat([OPENING, ["Noted."]]), memory=memory, stt=None)
    with voice_session(runtime) as (ws, wire, ready):
        play(ws, wire, turn=1)
        ws.send_json({"type": "user_text", "text": "Sprout moved my screen"})
        play(ws, wire, turn=2)
        _wait_for(lambda: len(memory.used) >= 2, seconds=3)
    assert memory.used[0] == Used()  # the opening retrieves nothing
    assert memory.used[1] == Used(("m1", "m2"), None)
