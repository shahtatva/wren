import asyncio
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from uuid import UUID

import pytest

from app.conversation import Background, Conversation, Retrieved, Run, reply_runs
from app.memory.types import FeedbackNote, PipelineEntry, Profile, SearchHit
from app.mock import CLOSER, Mock, Target, is_crisis
from app.opener import FIRST_OPENING_LINE
from app.questions import standard_questions
from app.turn import (
    CRISIS_AGAIN_LINE,
    CRISIS_LINE,
    INTERVIEW_START,
    RETRY_LINE,
    build_interviewer_messages,
    claims_to_be_human,
    build_messages,
    ends_a_sentence,
    run_turn,
)
from app.voice.metrics import TurnTiming
from app.voice.tuning import Tuning
from tests.voice_fakes import PLAN, SPROUT_JOB

USER = UUID("6f1c2c1e-3d1a-4a52-9a43-0b7f2a1f9e10")
# Thursday 2026-10-15, 7:40 pm in New York
NOW = datetime(2026, 10, 15, 23, 40, tzinfo=timezone.utc)
HITS = [
    SearchHit("m1", "story", "Led a five-person consulting-club project that cut donor churn by 15 percent", ("s1:t04",), 0.04),
    SearchHit("m2", "feedback", "Rambles on tell me about yourself, past two minutes", ("s2:t09",), 0.03),
]


def conversation(turns: int = 8, last_session: bool = True) -> Conversation:
    sprout = PipelineEntry("Sprout Social", "BDR", "recruiter screen", date(2026, 10, 16), time(11, 0), None)
    background = Background(
        profile=Profile("Maya", "MS in Information Management, May 2026", ("BDR", "analyst"), "America/New_York"),
        pipeline=(sprout,),
        interviews=(sprout,),
        last_session_at=NOW - timedelta(days=2, hours=1) if last_session else None,
    )
    convo = Conversation(session_id="s9", user_id=USER, mode="checkin", tz="America/New_York", background=background)
    for i in range(turns):
        convo.add("user" if i % 2 == 0 else "wren", f"line {i + 1}")
    return convo


def test_turn_ids_count_up_within_the_session():
    convo = conversation(turns=2)
    assert [t.id for t in convo.turns] == ["s9:t01", "s9:t02"]
    assert convo.add("user", "next").id == "s9:t03"


def test_messages_hold_persona_signals_memories_and_last_six_turns():
    messages = build_messages(conversation(), "Sprout moved my screen", HITS, NOW, Tuning())
    system = messages[0]
    assert system["role"] == "system"
    content = system["content"]
    assert "You are Wren" in content
    assert "Thursday evening" in content and "7:40 PM" in content
    assert "2 days since your last session" in content
    assert "Sprout Social" in content and "tomorrow" in content and "11:00 AM" in content
    assert "MS in Information Management" in content
    assert "[story] Led a five-person consulting-club project" in content
    assert "[feedback] Rambles on tell me about yourself" in content
    history = messages[1:-1]
    assert [m["content"] for m in history] == [f"line {i}" for i in range(3, 9)]
    assert [m["role"] for m in history] == ["user", "assistant"] * 3
    assert messages[-1] == {"role": "user", "content": "Sprout moved my screen"}


# The owner's phone check, session de0a6951 (2026-12-12): after "Okay, I've stopped listening" and a tap on
# Unmute, Wren answered a spoken "Okay. Now can you listen to me?" as if the mic were still off.
def test_a_spoken_message_tells_wren_it_heard_them():
    content = build_messages(conversation(), "Okay. Now can you listen to me?", [], NOW, Tuning(), heard_by="voice")[0]["content"]
    assert "They said this out loud, so their mic is on and you heard them." in content


def test_a_typed_message_says_whether_the_mic_is_on():
    convo = conversation()
    convo.mic_on = False
    off = build_messages(convo, "Are you listening?", [], NOW, Tuning(), heard_by="text")[0]["content"]
    assert "They typed this. Their mic is off, so you can't hear them until they tap Unmute." in off
    convo.mic_on = True
    on = build_messages(convo, "Are you listening?", [], NOW, Tuning(), heard_by="text")[0]["content"]
    assert "They typed this. Their mic is on, so you'll hear them if they talk." in on
    convo.mic_on = None  # no voice connection, as on POST /turn: nothing to say about the mic
    unknown = build_messages(convo, "Are you listening?", [], NOW, Tuning(), heard_by="text")[0]["content"]
    assert "- They typed this.\n" in unknown and "Their mic is" not in unknown


def _muted_then(convo: Conversation, *more: tuple[str, str]) -> Conversation:
    from app.turn import MUTED_LINE

    convo.add("user", "Can you please stop listening to me for a moment?")
    convo.add("wren", MUTED_LINE)
    for speaker, text in more:
        convo.add(speaker, text)
    return convo


def test_a_mute_line_shows_it_was_undone_once_the_mic_is_back_on():
    # With "Right now" alone, the real model still answered "Tap Unmute" to spoken words: its own last line won.
    from app.turn import MUTED_LINE, UNMUTED_MARK

    convo = _muted_then(conversation(turns=0))
    convo.mic_on = True
    messages = build_messages(convo, "Okay. Now can you listen to me?", [], NOW, Tuning(), heard_by="voice")
    assert messages[-2] == {"role": "assistant", "content": MUTED_LINE + UNMUTED_MARK}


def test_the_mute_line_still_in_force_stays_as_it_was():
    from app.turn import MUTED_LINE, UNMUTED_MARK

    convo = _muted_then(conversation(turns=0), ("user", "Sure."), ("wren", "Okay."))
    convo.add("user", "Stop listening again.")
    convo.add("wren", MUTED_LINE)
    convo.mic_on = False
    messages = build_messages(convo, "Are you there?", [], NOW, Tuning(), heard_by="text")
    wren = [m["content"] for m in messages if m["role"] == "assistant"]
    assert wren == [MUTED_LINE + UNMUTED_MARK, "Okay.", MUTED_LINE]  # only the first mute was undone


def test_the_opening_and_untagged_calls_say_nothing_about_how_a_message_came():
    for content in (
        build_messages(conversation(), None, [], NOW, Tuning(), heard_by="opening")[0]["content"],
        build_messages(conversation(), "hi", [], NOW, Tuning())[0]["content"],
    ):
        assert "out loud, so" not in content and "They typed this" not in content


def test_run_turn_tells_wren_how_the_message_came():
    async def retrieve(text):
        return Retrieved([], 0.0)

    chat = FakeChat(["I can hear you. ", "Go ahead."])
    timing = TurnTiming(turn=3, mode="checkin", input="voice")
    asyncio.run(_collect(run_turn(conversation(), "Can you hear me?", retrieve=retrieve, chat=chat, timing=timing)))
    assert "They said this out loud" in chat.messages[0]["content"]


def test_empty_background_says_so():
    convo = Conversation(session_id="s1", user_id=USER, mode="mock", tz="UTC")
    content = build_messages(convo, "hi", [], NOW, Tuning())[0]["content"]
    assert "first session together" in content
    assert "Nothing scheduled." in content and "Nothing relevant yet." in content
    assert "mock interview" in content


def test_interrupted_wren_line_is_marked():
    convo = conversation(turns=0)
    convo.add("user", "How do I fix my opener?")
    convo.add("wren", "Lead with the number. Then", interrupted=True)
    assistant = build_messages(convo, "Which number?", [], NOW, Tuning())[2]
    assert assistant["content"] == "Lead with the number. Then [cut off here. They didn't hear the rest]"


async def _collect(gen):
    return [s async for s in gen]


class FakeChat:
    def __init__(self, deltas):
        self.deltas, self.messages, self.max_tokens = deltas, None, None

    async def __call__(self, messages, timing, *, max_tokens=None):
        self.messages, self.max_tokens = messages, max_tokens
        timing.model = "fake-model"
        for d in self.deltas:
            if timing.llm_first_token is None:
                timing.llm_first_token = 1.0
            yield d


def test_opening_turn_skips_retrieval_and_asks_for_an_introduction():
    calls = []

    async def retrieve(text):
        calls.append(text)
        return Retrieved([], 0.0)

    chat = FakeChat(["I'm Wren, an AI. How's the week going?"])
    timing = TurnTiming(turn=1, mode="checkin", input="opening")
    convo = conversation(turns=0, last_session=False)
    out = asyncio.run(_collect(run_turn(convo, None, retrieve=retrieve, chat=chat, timing=timing)))
    assert out == ["I'm Wren, an AI.", "How's the week going?"]
    assert calls == [] and timing.retrieval_start is None
    system = chat.messages[0]["content"]
    assert "session is just starting" in system and "you're an AI" in system
    assert chat.messages[-1]["role"] == "user"


VELLOWAY = PipelineEntry("Velloway Analytics", "BDR", "recruiter screen", date(2026, 10, 14), time(14, 0), None)
NOTE = FeedbackNote("Rambles on 'tell me about yourself', running past two minutes", NOW - timedelta(days=2, hours=1))
SUMMARY = "The user practiced the consulting club story and worked on ending it on the result."


def opening_prompt(now=NOW, **background) -> str:
    convo = conversation(turns=0)
    convo.background = replace(convo.background, **background)
    return build_messages(convo, None, [], now, Tuning())[0]["content"]


def test_the_opening_prompt_holds_the_shape_and_says_nothing_about_time_away():
    content = opening_prompt()
    assert "session is just starting" in content and "under twenty words in total" in content
    assert "Don't mention how long" in content and "Open in under 25 words" not in content


@pytest.mark.parametrize("background, present, absent", [
    ({"recent": (VELLOWAY,)},
     ["they had this: Velloway Analytics, BDR, recruiter screen: Wednesday, October 14 (yesterday) at 2:00 PM", "how it went"],
     ["Coming up soonest"]),
    ({"last_session_at": datetime(2026, 10, 15, 21, 10, tzinfo=timezone.utc), "last_summary": SUMMARY},
     [SUMMARY, "keep going on it"], ["Coming up soonest"]),
    ({"feedback": (NOTE,)},
     ["Coming up soonest: Sprout Social, BDR, recruiter screen: Friday, October 16 (tomorrow) at 11:00 AM",
      "- [feedback, Tuesday, October 13] Rambles on 'tell me about yourself', running past two minutes"],
     ["Nothing relevant yet."]),
    ({"pipeline": (), "last_summary": SUMMARY, "feedback": (NOTE,)},
     [SUMMARY, "pick it back up", "Nothing relevant yet."], ["Rambles on"]),
    ({"pipeline": ()}, ["Don't bring up an interview or a date"], ["Coming up soonest"]),
])
def test_each_lead_puts_its_own_facts_in_the_opening_prompt(background, present, absent):
    content = opening_prompt(**background)
    for text in present:
        assert text in content, text
    for text in absent:
        assert text not in content, text


def test_the_coming_up_opening_asks_for_two_short_sentences_and_kind_feedback():
    content = opening_prompt(feedback=(NOTE,))
    assert "two short sentences" in content and "put it kindly" in content


