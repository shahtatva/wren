import asyncio
from dataclasses import replace
from uuid import UUID

from app.conversation import Conversation, ConversationRegistry, HistoryTurn, Run, reply_runs
from app.mock import Mock, Target

USER = UUID("6f1c2c1e-3d1a-4a52-9a43-0b7f2a1f9e10")


def test_registry_returns_conversations_by_session_id():
    registry = ConversationRegistry()
    convo = Conversation(session_id="s1", user_id=USER, mode="checkin", tz="UTC")
    registry.put(convo)
    assert registry.get("s1") is convo
    assert registry.get("nope") is None


def convo_at(session_id: str, last_active: float, **fields) -> Conversation:
    return Conversation(session_id=session_id, user_id=USER, mode="checkin", tz="UTC", last_active=last_active, **fields)


def test_an_ended_conversation_with_no_socket_is_over_at_once():
    registry = ConversationRegistry()
    ended = convo_at("ended", 100.0, ended=True)
    registry.put(ended)
    assert registry.take_over(now=100.5, after_s=300.0, off_after_s=1800.0) == [ended]


def test_a_quiet_conversation_is_over_after_extract_after_s():
    registry = ConversationRegistry()
    quiet, recent = convo_at("quiet", 100.0), convo_at("recent", 350.0)
    registry.put(quiet)
    registry.put(recent)
    assert registry.take_over(now=399.0, after_s=300.0, off_after_s=1800.0) == []
    assert registry.take_over(now=400.0, after_s=300.0, off_after_s=1800.0) == [quiet]
    assert registry.get("recent") is recent


def test_a_conversation_with_a_socket_is_never_taken():
    registry = ConversationRegistry()
    attached = convo_at("attached", 0.0, ended=True, sockets=1)
    off = convo_at("off", 0.0, has_row=False, sockets=1)
    registry.put(attached)
    registry.put(off)
    assert registry.take_over(now=10_000.0, after_s=300.0, off_after_s=1800.0) == []
    assert registry.get("attached") is attached and registry.get("off") is off


def test_a_conversation_mid_turn_is_never_taken():
    registry = ConversationRegistry()
    busy = convo_at("busy", 0.0, ended=True)
    registry.put(busy)

    async def during_a_turn():
        async with busy.lock:
            return registry.take_over(now=10_000.0, after_s=300.0, off_after_s=1800.0)

    assert asyncio.run(during_a_turn()) == []
    assert registry.get("busy") is busy
    assert registry.take_over(now=10_000.0, after_s=300.0, off_after_s=1800.0) == [busy]


def test_a_memory_off_conversation_is_dropped_after_off_after_s_and_never_returned():
    # It has no row, so there's nothing to extract. It stays for a reconnect until it has been quiet a while.
    registry = ConversationRegistry()
    off = convo_at("off", 100.0, has_row=False, ended=True)
    registry.put(off)
    assert registry.take_over(now=500.0, after_s=300.0, off_after_s=1800.0) == []
    assert registry.get("off") is off
    assert registry.take_over(now=1900.0, after_s=300.0, off_after_s=1800.0) == []
    assert registry.get("off") is None


def test_taken_conversations_leave_the_registry():
    registry = ConversationRegistry()
    a, b = convo_at("a", 0.0, ended=True), convo_at("b", 0.0)
    registry.put(a)
    registry.put(b)
    assert registry.take_over(now=1000.0, after_s=300.0, off_after_s=1800.0) == [a, b]
    assert registry.get("a") is None and registry.get("b") is None
    assert registry.take_over(now=1000.0, after_s=300.0, off_after_s=1800.0) == []


def test_a_new_conversation_has_no_socket_and_isnt_ended():
    convo = convo_at("s1", 0.0)
    assert (convo.sockets, convo.ended) == (0, False)


def test_the_pages_job_starts_its_interview_only_the_first_time_its_named():
    convo = Conversation("s1", USER, "checkin", "UTC")
    convo.take_job(None)
    assert (convo.job, convo.start, convo.row_mode) == (None, False, "checkin")
    convo.take_job("j1")
    assert (convo.job, convo.start) == ("j1", True)
    assert (convo.mode, convo.row_mode) == ("checkin", "mock")  # the saved row is a mock. Its waits stay a check-in's
    convo.start = False  # they put it off, or a crisis came first, and nothing is saved yet
    convo.take_job("j1")
    assert (convo.job, convo.start) == ("j1", False)


def test_a_job_named_again_never_touches_an_interview_under_way():
    # POST /turn names it too, while the voice socket that handed off hasn't saved what they heard.
    convo = Conversation("s1", USER, "checkin", "UTC")
    convo.take_job("j1")
    convo.mock = mock = Mock(1, "Dana", "recruiter", Target("Sprout Social"))
    convo.take_job("j1")
    assert convo.mock is mock


def test_after_a_restart_the_session_still_knows_its_job_and_never_opens_again():
    convo = Conversation("s1", USER, "checkin", "UTC", turns=[HistoryTurn("s1:t01", "wren", "Hi, I'm Wren, an AI.")])
    convo.take_job("j1")
    assert (convo.job, convo.start) == ("j1", False)