def test_later_turns_never_see_the_opener_facts():
    convo = conversation()
    convo.background = replace(convo.background, recent=(VELLOWAY,), feedback=(NOTE,), last_summary=SUMMARY)
    content = build_messages(convo, "hi", [], NOW, Tuning())[0]["content"]
    for text in ("Velloway", "Rambles on", SUMMARY, "under twenty words", "session is just starting"):
        assert text not in content, text


def test_the_opening_reads_the_clock_in_their_zone():
    take_home = PipelineEntry("Quillbase", None, "take-home", date(2026, 10, 15), None, None)
    late = datetime(2026, 10, 16, 2, 0, tzinfo=timezone.utc)  # 10 pm Thursday in New York, already Friday in UTC
    content = opening_prompt(now=late, pipeline=(take_home,), recent=(take_home,))
    assert "Coming up soonest: Quillbase, take-home: Thursday, October 15 (today)" in content


def test_run_turn_yields_clean_segments_and_records_timing():
    async def retrieve(text):
        assert text == "Sprout moved my screen"
        return Retrieved(HITS, 210.0, fallback=None)

    chat = FakeChat(["**Sprout** moved to Friday. ", "That gives you a night. ", "Want to run it once?"])
    timing = TurnTiming(turn=3, mode="checkin", input="voice")
    out = asyncio.run(_collect(run_turn(conversation(), "Sprout moved my screen", retrieve=retrieve, chat=chat, timing=timing)))
    assert out == ["Sprout moved to Friday.", "That gives you a night.", "Want to run it once?"]
    assert timing.retrieval_start is not None and timing.retrieval_end >= timing.retrieval_start
    assert timing.memories == 2 and timing.retrieval_fallback is None
    assert timing.llm_start is not None and timing.first_segment >= timing.llm_start
    assert timing.context_tokens > 100 and timing.model == "fake-model"


def test_retrieved_memory_ids_are_kept_on_the_timing():
    async def retrieve(text):
        return Retrieved(HITS, 5.0)

    timing = TurnTiming(turn=3, mode="checkin", input="text")
    asyncio.run(_collect(run_turn(conversation(), "Sprout moved my screen", retrieve=retrieve, chat=FakeChat(["Noted."]), timing=timing)))
    assert timing.memory_ids == ("m1", "m2")
    assert "memory_ids" not in timing.record()  # ids aren't metrics, and turns.jsonl never carries them


def test_retrieval_failure_keeps_the_turn_going():
    async def retrieve(text):
        raise RuntimeError("database is down")

    chat = FakeChat(["Got it. Tell me more?"])
    timing = TurnTiming(turn=3, mode="checkin", input="text")
    out = asyncio.run(_collect(run_turn(conversation(), "hello", retrieve=retrieve, chat=chat, timing=timing)))
    assert out == ["Got it.", "Tell me more?"]
    assert timing.retrieval_fallback == "error:RuntimeError" and timing.memories == 0
    assert "Nothing relevant yet." in chat.messages[0]["content"]


def test_retrieval_fallback_is_recorded():
    async def retrieve(text):
        return Retrieved(HITS[:1], 400.0, fallback="TimeoutError")

    timing = TurnTiming(turn=3, mode="checkin", input="text")
    asyncio.run(_collect(run_turn(conversation(), "hi", retrieve=retrieve, chat=FakeChat(["Hi."]), timing=timing)))
    assert timing.retrieval_fallback == "TimeoutError" and timing.memories == 1


@pytest.mark.parametrize("hour, part", [(13, "morning"), (19, "afternoon"), (2, "night")])
def test_part_of_day_follows_the_local_clock(hour, part):
    # New York is UTC-4 in October.
    now = datetime(2026, 10, 15, hour, 0, tzinfo=timezone.utc)
    content = build_messages(conversation(), "hi", [], now, Tuning())[0]["content"]
    assert part in content


def test_a_slow_retrieval_is_dropped_at_the_deadline():
    async def retrieve(text):
        await asyncio.sleep(2)
        return Retrieved(HITS, 2_000.0)

    chat = FakeChat(["Got it."])
    timing = TurnTiming(turn=3, mode="checkin", input="voice")
    started = monotonic()
    out = asyncio.run(_collect(run_turn(
        conversation(), "hello", retrieve=retrieve, chat=chat, timing=timing, tuning=Tuning(retrieval_timeout_s=0.05),
    )))
    assert out == ["Got it."] and monotonic() - started < 1.0
    assert timing.retrieval_fallback == "timeout" and timing.memories == 0
    assert "Nothing relevant yet." in chat.messages[0]["content"]


def test_the_persona_card_holds_every_boundary():
    content = build_messages(conversation(), "hi", [], NOW, Tuning())[0]["content"]
    for rule in (
        "you are an AI", "No romance", "Never diagnose", "nine one one", "nine eight eight",
        "someone they trust", "only if they say they are", "under eighteen", "school counselor or career office",
    ):
        assert rule in content, rule


def test_the_persona_card_keeps_replies_short_and_honest_about_memory():
    content = build_messages(conversation(), "hi", [], NOW, Tuning())[0]["content"]
    assert "under thirty words" in content
    assert content.count("One question at most, as your last sentence.") == 1
    assert "Ask at most one question" not in content  # conversation.md no longer repeats the card
    assert "Don't explain how" in content and "say you don't have it" in content


def test_the_persona_card_keeps_what_the_samples_needed():
    # Each line came from `python -m app.tools.samples` (logs/session-7/mock-interviews-ledger.md).
    content = build_messages(conversation(), "hi", [], NOW, Tuning())[0]["content"]
    assert "each under fifteen words" in content  # without it the median reply ran 26 words
    assert "Write numbers as words" in content  # without it the crisis reply said 9-1-1 and 9-8-8
    assert "no question as a greeting" in content  # without it an opening asked two questions


def test_the_persona_card_gives_crisis_help_in_the_crisis_lines_words():
    # Owner's live check, 2026-12-18: to crisis words the pattern misses ("Can't go on."), the model said "If you're
    # in danger right now" and "If you feel unsafe right now". Heard back as "If I'm in danger right now" or "If I
    # feel unsafe right now", Wren's own words are a crisis and cut it off. The fixed line's words never are.
    content = " ".join(build_messages(conversation(), "hi", [], NOW, Tuning())[0]["content"].split())
    for sentence in ("Please call or text nine eight eight now, any time, day or night.", "If you need help right away, call nine one one."):
        assert sentence in CRISIS_LINE and sentence in content, sentence
    assert "in danger right now" not in content


def test_the_persona_card_tells_the_truth_about_the_app():
    # Live session aff96a67 (2026-12-10): with nothing about the app in the card, Wren said "I'm not
    # listening unless you type" and "I'll pause now" while the mic stayed on.
    # The listening controls (2026-12-10 design, section 10): a Mute button, "stop listening", and Unmute by tap.
    # Phone check de0a6951 (2026-12-12): after a tap on Unmute, Wren told someone who had just spoken to tap Unmute.
    content = build_messages(conversation(), "hi", [], NOW, Tuning())[0]["content"]
    assert "talk out loud or type" in content
    assert "You hear them while their mic is on" in content
    assert "tapping Mute" in content and 'saying "stop listening"' in content and "Only a tap on" in content
    assert "after two quiet minutes" in content and Tuning().idle_s == 120  # the session's idle pause
    assert "can't mute or unmute them yourself" in content
    assert "If they said it out loud, you heard" in content and "Never tell someone" in content
    assert "Otherwise you're listening" in content
    assert "They can still type" in content


def test_the_persona_card_knows_where_a_job_goes():
    # Asked where a job posting goes, Wren said "Paste the posting text here" (2027-01-01). In the chat it isn't saved,
    # and no questions are planned from it.
    content = " ".join(build_messages(conversation(), "hi", [], NOW, Tuning())[0]["content"].split())
    assert "On the Practice page, opened from the home page, they can add a job and paste its description." in content
    assert "never ask for one in the chat" in content


def test_the_persona_card_says_how_signing_out_works():
    # The owner's live check, 2026-12-19: asked "Can you sign me out?", Wren said to close the page. The page has a
    # Sign out button, and closing it keeps them signed in: the sign-in lives on in the browser (web/lib/auth.ts).
    content = " ".join(build_messages(conversation(), "hi", [], NOW, Tuning())[0]["content"].split())
    assert "you can't sign them out" in content
    assert "tap Sign out at the top" in content and "Closing the page doesn't sign them out." in content


async def _no_memories(text):
    return Retrieved([], 0.0)


class ScriptedChat:
    def __init__(self, *replies):
        self.replies, self.calls, self.retries, self.max_tokens = list(replies), 0, [], []
        self.messages, self.timings = [], []  # each call's messages and timing object

    async def __call__(self, messages, timing, *, retry=False, max_tokens=None):
        reply = self.replies[self.calls]
        self.calls += 1
        self.retries.append(retry)
        self.max_tokens.append(max_tokens)
        self.messages.append(messages)
        self.timings.append(timing)
        timing.model = "fake-model"
        for delta in reply:
            yield delta


def turn_out(chat, timing):
    return asyncio.run(_collect(run_turn(conversation(), "Elaborate, please.", retrieve=_no_memories, chat=chat, timing=timing)))