def test_an_unheard_hand_off_goes_when_its_opening_is_said_again():
    mock = Mock(1, "Dana", "recruiter", Target("Sprout Social"))
    for start, turns, kept in ((True, [], False), (False, [], True), (True, [HistoryTurn("s1:t01", "wren", "Hi.")], True)):
        convo = Conversation("s1", USER, "checkin", "UTC", turns=turns, mock=mock, job="j1", start=start)
        convo.reopen()
        assert (convo.mock is mock) is kept


def test_history_turn_record_marks_interruptions_only_when_true():
    convo = Conversation(session_id="s1", user_id=USER, mode="checkin", tz="UTC")
    assert convo.add("user", "hi").record() == {"id": "s1:t01", "speaker": "user", "text": "hi"}
    assert convo.add("wren", "Hey th", interrupted=True).record() == {
        "id": "s1:t02", "speaker": "wren", "text": "Hey th", "interrupted": True,
    }


def test_records_carry_the_mock_and_the_role_only_when_set():
    convo = Conversation(session_id="s1", user_id=USER, mode="checkin", tz="UTC")
    assert convo.add("user", "Ready.", mock=1).record() == {"id": "s1:t01", "speaker": "user", "text": "Ready.", "mock": 1}
    assert convo.add("wren", "Why Sprout?", mock=1, in_role=True).record() == {
        "id": "s1:t02", "speaker": "wren", "text": "Why Sprout?", "mock": 1, "as": "interviewer",
    }
    assert convo.add("wren", "Stepping out.").record() == {"id": "s1:t03", "speaker": "wren", "text": "Stepping out."}
    assert convo.add("wren", "Why sales?", mock=1, in_role=True, q=2).record() == {
        "id": "s1:t04", "speaker": "wren", "text": "Why sales?", "mock": 1, "as": "interviewer", "q": 2,
    }
    assert convo.add("wren", "What was your", True, mock=1, in_role=True, asked="What was your part in it?").record() == {
        "id": "s1:t05", "speaker": "wren", "text": "What was your", "interrupted": True, "mock": 1, "as": "interviewer",
        "asked": "What was your part in it?",
    }


def test_the_turn_mode_is_mock_only_while_the_interviewer_has_the_floor():
    convo = Conversation(session_id="s1", user_id=USER, mode="checkin", tz="UTC")
    assert convo.turn_mode == "checkin"
    convo.mock = Mock(1, "Dana", "recruiter", Target("Sprout Social"))
    assert convo.turn_mode == "mock"
    convo.mock = replace(convo.mock, on=False)
    assert convo.turn_mode == "checkin"


def test_mock_ids_count_past_resumed_turns():
    turns = [HistoryTurn("s1:t01", "wren", "Why?", mock=2, in_role=True)]
    assert Conversation("s1", USER, "checkin", "UTC", turns=turns).next_mock_id() == 3
    assert Conversation("s2", USER, "checkin", "UTC").next_mock_id() == 1


def test_mock_ids_count_past_the_mock_in_progress_too():
    turns = [HistoryTurn("s1:t01", "wren", "Why?", mock=2, in_role=True)]
    convo = Conversation("s1", USER, "checkin", "UTC", turns=turns)
    convo.mock = Mock(4, "Dana", "recruiter", Target("Sprout Social"))  # started, no turns yet
    assert convo.next_mock_id() == 5
    convo.mock = Mock(1, "Dana", "recruiter", Target("Sprout Social"))
    assert convo.next_mock_id() == 3


def test_reply_runs_join_lines_by_speaker():
    parts = [Run("Sure.", None), Run("Okay, stepping into role.", None), Run("I'm Dana.", 1), Run("Why Sprout?", 1, 1)]
    assert reply_runs(parts) == [Run("Sure. Okay, stepping into role.", None), Run("I'm Dana. Why Sprout?", 1, 1)]
    # The question a run asked stays with it, whatever follows it.
    assert reply_runs([Run("Why Sprout?", 1, 2), Run("Take your time.", 1)]) == [Run("Why Sprout? Take your time.", 1, 2)]


def test_reply_runs_join_only_neighbors():
    parts = [Run("Why Sprout?", 1, 2), Run("Stepping out.", None), Run("Back.", 1)]
    assert reply_runs(parts) == parts
    assert reply_runs(iter([Run("One.", None), Run("Two.", None)])) == [Run("One. Two.", None)]
    assert reply_runs([]) == []


def test_quiet_counts_from_when_the_last_socket_let_go(monkeypatch):
    # Listening without a turn for ten minutes, then the phone locks: a reconnect within five minutes still resumes.
    from app import conversation

    registry = ConversationRegistry()
    convo = convo_at("s1", 100.0, sockets=1)
    registry.put(convo)
    monkeypatch.setattr(conversation.time, "monotonic", lambda: 700.0)
    convo.detach()
    assert convo.sockets == 0 and convo.last_active == 700.0
    assert registry.take_over(now=701.0, after_s=300.0, off_after_s=1800.0) == []
    assert registry.take_over(now=1000.0, after_s=300.0, off_after_s=1800.0) == [convo]