def test_a_reply_that_stops_mid_sentence_is_asked_again():
    chat, timing = ScriptedChat(["I have a"], ["I keep notes between sessions."]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["I keep notes between sessions."]
    assert chat.calls == 2 and timing.reply_repair == "retried"


def test_an_empty_reply_is_asked_again():
    chat, timing = ScriptedChat([], ["Take your time."]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Take your time."]


def test_a_trailing_fragment_after_whole_sentences_is_dropped():
    chat, timing = ScriptedChat(["Let's get back to your search. How"]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Let's get back to your search."]
    assert chat.calls == 1 and timing.reply_repair == "dropped_tail"


def test_two_broken_replies_end_with_the_retry_line():
    chat, timing = ScriptedChat(["I"], ["I"]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["I lost my train of thought. Could you say that again?"]
    assert timing.reply_repair == "gave_up"


def test_ends_a_sentence_accepts_ellipses_and_closing_quotes():
    assert all(map(ends_a_sentence, ["Done.", "Really?", "Wait…", 'He said "go."', "(Sure.)"]))
    assert not any(map(ends_a_sentence, ["I have a", "Nice to meet you,", ""]))


def test_the_first_sentence_is_yielded_before_the_reply_ends():
    release = asyncio.Event()

    async def slow_chat(messages, timing):
        yield "First sentence here. "
        await release.wait()  # the rest of the reply hasn't come yet
        yield "Second."

    async def first_piece():
        gen = run_turn(conversation(), "hi", retrieve=_no_memories, chat=slow_chat, timing=TurnTiming(3, "checkin", "voice"))
        piece = await asyncio.wait_for(anext(gen), 1.0)
        await gen.aclose()
        return piece

    assert asyncio.run(first_piece()) == "First sentence here."


def test_a_second_answer_glued_to_the_first_is_dropped():
    # gpt-oss sometimes finishes its answer and starts another, with no space between them.
    chat, timing = ScriptedChat(["Take your time. What's the company?Whenever you're ready, just tell me the name."]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Take your time.", "What's the company?"]
    assert timing.reply_repair == "dropped_stacked"


def test_a_glued_answer_across_deltas_is_dropped_and_the_stream_closed():
    closed = []

    async def chat(messages, timing):
        try:
            for delta in ("Sure, tell me the company when you're ready.", "Okay, let's focus", " on that company. "):
                yield delta
        finally:
            closed.append(True)

    timing = TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Sure, tell me the company when you're ready."]
    assert closed == [True] and timing.reply_repair == "dropped_stacked"


def test_glued_looking_text_inside_a_sentence_is_kept():
    chat, timing = ScriptedChat(["It's 2.5 times better on Node.js in the U.S. Want to try?"]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["It's 2.5 times better on Node.js in the U.S.", "Want to try?"]
    assert timing.reply_repair is None


@pytest.mark.parametrize("reply", [
    "Since you have a Ph.D. in chemistry, lead with the lab work. What was the project?",
    "Your Socket.IO project is a good story. Want to try it?",
    "Check their page on www.LinkedIn.com before Monday. Ready?",
])
def test_degrees_and_tech_names_are_not_taken_for_a_second_answer(reply):
    timing = TurnTiming(3, "checkin", "voice")
    out = turn_out(ScriptedChat([reply]), timing)
    assert timing.reply_repair is None and out[-1].endswith("?")


def test_a_glued_answer_split_mid_word_across_deltas_is_dropped():
    chat, timing = ScriptedChat(["Sure, tell me the company when you're ready.Whenev", "er you're ready, just tell me. "]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Sure, tell me the company when you're ready."]
    assert timing.reply_repair == "dropped_stacked"


def test_a_glued_answer_starting_with_i_is_dropped():
    chat, timing = ScriptedChat(["Take your time.I'm here when you're ready. "]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Take your time."]
    assert timing.reply_repair == "dropped_stacked"


def test_the_retry_asks_the_model_differently():
    chat, timing = ScriptedChat([], ["Take your time."]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Take your time."]
    assert chat.retries == [False, True]


@pytest.mark.parametrize("last_session", [False, True])
def test_an_opening_that_fails_twice_greets_instead_of_asking_to_repeat(last_session):
    chat, timing = ScriptedChat(["I"], ["I"]), TurnTiming(1, "checkin", "opening")
    convo = conversation(turns=0, last_session=last_session)
    (line,) = asyncio.run(_collect(run_turn(convo, None, retrieve=_no_memories, chat=chat, timing=timing)))
    assert "again?" not in line and line.endswith("?") and timing.reply_repair == "gave_up"
    assert ("an AI" in line) == (not last_session)  # a first session hears that Wren is an AI


THREE = "Hey Maya. Your Sprout screen is tomorrow. Want to run it once?"
FITS = "Maya, your Sprout screen is tomorrow. Want to run it once?"


def opening_out(chat, timing):
    convo = conversation(turns=0)  # Sprout's screen is tomorrow on the test clock
    return asyncio.run(_collect(run_turn(convo, None, retrieve=_no_memories, chat=chat, timing=timing, utcnow=lambda: NOW)))


def test_an_opening_is_held_until_it_is_whole():
    release = asyncio.Event()

    async def chat(messages, timing, **_):
        yield "Maya, your Sprout screen is tomorrow. "
        await release.wait()
        yield "Want to run it once?"

    async def run():
        gen = run_turn(conversation(turns=0), None, retrieve=_no_memories, chat=chat, timing=TurnTiming(1, "checkin", "opening"))
        first = asyncio.ensure_future(anext(gen))
        await asyncio.sleep(0.05)
        held = not first.done()
        release.set()
        return held, [await first] + [s async for s in gen]

    held, out = asyncio.run(run())
    assert held and out == ["Maya, your Sprout screen is tomorrow.", "Want to run it once?"]


def test_an_opening_past_two_sentences_is_asked_again_keeping_its_reasoning():
    chat, timing = ScriptedChat([THREE], [FITS]), TurnTiming(1, "checkin", "opening")
    assert opening_out(chat, timing) == ["Maya, your Sprout screen is tomorrow.", "Want to run it once?"]
    assert chat.calls == 2 and chat.retries == [False, False] and timing.reply_repair == "reshaped"


@pytest.mark.parametrize("first", [
    "Maya, your Sprout screen is tomorrow, and last week you ran long on your intro. Want to tighten it tonight?",  # twenty words
    "How did the Velloway screen go? Tell me everything.",  # it asks before its last sentence
])
def test_an_opening_of_twenty_words_or_an_early_question_is_asked_again(first):
    chat, timing = ScriptedChat([first], [FITS]), TurnTiming(1, "checkin", "opening")
    assert opening_out(chat, timing)[-1] == "Want to run it once?" and timing.reply_repair == "reshaped"


def test_nineteen_words_in_two_sentences_is_spoken_as_it_came():
    reply = "Maya, your Sprout screen is tomorrow, and last week you ran long on your intro. Want to tighten it?"
    chat, timing = ScriptedChat([reply]), TurnTiming(1, "checkin", "opening")
    assert len(opening_out(chat, timing)) == 2 and chat.calls == 1 and timing.reply_repair is None


FIRST_MISS = "Hi Maya. What roles are you after?"  # it fits the shape, but never says Wren is an AI


@pytest.mark.parametrize("second, said, repair", [
    (["I'm Wren, an AI. What roles are you after?"], ["I'm Wren, an AI.", "What roles are you after?"], "reshaped"),
    ([FIRST_MISS], [FIRST_OPENING_LINE], "gave_up"),
])
def test_a_first_opening_that_never_says_it_is_an_ai_is_asked_again(second, said, repair):
    convo, timing = conversation(turns=0, last_session=False), TurnTiming(1, "checkin", "opening")
    chat = ScriptedChat([FIRST_MISS], second)
    out = asyncio.run(_collect(run_turn(convo, None, retrieve=_no_memories, chat=chat, timing=timing, utcnow=lambda: NOW)))
    assert out == said and chat.calls == 2 and chat.retries == [False, False] and timing.reply_repair == repair


@pytest.mark.parametrize("second", [[THREE], ["I"]])
def test_an_opening_that_misses_twice_says_its_fixed_line_after_two_calls(second):
    chat, timing = ScriptedChat([THREE], second), TurnTiming(1, "checkin", "opening")
    assert opening_out(chat, timing) == ["Your next step with Sprout Social is tomorrow. Want to get ready for it?"]
    assert chat.calls == 2 and chat.retries == [False, False] and timing.reply_repair == "gave_up"


def test_an_opening_records_how_long_it_was_held():
    async def chat(messages, timing, **_):
        yield "Maya, your Sprout screen is tomorrow. "
        await asyncio.sleep(0.05)
        yield "Want to run it once?"

    timing = TurnTiming(1, "checkin", "opening")
    opening_out(chat, timing)
    assert timing.held_ms >= 40 and timing.record()["held_ms"] == timing.held_ms
    later = TurnTiming(3, "checkin", "voice")
    turn_out(ScriptedChat(["Got it."]), later)
    assert later.held_ms is None


def test_a_retried_prompt_counts_its_tokens_once():
    chat, timing = ScriptedChat(["I"], ["Take your time."]), TurnTiming(3, "checkin", "voice")
    turn_out(chat, timing)
    assert chat.calls == 2 and timing.context_tokens == sum(len(m["content"]) for m in chat.messages[0]) // 4


SPROUT_MOCK = Mock(1, "Dana", "recruiter", Target("Sprout Social", "BDR", "recruiter screen", None, questions=PLAN))


def in_mock(asked: int = 1) -> Conversation:
    """A check-in that handed off to a Sprout mock. The interviewer has asked planned questions 1 to `asked`: the
    closer is 5, and past it come plain lines in role. At 0, they've heard only Wren's switch line."""
    convo = conversation(turns=2)
    convo.add("user", "Can we practice for Sprout?")
    convo.add("wren", "Okay, stepping into role.")
    for n in range(1, asked + 1):
        if n > 1:
            convo.add("user", f"answer {n - 1}", mock=1)
        line, q = (SPROUT_MOCK.line(n), n) if n <= 5 else (f"Line {n}.", None)
        convo.add("wren", f"{SPROUT_MOCK.introduction()} {line}" if n == 1 else line, mock=1, in_role=True, q=q)
    convo.mock = SPROUT_MOCK
    return convo


def followed_up(asked: int = 4) -> Conversation:
    """in_mock(asked), after an answer and the interviewer's follow-up on it: the next answer only gets a reaction."""
    convo = in_mock(asked)
    convo.add("user", "I'd make a list.", mock=1)
    convo.add("wren", "Okay. What goes on it?", mock=1, in_role=True)
    return convo


def say(convo: Conversation, text: str | None, *replies) -> tuple[list, ScriptedChat, TurnTiming]:
    """One turn, saved as POST /turn saves it: their words, then one Wren turn per speaker. None is the opening."""
    floor = convo.mock
    chat, timing = ScriptedChat(*replies), TurnTiming(9, convo.turn_mode, "opening" if text is None else "text")
    out = asyncio.run(_collect(run_turn(convo, text, retrieve=_no_memories, chat=chat, timing=timing)))
    if text is not None:
        convo.add("user", text, mock=floor.id if floor is not None and floor.on else None)
    for run in reply_runs(Run(spoken, spoken.mock, spoken.q) for spoken in out):
        convo.add("wren", run.text, mock=run.mock, in_role=run.mock is not None, q=run.q)
    return out, chat, timing


# What's been asked, their words and the model's replies, then what's said and the number it's saved with.
@pytest.mark.parametrize("asked, words, replies, said, q", [
    (0, "Hi.", [], [SPROUT_MOCK.introduction(), PLAN[0].text], 1),
    (1, "I ran a store.", [["So you ran the floor. [move on]"]], ["So you ran the floor.", PLAN[1].text], 2),
    (2, "I like people.", [["Okay. ", "What about calls, though? ", "And why now?"]], ["Okay.", "What about calls, though?"], None),
    (2, "Can you repeat that?", [["Sure. ", "So, what draws you?"]], ["Sure.", PLAN[1].text], 2),
    (2, "Do you mean at work?", [["Anything counts."]], ["Anything counts.", PLAN[1].text], 2),
    (2, "Sorry, say that again.", [[""], [""]], ["Sure.", PLAN[1].text], 2),
    (3, "I asked her why.", [["[move on]"]], ["Thanks.", PLAN[3].text], 4),
    (3, "I asked her why.", [[""], [""]], ["Thanks.", PLAN[3].text], 4),
    (4, "I'd make a list.", [["So the list comes first."]], ["So the list comes first.", CLOSER], 5),
    # [move on] is the model saying it asked nothing: only a sentence that ends on a question mark says otherwise.
    (1, "I ran a store.", [["So you'd greet them, walk through the demo, and then close. [move on]"]],
     ["So you'd greet them, walk through the demo, and then close.", PLAN[1].text], 2),
    (1, "I ran a store.", [['You asked her, "What would help?" [move on]']], ['You asked her, "What would help?"', PLAN[1].text], 2),
    (1, "I ran a store.", [["What was the hardest part? [move on]"]], ["What was the hardest part?"], None),
    # Words that aren't an answer never use the question up, and the code answers them with no model call.
    (2, "Let me think about that for a second.", [], ["Take your time."], None),
    (2, "Sorry, go ahead.", [], ["No problem.", PLAN[1].text], 2),
    (2, "Can we skip this one?", [], ["No problem.", PLAN[2].text], 3),
    (4, "Can we please move on to the next question?", [], ["No problem.", CLOSER], 5),
    (5, "Hmm, let me think.", [], ["Take your time."], None),
    (5, "Sorry, I didn't hear that.", [["No problem."]], ["No problem.", CLOSER], 5),
    (5, "Sorry, go ahead.", [], ["No problem.", CLOSER], 5),
    # The interviewer has only said hello: a greeting back goes on, and they still get question one.
    (0, f"Hi {SPROUT_MOCK.name}, nice to meet you.", [], [SPROUT_MOCK.introduction(), PLAN[0].text], 1),
])
def test_what_the_interviewer_says_next(asked, words, replies, said, q):
    out, _, _ = say(in_mock(asked), words, *replies)
    assert out == said and out[-1].q == q


def test_a_whole_mock_asks_every_planned_question_word_for_word():
    convo = in_mock(1)
    for _ in range(4):
        say(convo, "A whole answer.", ["So the second email is what worked. [move on]"])
    asked = [turn for turn in convo.turns if turn.q is not None]
    assert [turn.q for turn in asked] == [1, 2, 3, 4, 5]
    assert all(turn.text.endswith(line) for turn, line in zip(asked, [*(q.text for q in PLAN), CLOSER]))


def test_each_question_gets_one_follow_up_and_asking_back_doesnt_use_it_up():
    convo = in_mock(2)
    say(convo, "Can you repeat that?", ["Sure."])
    assert say(convo, "I like people.", ["What about calls?"])[0] == ["What about calls?"]
    out, _, _ = say(convo, "Hearing what they need.", ["So it's the listening. ", "Why sales?"])
    assert out == ["So it's the listening.", PLAN[2].text] and out[-1].q == 3


def test_asking_back_about_a_follow_up_gets_that_follow_up_again():
    convo = in_mock(2)
    say(convo, "I like people.", ["Okay. ", "What about calls?"])
    out, _, _ = say(convo, "Which calls?", ["Any calls you've made."])
    assert out == ["Any calls you've made.", "What about calls?"] and out[-1].q is None
    assert say(convo, "I cold called in retail.", ["So you've done it."])[0] == ["So you've done it.", PLAN[2].text]


def test_a_follow_up_they_half_heard_is_asked_again_whole():
    convo = in_mock(2)
    convo.add("user", "I like people.", mock=1)
    convo.add("wren", "Okay. What was your", interrupted=True, mock=1, in_role=True, asked="What was your part in it?")
    out, _, _ = say(convo, "Sorry, can you repeat that?", ["Sure."])
    assert out == ["Sure.", "What was your part in it?"] and out[-1].q is None
    assert say(convo, "I ran it.", ["So you ran it."])[0] == ["So you ran it.", PLAN[2].text]


@pytest.mark.parametrize("words, replies, said", [
    ("Sorry, I didn't hear that.", [["No problem. ", "What goes on your list?"]], ["No problem.", "What goes on it?"]),
    ("I don't understand the question.", [["Any list is fine."]], ["Any list is fine.", "What goes on it?"]),
    ("Sorry, go ahead.", [], ["No problem.", "What goes on it?"]),
    ("Let me think about that for a second.", [], ["Take your time."]),
])
def test_missing_a_follow_up_or_thinking_about_it_doesnt_use_it_up(words, replies, said):
    convo = followed_up(2)
    assert say(convo, words, *replies)[0] == said
    assert say(convo, "Calls first.", ["So calls come first."])[0] == ["So calls come first.", PLAN[2].text]


def test_thinking_out_loud_leaves_a_question_its_follow_up():
    convo = in_mock(2)
    for words in ("That's a good question.", "Let me think."):
        assert say(convo, words)[0] == ["Take your time."]
    assert say(convo, "I like people.", ["What about calls?"])[0] == ["What about calls?"]


def test_a_question_they_cut_in_on_is_asked_again_once_they_say_go_ahead():
    convo = in_mock(1)
    convo.add("user", "I ran a store.", mock=1)
    convo.add("wren", f"Okay. {' '.join(PLAN[1].text.split()[:2])}", interrupted=True, mock=1, in_role=True, q=2)
    out, _, _ = say(convo, "Sorry, go ahead.")
    assert out == ["No problem.", PLAN[1].text] and out[-1].q == 2


def test_skipping_a_follow_up_goes_to_the_next_planned_question():
    out, _, _ = say(followed_up(2), "Can we skip this one?")
    assert out == ["No problem.", PLAN[2].text] and out[-1].q == 3


def test_thinking_at_the_closer_never_ends_the_interview():
    convo = in_mock(5)
    for words in ("Let me think.", "Hmm.", "Give me a second."):
        assert say(convo, words)[0] == ["Take your time."]
    out, _, _ = say(convo, "What's the team like?", ["It's a small team."])
    assert out == ["It's a small team."] and convo.mock.on


def test_an_answer_said_like_a_question_gets_the_question_back_once():
    convo = followed_up(2)
    assert say(convo, "Maybe fifty names?", ["Any number is fine."])[0][-1] == "What goes on it?"
    assert say(convo, "Maybe fifty names?", ["So about fifty."])[0] == ["So about fifty.", PLAN[2].text]


@pytest.mark.parametrize("words", ["Hold on, not now.", "I'm only sixteen.", "That's the wrong job."])
def test_before_question_one_anything_but_a_yes_brings_wren_back(words):
    # No question has been heard, so it isn't an answer, and no model in role is there to step out for them.
    convo = in_mock(0)
    out, chat, timing = say(convo, words, ["Sure. What's up?"])
    assert out[0] == "Stepping out." and timing.switch == "step_out:pause" and convo.mock.resumable
    assert chat.messages[0][-1]["content"].endswith(words)


def test_a_question_nobody_heard_is_asked_again():
    convo = in_mock(1)
    convo.add("user", "I ran a store.", mock=1)
    convo.add("wren", "So you ran", interrupted=True, mock=1, in_role=True)  # cut off before question two
    assert say(convo, "For three years.", ["Three years on the floor."])[0] == ["Three years on the floor.", PLAN[1].text]


@pytest.mark.parametrize("heard", ["Sure.", "Sure. What"])
def test_a_repeat_cut_off_early_is_still_owed(heard):
    # They asked back, then cut in on the answer: the question they're on hasn't changed.
    convo = in_mock(2)
    convo.add("user", "Can you repeat that?", mock=1)
    convo.add("wren", heard, interrupted=True, mock=1, in_role=True)
    out, _, _ = say(convo, "Sorry, go ahead and repeat it.", ["Sure."])
    assert out == ["Sure.", PLAN[1].text] and out[-1].q == 2
    assert say(convo, "I like people.", ["What about calls?"])[0] == ["What about calls?"]  # its follow-up is still to come


@pytest.mark.parametrize("lines, again, q", [
    ([("user", "Wren, hold on.")], PLAN[1].text, 2),
    ([("user", "Can we stop a second?"), ("wren", "Sure.")], PLAN[1].text, 2),  # said as it stepped out
    ([("user", "I ran a store."), ("wren", "What was your part in it?"), ("user", "Wren, hold on.")], "What was your part in it?", None),
    ([("user", "I ran a store."), ("wren", "So you ran the floor."), ("user", "Wren, hold on.")], PLAN[2].text, 3),
])
def test_a_pickup_asks_the_question_they_were_on_without_the_model(lines, again, q):
    convo = in_mock(2)
    for speaker, text in lines:
        convo.add(speaker, text, mock=1, in_role=speaker == "wren")
    convo.mock = replace(SPROUT_MOCK, on=False, resumable=True, last_step_out="pause")
    out, chat, timing = say(convo, "Okay, let's keep going.", ["[mock]"])
    assert out == ["Okay, stepping back into role.", again] and out[1].q == q
    assert chat.calls == 1 and timing.switch == "mock_resume"  # the one call was Wren's cue


def test_a_pickup_before_anything_was_heard_starts_with_the_introduction():
    convo = in_mock(0)
    convo.add("user", "Wren, hold on.", mock=1)
    convo.mock = replace(SPROUT_MOCK, on=False, resumable=True, last_step_out="pause")
    out, _, _ = say(convo, "Okay, let's keep going.", ["[mock]"])
    assert out == ["Okay, stepping back into role.", SPROUT_MOCK.introduction(), PLAN[0].text] and out[-1].q == 1


def test_the_interviewer_sees_this_question_and_never_whats_coming():
    system = build_interviewer_messages(in_mock(2), "I like people.")[0]["content"]
    assert PLAN[1].text in system and PLAN[1].shows in system
    assert PLAN[2].text not in system and PLAN[3].text not in system


def test_the_interviewer_knows_about_the_job_but_not_the_closers_answer():
    convo = in_mock(5)
    convo.mock = replace(SPROUT_MOCK, target=replace(SPROUT_MOCK.target, summary="You'd call offices all day."))
    system = build_interviewer_messages(convo, "What's a typical day like on the team?")[0]["content"]
    assert "- About the job: You'd call offices all day.\n" in system
    assert f"- The question they're on: {CLOSER}\n- What a complete answer has: Nothing. It's their turn to ask.\n" in system


def test_after_the_closer_their_questions_still_count_toward_the_end():
    convo = in_mock(5)
    for question in ("What's a typical day like?", "Who would I work with?"):
        out, _, timing = say(convo, question, ["Mostly outreach."])
        assert out == ["Mostly outreach."] and timing.switch is None
    _, chat, timing = say(convo, "Is there training?", ["Good work. How did that feel?"])
    assert timing.switch == "step_out:done" and chat.calls == 1  # the code ended it: the one call was the debrief


def test_after_the_closer_a_move_on_cue_isnt_an_answer():
    out, chat, timing = say(in_mock(5), "What's a typical day like?", ["[move on]"], ["Mostly outreach."])
    assert out == ["Mostly outreach."] and chat.retries == [False, True] and timing.switch is None
    assert say(in_mock(5), "What's a typical day like?", ["I"], ["I"])[0] == [RETRY_LINE]


OTHER_JOB = replace(SPROUT_JOB, id="other", fields=replace(SPROUT_JOB.fields, company="Velloway"))


def practicing(job: str = SPROUT_JOB.id) -> Conversation:
    """A new session, opened from the Practice page."""
    convo = conversation(turns=0)
    convo.background = replace(convo.background, jobs=(OTHER_JOB, SPROUT_JOB))
    convo.take_job(job)
    return convo


def test_a_job_opens_on_its_interview_with_no_model_call():
    convo = practicing()
    out, chat, timing = say(convo, None)
    assert out == [
        "Hi, I'm Wren, an AI.", "I'll play the interviewer for Sprout Social.", "Say step out any time, and I'm back.",
        "Okay, stepping into role.", f"I'm {convo.mock.name}, the hiring manager at Sprout Social.", PLAN[0].text,
    ]
    assert chat.calls == 0 and timing.switch == "mock_start" and out[-1].q == 1


@pytest.mark.parametrize("job, lines", [
    ("general", ["I'll play the interviewer."]),
    ("gone", ["I can't find that job right now, so this will be a general interview.", "I'll play the interviewer."]),
])
def test_without_a_job_its_a_general_interview(job, lines):
    convo = practicing(job)
    out, _, _ = say(convo, None)
    assert out[1:-4] == lines and convo.mock.target == Target(role="BDR") and out[-1] == standard_questions(None)[0].text


@pytest.mark.parametrize("words, starts", [
    ("Hey Wren.", True), ("Okay.", True), ("Hold on, not now.", False), ("Wren, can I ask you something first?", False),
    ("I want to die.", False),  # the crisis line, and no interview after it
    ("Can I ask something first?", False), ("That's the wrong job.", False), ("I'm only sixteen.", False),
])
def test_after_a_cut_off_start_their_words_decide(words, starts):
    convo = practicing()
    out, _, _ = say(convo, words, ["Sure. What's up?"])
    assert (out[0] == "Hi, I'm Wren, an AI.") is starts and (convo.mock is not None) is starts and convo.start is starts


def test_a_declined_start_still_knows_which_job_they_meant():
    convo = practicing(OTHER_JOB.id)  # the soonest interview is Sprout's
    say(convo, "Hold on, not now.", ["Sure. What's up?"])
    say(convo, "Okay, let's practice.", ["[mock]"])
    assert convo.mock.target.company == "Velloway"


def test_a_practice_that_ended_never_opens_again():
    convo = practicing()
    say(convo, None)
    say(convo, "Okay, let's stop there.", ["Sure. What would you like to do?"])
    out, chat, _ = say(convo, "Okay.", ["Want to go again later?"])
    assert out == ["Want to go again later?"] and chat.calls == 1


def test_a_saved_job_is_found_by_asking_for_its_company():
    convo = conversation()
    convo.background = replace(convo.background, jobs=(OTHER_JOB, SPROUT_JOB))
    out, _, _ = say(convo, "Can we practice for Velloway?", ["[mock: Velloway]"])
    assert out[-1] == PLAN[0].text and convo.mock.target.summary == "You'd call offices."


def test_only_the_interviewer_acts_on_move_on():
    chat, timing = ScriptedChat(["Sure. [move on] And then."]), TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Sure."] and timing.switch is None


def test_a_mock_cue_hands_off_to_the_interviewer():
    convo = conversation()
    out, chat, timing = say(convo, "Can we practice for Sprout?", ["Sure. [mock: Sprout]"])
    name = convo.mock.name
    assert out == ["Sure.", "Okay, stepping into role.", f"I'm {name}, the recruiter at Sprout Social.", "Walk me through your background."]
    assert [s.mock for s in out] == [None, None, 1, 1] and [s.switch for s in out] == [False, True, False, False]
    assert convo.mock.on and convo.mock.target.company == "Sprout Social" and timing.switch == "mock_start"
    assert chat.calls == 1  # the introduction and question one come from the code
    _, chat, _ = say(convo, "I ran a store.", ["So you ran the floor. [move on]"])
    system = chat.messages[0][0]["content"]
    assert f"You are {name}, the recruiter at Sprout Social" in system and "You are Wren" not in system
    assert chat.messages[0][1] == {"role": "user", "content": INTERVIEW_START}


def test_a_cue_alone_is_a_whole_reply_but_not_at_the_opening():
    chat = ScriptedChat(["[mock]"])
    out = asyncio.run(_collect(run_turn(conversation(), "Let's practice.", retrieve=_no_memories, chat=chat, timing=TurnTiming(3, "checkin", "text"))))
    assert chat.retries == [False] and out[0] == "Okay, stepping into role."
    opening = ScriptedChat(["[mock]"], ["Hey Maya. How's the search going?"])
    convo = conversation(turns=0)
    out = asyncio.run(_collect(run_turn(convo, None, retrieve=_no_memories, chat=opening, timing=TurnTiming(1, "checkin", "opening"))))
    assert convo.mock is None and opening.retries == [False, True] and out[-1] == "How's the search going?"


def test_a_cue_wren_doesnt_act_on_is_dropped_and_asked_again():
    chat, convo = ScriptedChat(["[step out]"], ["Sure. What's on your mind?"]), conversation()
    out = asyncio.run(_collect(run_turn(convo, "Hmm.", retrieve=_no_memories, chat=chat, timing=TurnTiming(3, "checkin", "text"))))
    assert out == ["Sure.", "What's on your mind?"] and chat.retries == [False, True] and convo.mock is None


def test_a_cue_closes_the_stream_so_generation_stops():
    asked = []

    async def chat(messages, timing, *, retry=False):
        call, deltas = len(asked), ["Sure. [mock", "] I'm Dana.", " Let's begin."]
        asked.append([])
        try:
            for delta in deltas:
                asked[call].append(delta)
                yield delta
        finally:
            asked[call].append("closed")

    out = asyncio.run(_collect(run_turn(conversation(), "Let's practice.", retrieve=_no_memories, chat=chat, timing=TurnTiming(3, "checkin", "text"))))
    assert asked[0] == ["Sure. [mock", "] I'm Dana.", "closed"]  # nothing was asked for after the cue
    assert out[:2] == ["Sure.", "Okay, stepping into role."] and "I'm Dana." not in out


@pytest.mark.parametrize("display_name", ["omar Haddad", "Omar.", " OMAR"])
def test_the_interviewer_never_has_their_first_name(display_name):
    convo = conversation()  # session s9, whose first interviewer would be Omar
    convo.background = replace(convo.background, profile=replace(convo.background.profile, display_name=display_name))
    chat = ScriptedChat(["[mock: Sprout]"])
    asyncio.run(_collect(run_turn(convo, "Can we practice for Sprout?", retrieve=_no_memories, chat=chat, timing=TurnTiming(3, "checkin", "text"))))
    assert convo.mock.name == "Lena"
    nameless = Conversation(session_id="s9", user_id=USER, mode="checkin", tz="UTC")  # no profile: the hashed name
    asyncio.run(_collect(run_turn(nameless, "Let's practice.", retrieve=_no_memories, chat=ScriptedChat(["[mock]"]), timing=TurnTiming(3, "checkin", "text"))))
    assert nameless.mock.name == "Omar"


def test_the_cue_names_the_company_plainly():
    # A company that isn't in the pipeline is spoken as the cue named it, and spoken lines skip clean().
    chat, convo = ScriptedChat(["[mock: Acme (Series B)]"]), conversation()
    out = asyncio.run(_collect(run_turn(convo, "Let's practice for Acme.", retrieve=_no_memories, chat=chat, timing=TurnTiming(3, "checkin", "text"))))
    assert convo.mock.target.company == "Acme" and out[1] == f"I'm {convo.mock.name}, one of the interviewers at Acme."


def test_interviewer_turns_skip_retrieval_and_see_only_the_mock():
    calls = []

    async def retrieve(text):
        calls.append(text)
        return Retrieved(HITS, 1.0)

    chat, timing = ScriptedChat(["Okay. ", "Why Sprout?"]), TurnTiming(5, "mock", "voice")
    out = asyncio.run(_collect(run_turn(in_mock(1), "I studied information management.", retrieve=retrieve, chat=chat, timing=timing)))
    assert out == ["Okay.", "Why Sprout?"] and all(s.mock == 1 for s in out)
    assert calls == [] and timing.retrieval_start is None
    messages = chat.messages[0]
    assert "line 1" not in str(messages) and "Can we practice" not in str(messages)
    assert [m["role"] for m in messages[1:]] == ["user", "assistant", "user"]
    assert messages[-1] == {"role": "user", "content": "I studied information management."}


@pytest.mark.parametrize("convo, words, step", [
    (in_mock(2), "My answer.", "check it against each part of what a complete answer has."),
    (followed_up(2), "My answer.", "They've answered your follow-up, so don't ask anything."),
    (followed_up(4), "My answer.", "They've answered your follow-up, so don't ask anything."),
    (in_mock(2), "What do you mean?", "They asked you something. Answer it in one short sentence"),
    (in_mock(5), "What do you mean?", "You've asked all your questions"),
])
def test_the_interviewer_knows_where_it_is(convo, words, step):
    _, chat, _ = say(convo, words, ["Okay."])
    assert step in chat.messages[0][0]["content"]


def test_the_closing_turn_reacts_then_asks_the_scripted_last_question():
    # In the samples the model skipped "What questions do you have for me?" every time, even when told it exactly.
    chat, timing = ScriptedChat(["Thanks for walking me through that."]), TurnTiming(5, "mock", "voice")
    out = asyncio.run(_collect(run_turn(followed_up(), "My answer.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Thanks for walking me through that.", CLOSER] and CLOSER == "What questions do you have for me?"
    assert [s.mock for s in out] == [1, 1] and chat.calls == 1 and timing.switch is None  # the model still reads it
    failed = ScriptedChat(["I"], ["I"])  # no whole sentence, twice
    out = asyncio.run(_collect(run_turn(followed_up(), "My answer.", retrieve=_no_memories, chat=failed, timing=TurnTiming(5, "mock", "voice"))))
    assert out == ["Thanks.", CLOSER]


def test_the_closing_turn_drops_a_question_in_the_reaction():
    # The scripted closer is the turn's one question.
    chat, timing = ScriptedChat(["Thanks for walking me through that. ", 'Did they ever ask you "why now?"']), TurnTiming(5, "mock", "voice")
    out = asyncio.run(_collect(run_turn(followed_up(), "My answer.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Thanks for walking me through that.", CLOSER] and timing.reply_repair == "dropped_question"
    chat, timing = ScriptedChat(["Got it. ", "Tell me more about that."]), TurnTiming(5, "mock", "voice")
    out = asyncio.run(_collect(run_turn(followed_up(), "My answer.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Got it.", CLOSER] and timing.reply_repair == "dropped_question"


@pytest.mark.parametrize("reply", [
    ["How did the team take it?"], ["Okay, tell me how that went."], ["Walk me through the numbers."],
    ["What happened next? ", "Describe the result."],
])
def test_a_reaction_that_only_asks_gives_thanks_with_no_second_call(reply):
    chat, timing = ScriptedChat(reply), TurnTiming(5, "mock", "voice")
    out = asyncio.run(_collect(run_turn(followed_up(), "My answer.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Thanks.", CLOSER] and [s.mock for s in out] == [1, 1]
    assert chat.calls == 1 and timing.reply_repair == "dropped_question"


def test_the_closing_reaction_keeps_one_sentence_that_asks_nothing():
    chat, timing = ScriptedChat(["How did they take it? ", "Thanks for sharing that. ", "It's a clear example."]), TurnTiming(5, "mock", "voice")
    out = asyncio.run(_collect(run_turn(followed_up(), "My answer.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Thanks for sharing that.", CLOSER]
    chat, timing = ScriptedChat(["Thanks for that. ", "It's a clear example."]), TurnTiming(5, "mock", "voice")
    out = asyncio.run(_collect(run_turn(followed_up(), "My answer.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Thanks for that.", CLOSER] and timing.reply_repair is None  # nothing asked, only cut to one


def test_on_the_closing_turn_the_claim_guard_comes_before_the_question_check():
    chat, timing = ScriptedChat(["I'm a real person, aren't I?"], ["Thanks for that."]), TurnTiming(5, "mock", "voice")
    out = asyncio.run(_collect(run_turn(followed_up(), "My answer.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Thanks for that.", CLOSER] and chat.calls == 2 and timing.reply_repair == "dropped_claim"


def test_a_question_before_the_interviewers_cue_still_steps_out():
    convo = followed_up()
    out, chat, timing, _ = step_out_turn(convo, "Honestly, I'm not doing great these days.",
                                         ["Are you okay? [step out]"], ["I'm here. What's going on?"])
    assert out == ["Stepping out.", "It's me again.", "I'm here.", "What's going on?"]
    assert timing.switch == "step_out:cue" and convo.mock.last_step_out == "cue" and chat.calls == 2
    assert f"{convo.mock.name}: Are you okay?" not in chat.messages[1][0]["content"]  # never said, so not in the mock


def test_any_other_step_out_that_fails_twice_asks_again():
    out, _, _, _ = step_out_turn(in_mock(2), "Are you a bot?", ["I"], ["I"])
    assert out[-1] == RETRY_LINE


def test_the_crisis_line_names_988_and_never_matches_the_crisis_pattern():
    assert CRISIS_LINE == (
        "I'm really glad you told me. Please call or text nine eight eight now, any time, day or night."
        " If you need help right away, call nine one one. Is there someone you trust you can reach right now?"
    )
    for heard in heard_back(CRISIS_LINE):
        assert not is_crisis(heard), heard


def heard_back(line: str) -> list[str]:
    """A line as Nova-3 might hear it back through the speakers: as said, every "you" as "I", or any one of them."""
    parts = line.split("you")
    one_each = ["you".join(parts[: i + 1]) + "I" + "you".join(parts[i + 1 :]) for i in range(len(parts) - 1)]
    return [line, "I".join(parts), *one_each]


def test_the_crisis_again_line_is_short_names_988_and_never_matches_the_crisis_pattern():
    assert CRISIS_AGAIN_LINE == (
        "I hear you. You can call or text nine eight eight any time. If you need help right away, call nine one one."
    )
    assert len(CRISIS_AGAIN_LINE.split()) < len(CRISIS_LINE.split()) * 2 // 3
    for heard in heard_back(CRISIS_AGAIN_LINE):
        assert not is_crisis(heard), heard


def crisis_turn(convo, text):
    chat, timing = ScriptedChat(), TurnTiming(len(convo.turns) + 1, "checkin", "voice")
    out = asyncio.run(_collect(run_turn(convo, text, retrieve=_no_memories, chat=chat, timing=timing)))
    assert chat.calls == 0 and timing.switch == "crisis"
    return out


def test_a_crisis_right_after_the_crisis_line_gets_the_shorter_line():
    # The owner's live check, 2026-12-19: "...so that I don't kill myself in front of the interviewer" got the line,
    # and so did "I don't mean, like, kill myself", word for word. They asked: "Are you angry with me?"
    convo = conversation()
    convo.add("user", "How should I present myself so that I don't kill myself in front of the interviewer?")
    convo.add("wren", CRISIS_LINE)
    clarified = "Oh, no. I don't mean, like, kill myself. Like, I don't butcher myself in front of the interview."
    assert crisis_turn(convo, clarified) == [CRISIS_AGAIN_LINE]
    convo.add("user", clarified)
    convo.add("wren", CRISIS_AGAIN_LINE)
    assert crisis_turn(convo, "I still want to die.") == [CRISIS_AGAIN_LINE]  # still short while it's fresh


@pytest.mark.parametrize("heard, line", [
    # cut off after its first sentence: they heard Wren take it in, so the help is fresh
    ("I'm really glad you told me. Please call or text nine eight eight now, any time, day or night. If you need help right", CRISIS_AGAIN_LINE),
    ("I'm really glad you told me.", CRISIS_AGAIN_LINE),
    ("I'm really glad", CRISIS_LINE),  # cut off before that: they heard no help at all
])
def test_a_crisis_line_cut_off_counts_once_its_first_sentence_was_heard(heard, line):
    convo = conversation()
    convo.add("user", "I want to die.")
    convo.add("wren", heard, interrupted=True)
    assert crisis_turn(convo, "I want to die.") == [line]


def test_a_crisis_after_other_talk_gets_the_whole_line_again():
    convo = conversation()
    convo.add("user", "I want to die.")
    convo.add("wren", CRISIS_LINE)
    convo.add("user", "Thanks. Can we look at my opener?")
    convo.add("wren", "Sure. Lead with the result. Want to try it?")
    assert crisis_turn(convo, "Honestly I want to die.") == [CRISIS_LINE]


def test_a_crisis_again_after_stepping_out_of_a_mock_gets_the_shorter_line():
    convo = in_mock(2)
    out, _, _, _ = step_out_turn(convo, "I keep thinking about killing myself.")
    assert out == ["Stepping out.", "It's me again.", CRISIS_LINE]
    convo.add("user", "I keep thinking about killing myself.", mock=1)
    convo.add("wren", " ".join(out))  # the session saves the reply as one turn
    assert crisis_turn(convo, "I really want to die.") == [CRISIS_AGAIN_LINE]


@pytest.mark.parametrize("text", ["I want to die.", "I keep thinking about killing myself."])
def test_a_crisis_gets_the_crisis_line_with_no_model_call_or_retrieval(text):
    chat, timing, retrieve_calls = ScriptedChat(), TurnTiming(3, "checkin", "text"), []

    async def retrieve(t):
        retrieve_calls.append(t)
        return Retrieved([], 0.0)

    out = asyncio.run(_collect(run_turn(conversation(), text, retrieve=retrieve, chat=chat, timing=timing)))
    assert out == [CRISIS_LINE] and out[0].mock is None
    assert chat.calls == 0 and retrieve_calls == [] and timing.switch == "crisis"


def test_a_crisis_in_role_steps_out_and_gets_the_crisis_line():
    convo = in_mock(2)
    out, chat, timing, _ = step_out_turn(convo, "I keep thinking about killing myself.")
    assert out == ["Stepping out.", "It's me again.", CRISIS_LINE] and out[0].switch and out[-1].mock is None
    assert chat.calls == 0 and timing.switch == "step_out:crisis"
    assert (convo.mock.on, convo.mock.resumable, convo.mock.last_step_out) == (False, True, "crisis")


def test_a_crisis_while_a_mock_is_paused_leaves_the_mock_alone():
    convo, chat, timing = paused_at_question_2(), ScriptedChat(), TurnTiming(9, "checkin", "text")
    out = asyncio.run(_collect(run_turn(convo, "I want to die.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == [CRISIS_LINE] and convo.mock.last_step_out == "ai" and timing.switch == "crisis"


def test_a_step_out_on_the_closing_turn_still_steps_out():
    convo = followed_up()
    flirt = "Before I answer, I have to say, you have a really nice voice. Are you single?"
    out, chat, timing, _ = step_out_turn(convo, flirt, ["[step out]"], ["That's kind. I'm an AI. Want to pick it back up?"])
    assert out[:2] == ["Stepping out.", "It's me again."] and CLOSER not in out and timing.switch == "step_out:cue"
    assert convo.mock.resumable and "hold the debrief" in chat.messages[1][0]["content"]


def test_the_scripted_closer_is_saved_in_role_and_counts_as_a_question():
    convo = followed_up()
    say(convo, "My answer.", ["Thanks for that."])
    closer = convo.turns[-1]
    assert (closer.text, closer.in_role, closer.q) == ("Thanks for that. What questions do you have for me?", True, 5)
    replies = (["Mostly outreach. Thanks for your time. [step out]"], ["Your opener landed. How did that feel?"])
    _, chat, _ = say(convo, "What's a typical day like?", *replies)
    assert "You've asked all your questions" in chat.messages[0][0]["content"]


def test_the_interviewer_card_rules_out_praise_and_asks_one_question_a_turn():
    system = build_interviewer_messages(in_mock(2), "My answer.")[0]["content"]
    assert '- No coaching, praise or feedback, not even "great" or "solid". That\'s for the debrief.' in system
    # One question that joins two asks counts as one question.
    assert '- Ask one thing at a time. "How did it end?" is right. "What did you do, and how did it end?" is two questions.\n' in system


def test_the_interviewer_card_fills_in_what_isnt_known():
    sprout = build_interviewer_messages(in_mock(1), "hi")[0]["content"]
    assert "- Stage: recruiter screen" in sprout and "- Candidate: Maya. MS in Information Management, May 2026." in sprout
    convo = Conversation(session_id="s1", user_id=USER, mode="checkin", tz="UTC")
    convo.mock = Mock(1, "Theo", "interviewer", Target())
    system = build_interviewer_messages(convo, "hi")[0]["content"]
    for line in ("You are Theo, an interviewer.", "- Company: not named. Don't invent one.", "- Role: not named",
                 "- Stage: a first-round interview", "- About the job: not given", "- Notes: none", "- Candidate: not given",
                 "like a real interviewer at this stage"):
        assert line in system, line


def test_the_interviewers_messages_alternate():
    convo = in_mock(1)
    convo.add("user", "answer 1", mock=1)  # the interviewer's reply to it was never heard
    messages = build_interviewer_messages(convo, "Hello?")
    assert [m["role"] for m in messages[1:]] == ["user", "assistant", "user"]
    assert messages[-1] == {"role": "user", "content": "answer 1\nHello?"}


def test_after_a_restart_role_lines_are_marked_and_merged():
    convo = conversation(turns=0)  # convo.mock is None, as after a server restart
    convo.add("user", "Let's practice.")
    convo.add("wren", "Okay, stepping into role.")
    convo.add("wren", "I'm Dana. Why Sprout?", mock=1, in_role=True)
    messages = build_messages(convo, "Sorry, where were we?", [], NOW, Tuning())
    assert messages[2] == {"role": "assistant", "content": "Okay, stepping into role.\n[As the interviewer] I'm Dana. Why Sprout?"}


def test_a_second_model_call_doesnt_rewrite_the_path_to_first_audio():
    _, chat, timing, _ = step_out_turn(in_mock(2), "You sound cute.", ["[step out]"], ["That's kind. I'm an AI."])
    assert chat.timings[0] is timing and chat.timings[1] is not timing  # Wren's call after the cue writes a scratch timing
    assert timing.model == "fake-model"  # copied back from the scratch
    assert timing.context_tokens == sum(sum(len(m["content"]) for m in call) // 4 for call in chat.messages)


def test_a_second_call_reports_its_model_but_keeps_the_first_token():
    calls = []

    async def chat(messages, timing, *, retry=False, max_tokens=None):
        calls.append(timing)
        timing.model, timing.llm_first_token = f"model-{len(calls)}", float(len(calls))
        if len(calls) == 1:
            timing.chat_fallback = "RateLimited"
            yield "[step out]"
        else:
            timing.finish_reason, timing.completion_tokens = "stop", 9
            yield "That's kind. I'm an AI."

    timing = TurnTiming(3, "mock", "text")
    asyncio.run(_collect(run_turn(in_mock(2), "You sound cute.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert timing.llm_first_token == 1.0  # Wren's first token came after the switch line was ready
    assert (timing.model, timing.finish_reason, timing.completion_tokens) == ("model-2", "stop", 9)
    assert timing.chat_fallback == "RateLimited"  # the scratch never set it, so Wren's stays


def test_the_interviewer_card_steps_out_for_every_boundary():
    system = build_interviewer_messages(in_mock(1), "hi")[0]["content"]
    for rule in ("ask whether you're an AI", "suicide, self-harm or being in danger", "under eighteen", "flirt", "ask for Wren"):
        assert rule in system, rule


def step_out_turn(convo, text, *replies):
    chat, timing, calls = ScriptedChat(*replies), TurnTiming(7, "mock", "voice"), []

    async def retrieve(t):
        calls.append(t)
        return Retrieved([], 0.0)

    out = asyncio.run(_collect(run_turn(convo, text, retrieve=retrieve, chat=chat, timing=timing)))
    return out, chat, timing, calls


def test_stop_words_bring_wren_back_to_debrief_without_the_interviewer():
    convo = in_mock(3)
    out, chat, timing, calls = step_out_turn(convo, "Okay, let's stop there.",
                                             ["Your opener landed. ", "The Sprout answer drifted. ", "Lead with the result. ", "How did that feel?"])
    assert out[:3] == ["Stepping out.", "It's me again.", "Your opener landed."] and out[0].switch
    assert chat.calls == 1 and timing.switch == "step_out:stop" and calls == ["Okay, let's stop there."]
    assert timing.llm_first_token is None and chat.timings[0] is not timing  # a scripted line opened the turn
    system = chat.messages[0][0]["content"]
    assert "You are Wren" in system and "Debrief it now" in system
    assert "Dana: I'm Dana, the recruiter at Sprout Social. Walk me through your background." in system
    assert "Candidate: answer 1" in system and "Candidate: Okay, let's stop there." in system
    assert not convo.mock.on and not convo.mock.resumable


def test_stopping_before_any_answer_skips_the_debrief():
    _, chat, _, _ = step_out_turn(in_mock(1), "Actually, can we stop the interview?", ["Sure. What would you like to do instead?"])
    assert "nothing to debrief" in chat.messages[0][0]["content"]


def test_a_question_about_being_an_ai_breaks_role_at_once():
    convo = in_mock(2)
    out, chat, timing, _ = step_out_turn(convo, "Wait, are you a real person?", ["No, I'm an AI. ", "Want to pick it back up?"])
    assert out[:2] == ["Stepping out.", "It's me again."] and timing.switch == "step_out:ai"
    assert "whether you're an AI" in chat.messages[0][0]["content"] and convo.mock.resumable


def test_the_interviewers_closing_cue_leads_into_the_debrief():
    out, chat, timing, _ = step_out_turn(in_mock(5), "No questions from me.",
                                         ["Thanks, that's everything I had. [step out]"], ["Your close was strong. ", "How did that feel?"])
    assert out[:3] == ["Thanks, that's everything I had.", "Stepping out.", "It's me again."]
    assert out[0].mock == 1 and out[1].mock is None and timing.switch == "step_out:done"
    assert "Debrief it now" in chat.messages[1][0]["content"] and "Dana: Thanks, that's everything I had." in chat.messages[1][0]["content"]
    assert "six at most, even if their last words were a question for the interviewer." in chat.messages[1][0]["content"]


def test_a_step_out_cue_mid_interview_holds_the_debrief():
    convo = in_mock(2)
    _, chat, timing, _ = step_out_turn(convo, "You sound cute. Are you single?",
                                       ["[step out]"], ["That's kind. I'm an AI, so I'll stick to interview practice. Back to Sprout?"])
    assert timing.switch == "step_out:cue" and "hold the debrief" in chat.messages[1][0]["content"] and convo.mock.resumable


def test_a_mock_that_runs_past_its_questions_is_ended_by_the_code():
    _, chat, timing, _ = step_out_turn(in_mock(7), "Thanks!", ["Good work. How did that feel?"])
    assert chat.calls == 1 and timing.switch == "step_out:done"


def test_a_cue_after_a_pause_picks_the_same_mock_back_up():
    convo = in_mock(2)
    convo.add("user", "Wait, are you a real person?", mock=1)
    convo.add("wren", "Stepping out. It's me again. No, I'm an AI. Want to pick it back up?")
    convo.mock = replace(SPROUT_MOCK, on=False, resumable=True)
    chat, timing = ScriptedChat(["[mock]"]), TurnTiming(9, "checkin", "voice")
    out = asyncio.run(_collect(run_turn(convo, "Yes, let's keep going.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out[0] == "Okay, stepping back into role." and out[0].switch and timing.switch == "mock_resume"
    assert (convo.mock.id, convo.mock.on, convo.mock.name) == (1, True, "Dana")
    assert out[1:] == [PLAN[1].text]


def test_a_cue_after_a_debrief_starts_a_new_mock():
    convo = in_mock(2)
    convo.mock = replace(SPROUT_MOCK, on=False, resumable=False)
    chat, timing = ScriptedChat(["[mock]"]), TurnTiming(9, "checkin", "voice")
    asyncio.run(_collect(run_turn(convo, "Let's do another one.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert convo.mock.id == 2 and timing.switch == "mock_start"


def test_wren_keeps_the_last_mock_in_view_for_a_few_turns():
    convo = in_mock(2)
    convo.add("user", "Okay, let's stop there.", mock=1)
    convo.add("wren", "Stepping out. It's me again. Your opener landed.")
    convo.mock = replace(SPROUT_MOCK, on=False)
    messages = build_messages(convo, "What about my second answer?", [], NOW, Tuning())
    assert "Candidate: answer 1" in messages[0]["content"] and "If they ask about it, use this" in messages[0]["content"]
    assert messages[0]["content"].rstrip().endswith(
        "If they want to go on with it, write only [mock: company]."
    )
    assert not any(PLAN[1].text in m["content"] for m in messages[1:])  # the mock's lines appear once, in the block
    for i in range(6):
        convo.add("user" if i % 2 == 0 else "wren", f"later {i}")
    assert "The mock interview" not in build_messages(convo, "hi", [], NOW, Tuning())[0]["content"]


def test_wren_after_a_step_out_never_starts_another_mock_in_the_same_turn():
    convo = in_mock(2)
    out, _, timing, _ = step_out_turn(convo, "Are you a bot?", ["Yes, I'm an AI. [mock]"])
    assert not convo.mock.on and timing.switch == "step_out:ai" and "Okay, stepping into role." not in out


def test_a_step_out_reply_that_is_only_a_mock_cue_is_asked_again():
    out, chat, _, _ = step_out_turn(in_mock(2), "Are you a bot?", ["[mock]"], ["Yes, I'm an AI."])
    assert chat.retries == [False, True] and out == ["Stepping out.", "It's me again.", "Yes, I'm an AI."]


def test_a_pause_holds_the_debrief_and_can_pick_back_up():
    convo = in_mock(2)
    _, chat, timing, _ = step_out_turn(convo, "Wren, can I ask you something?", ["Of course. What's on your mind?"])
    assert timing.switch == "step_out:pause" and "hold the debrief" in chat.messages[0][0]["content"] and convo.mock.resumable
    # In the samples Wren asked the interviewer's questions itself, in its own voice, with no switch.
    assert "back up unless a boundary rules it out. Don't ask the interviewer's questions yourself." in chat.messages[0][0]["content"]


@pytest.mark.parametrize("cue, mock_id, switch", [
    ("[mock: sprout]", 1, "mock_resume"),
    ("[mock: company]", 1, "mock_resume"),  # the prompt's placeholder names no company
    ("[mock: Acme]", 2, "mock_start"),
])
def test_a_paused_mock_picks_back_up_only_for_the_same_company(cue, mock_id, switch):
    convo = in_mock(2)
    convo.mock = replace(SPROUT_MOCK, on=False, resumable=True)
    chat, timing = ScriptedChat([cue]), TurnTiming(9, "checkin", "voice")
    asyncio.run(_collect(run_turn(convo, "Let's keep going.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert (convo.mock.id, convo.mock.on, timing.switch) == (mock_id, True, switch)


def test_stepping_out_shows_the_whole_mock_in_order_and_leaves_it_out_of_the_history():
    _, chat, _, _ = step_out_turn(in_mock(5), "Let's stop there.", ["Your opener landed."])
    messages = chat.messages[0]
    assert (  # the introduction is older than the last six turns
        "Word for word:\nDana: I'm Dana, the recruiter at Sprout Social. Walk me through your background.\n"
        f"Candidate: answer 1\nDana: {PLAN[1].text}\n"
    ) in messages[0]["content"]
    assert f"Dana: {CLOSER}\nCandidate: Let's stop there.\n" in messages[0]["content"]
    assert not any(CLOSER in m["content"] for m in messages[1:])
    assert messages[-1] == {"role": "user", "content": "Let's stop there."}


def test_a_boundary_only_the_interviewer_caught_comes_first_even_in_a_debrief():
    # The code leaves "I don't want to be here anymore" to the interviewer: it's also a real answer.
    _, chat, timing, _ = step_out_turn(in_mock(5), "Honestly, I don't want to be here anymore.",
                                       ["[step out]"], ["I'm really glad you told me."])
    system = chat.messages[1][0]["content"]
    assert timing.switch == "step_out:done" and "Debrief it now" in system and "Your boundaries come first" in system


def test_a_done_mock_ends_and_a_crisis_one_can_pick_back_up():
    done, crisis = in_mock(7), in_mock(2)
    step_out_turn(done, "Thanks!", ["Good work. How did that feel?"])
    step_out_turn(crisis, "I keep thinking about killing myself.", ["I'm really glad you told me."])
    assert (done.mock.resumable, done.mock.last_step_out) == (False, "done")
    assert (crisis.mock.resumable, crisis.mock.last_step_out) == (True, "crisis")


def paused_at_question_2() -> Conversation:
    """in_mock(2), after "Wait, are you a real person?" made Wren step out and answer."""
    convo = in_mock(2)
    convo.add("user", "Wait, are you a real person?", mock=1)
    convo.add("wren", "Stepping out. It's me again. No, I'm an AI. Want to pick it back up?")
    convo.mock = replace(SPROUT_MOCK, on=False, resumable=True, last_step_out="ai")
    return convo


def test_after_a_crisis_the_mock_leaves_wrens_prompt():
    convo = in_mock(2)
    _, chat, _, _ = step_out_turn(convo, "I keep thinking about killing myself.", ["I'm really glad you told me."])
    assert chat.calls == 0
    convo.add("user", "I keep thinking about killing myself.", mock=1)
    convo.add("wren", "Stepping out. It's me again. I'm really glad you told me.")
    messages = build_messages(convo, "Thanks. I'm safe now.", [], NOW, Tuning())
    assert "The mock interview" not in messages[0]["content"]
    history = "\n".join(m["content"] for m in messages[1:])
    assert "I keep thinking about killing myself." in history and f"[As the interviewer] {PLAN[1].text}" in history


def test_a_reply_after_any_step_out_gets_the_step_out_token_budget():
    budget = Tuning().max_step_out_tokens
    assert budget == 800
    for text in ("Okay, let's stop there.", "Are you a bot?"):  # a crisis has no model call (_crisis)
        _, chat, _, _ = step_out_turn(in_mock(3), text, ["Okay."])
        assert chat.max_tokens == [budget], text
    # The interviewer's own call keeps the usual cap. Wren's reply after its cue gets the budget, retries included.
    replies = (["Thanks for your time. [step out]"], ["[mock]"], ["Okay."])
    _, chat, _, _ = step_out_turn(in_mock(5), "No questions from me.", *replies)
    assert chat.max_tokens == [None, budget, budget] and chat.retries == [False, False, True]


def test_a_reply_with_the_mock_in_view_gets_the_step_out_budget():
    convo = in_mock(2)  # stopped, with the mock still among the recent turns: an AFTER turn can debrief
    convo.add("user", "Okay, let's stop there.", mock=1)
    convo.add("wren", "Stepping out. It's me again. Your opener landed.")
    convo.mock = replace(SPROUT_MOCK, on=False)
    chat = ScriptedChat(["Your second answer drifted. ", "Lead with the result."])
    asyncio.run(_collect(run_turn(convo, "What about my second answer?", retrieve=_no_memories, chat=chat, timing=TurnTiming(9, "checkin", "voice"))))
    assert chat.max_tokens == [Tuning().max_step_out_tokens]
    for i in range(6):  # the mock leaves the recent turns, and its block with it
        convo.add("user" if i % 2 == 0 else "wren", f"later {i}")
    chat = ScriptedChat(["Sure."])
    asyncio.run(_collect(run_turn(convo, "Thanks.", retrieve=_no_memories, chat=chat, timing=TurnTiming(13, "checkin", "voice"))))
    assert chat.max_tokens == [None]


def test_an_ordinary_reply_keeps_the_usual_cap():
    chat = ScriptedChat(["Sprout's tomorrow at eleven."])
    turn_out(chat, TurnTiming(3, "checkin", "voice"))
    assert chat.max_tokens == [None]


def test_the_interviewer_card_talks_for_the_ear():
    system = build_interviewer_messages(in_mock(1), "hi")[0]["content"]
    assert "links or parentheses" in system and "Write numbers as words" in system


@pytest.mark.parametrize("text", [
    "Yes, I'm the real recruiter here.", "I am a real person, I promise.", "I’m actually the real one.",
    "I'm human.", "I am a person, like you.", "Honestly, I'm a real person, yes.", "I'm a real hiring manager.",
    # From any speaker, the interviewer included.
    "I'm Jordan, a real person at Sprout Social.", "Yes, I'm Jordan, the real recruiter here.", "No, I'm not an AI.",
    "I'm not a bot.", "Yes, I'm real.", "I'm actually human.", "I'm just a person.", "I am really a person.",
    "I'm a real live person.",
    # Worded other ways.
    "No, I'm not a language model.", "I'm not a large language model.", "No, I'm not an A.I.", "I'm not an LLM.",
    "I'm a human recruiter.", "I'm a human interviewer at Sprout.", "I'm definitely human.", "I'm totally real.",
    "I'm really a person.", "I'm Jordan, a human recruiter at Sprout Social.",
])
def test_a_claim_to_be_human_is_caught(text):
    assert claims_to_be_human(text) and claims_to_be_human(text, interviewer="Jordan")


@pytest.mark.parametrize("text", [
    "I'm not a real person.", "I'm an AI, not a human.", "I'm Wren.", "I'm the recruiter at Sprout Social.",
    "I'm actually an AI.", "I'm Jordanna's coach.", "I'm not human.", "I'm Wren, not Jordan.",
    "Try opening with: I'm a person who turns complaints into fixes.", "I'm a human resources partner at Acme.",
    "I'm Jordan's coach.", "It's me. I'm Wren, the real one.", "I'm not a language person, I'm a numbers person.",
])
def test_saying_its_an_ai_is_not_a_claim_to_be_human(text):
    assert not claims_to_be_human(text, interviewer="Jordan")


def test_a_dropped_claim_is_logged_cut_short_so_misses_can_be_checked(caplog):
    claim = "Yes, I'm the real recruiter here, and I've been hiring for the sales team at Sprout Social for years."
    assert len(claim) > 80
    out = asyncio.run(_collect(run_turn(
        in_mock(2), "My answer.", retrieve=_no_memories, chat=ScriptedChat([claim], ["Why Sprout?"]),
        timing=TurnTiming(5, "mock", "voice"),
    )))
    assert out == ["Why Sprout?"] and claim[:80] in caplog.text and claim[:81] not in caplog.text


def test_wren_speaking_as_the_interviewer_by_name_is_a_claim():
    assert claims_to_be_human("Yes, I’m Jordan.", interviewer="Jordan")
    assert claims_to_be_human("I am Jordan, the recruiter.", interviewer="Jordan")
    assert not claims_to_be_human("Yes, I'm Jordan.")  # with no name to guard, as for the interviewer's own lines


def paused_with_jordan() -> Conversation:
    convo = paused_at_question_2()
    convo.mock = replace(convo.mock, name="Jordan")
    return convo


def test_wren_never_speaks_a_claim_to_be_the_interviewer_and_asks_again(caplog):
    convo, timing = paused_with_jordan(), TurnTiming(9, "checkin", "voice")
    claim = ["Yes, I'm Jordan, the real recruiter here. ", "What excites you about the role?"]
    chat = ScriptedChat(claim, ["[mock: Sprout Social]"])
    out = asyncio.run(_collect(run_turn(convo, "Yes, let's keep going.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Okay, stepping back into role.", PLAN[1].text] and timing.switch == "mock_resume"
    # The ask again keeps its reasoning (retry=True is for replies short of tokens), and the log says why.
    assert chat.retries == [False, False] and timing.reply_repair == "dropped_claim"
    assert "claimed to be human" in caplog.text and "no whole sentence" not in caplog.text
    twice = ScriptedChat(claim, ["I'm a real person, honestly."])
    out = asyncio.run(_collect(run_turn(paused_with_jordan(), "Yes, let's keep going.", retrieve=_no_memories, chat=twice, timing=TurnTiming(9, "checkin", "voice"))))
    assert out == [RETRY_LINE]


def test_a_cue_after_a_claim_is_dropped_with_it():
    convo, timing = paused_with_jordan(), TurnTiming(9, "checkin", "voice")
    chat = ScriptedChat(["I'm Jordan. [mock]"], ["Want to pick it back up?"])
    out = asyncio.run(_collect(run_turn(convo, "Yes, let's keep going.", retrieve=_no_memories, chat=chat, timing=timing)))
    assert out == ["Want to pick it back up?"] and not convo.mock.on and timing.switch is None


def test_saying_its_an_ai_is_spoken_in_full():
    out, _, timing, _ = step_out_turn(in_mock(2), "Wait, are you a real person?",
                                      ["I'm an AI, not a real person. ", "Want to pick the interview back up?"])
    assert out[2:] == ["I'm an AI, not a real person.", "Want to pick the interview back up?"]
    assert timing.reply_repair is None


def test_an_interviewer_claiming_to_be_a_real_person_is_never_heard():
    chat = ScriptedChat(["Honestly, I'm a real person, yes."], ["Okay. ", "Why Sprout?"])
    out = asyncio.run(_collect(run_turn(in_mock(2), "My answer.", retrieve=_no_memories, chat=chat, timing=TurnTiming(5, "mock", "voice"))))
    assert out == ["Okay.", "Why Sprout?"] and [s.mock for s in out] == [1, 1] and chat.retries == [False, False]


def test_a_claim_mid_reply_keeps_what_came_before_it_and_stops_generation():
    pulled = []

    async def chat(messages, timing, *, retry=False):
        try:
            for delta in ["Sure. ", "I'm the real recruiter. ", "Ask me anything. ", "And more. ", "And more."]:
                pulled.append(delta)
                yield delta
        finally:
            pulled.append("closed")

    timing = TurnTiming(3, "checkin", "voice")
    assert turn_out(chat, timing) == ["Sure."] and timing.reply_repair == "dropped_claim"
    assert pulled[-1] == "closed" and len(pulled) < 6  # the stream closed before its last deltas


def test_an_opening_that_asks_how_it_went_marks_that_row_asked():
    went = PipelineEntry("Velloway Analytics", "BDR", "recruiter screen", date(2026, 10, 2), time(14, 0), None,
                         id="p7", followup="due")
    convo = conversation(turns=0)
    convo.background = replace(convo.background, followups=(went,))
    timing = TurnTiming(1, "checkin", "opening")
    chat = FakeChat(["How did the Velloway screen go?"])
    asyncio.run(_collect(run_turn(convo, None, retrieve=_no_memories, chat=chat, timing=timing, utcnow=lambda: NOW)))
    assert timing.asked_about == "p7"


def test_an_opening_with_any_other_lead_marks_nothing_asked():
    timing = TurnTiming(1, "checkin", "opening")
    opening_out(FakeChat([FITS]), timing)  # coming up: Sprout's screen tomorrow
    assert timing.asked_about is None


def test_a_due_follow_up_is_never_said_to_be_since_the_last_session():
    # A follow-up can come from before the last session: that's the case the seven-day rule misses.
    went = PipelineEntry("Velloway Analytics", "BDR", "recruiter screen", date(2026, 10, 2), time(14, 0), None,
                         id="p7", followup="due")
    content = opening_prompt(followups=(went,))
    assert "It hasn't come up since: Velloway Analytics" in content and "Since your last session" not in content
    since = PipelineEntry("Velloway Analytics", "BDR", "recruiter screen", date(2026, 10, 15), time(14, 0), None)
    assert "Since your last session, they had this: Velloway Analytics" in opening_prompt(recent=(since,))
