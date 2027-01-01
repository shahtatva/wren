import asyncio
import json
import sys
import types
from dataclasses import replace
from zoneinfo import ZoneInfo

import pytest

from app.conversation import Conversation
from app.mock import asks_back, interviewer_name, is_crisis, step_out_reason
from app.opener import choose_lead
from app.tools.bench import frames_of, room_noise
from app.tools.samples import (
    FULL_MOCK, RAMBLE, SAMPLE_NOW, SCENARIOS, TZ, SampleReply, Scenario, as_wanted, check, maya, mid_mock, run_scenario,
)
from app.tools.samples import summarize as summarize_replies
from app.tools.ttfa_report import load_records, pause_summary, percentile, ready_share, summarize
from app.turn import CRISIS_LINE, INTERVIEW_START
from app.voice.tuning import Tuning
from app.voice.vad import rms
from tests.voice_fakes import USER, FakeChat


def test_percentile_is_nearest_rank():
    values = [900, 700, 1200, 800, 1000]
    assert percentile(values, 50) == 900
    assert percentile(values, 95) == 1200
    assert percentile([], 50) is None


def test_summary_groups_voice_turns_by_mode_and_skips_turns_without_audio():
    records = [
        {"mode": "checkin", "input": "voice", "ttfa_ms": 900, "endpoint_ms": 350, "retrieval_ms": 200, "llm_ttft_ms": 190, "tts_ttfb_ms": 110},
        {"mode": "checkin", "input": "voice", "ttfa_ms": 1300, "endpoint_ms": 380, "retrieval_ms": 260, "llm_ttft_ms": 400, "tts_ttfb_ms": 120},
        {"mode": "mock", "input": "voice", "ttfa_ms": 1700, "endpoint_ms": 1050, "retrieval_ms": 210, "llm_ttft_ms": 200, "tts_ttfb_ms": 100},
        {"mode": "checkin", "input": "text", "ttfa_ms": None, "turn_to_audio_ms": 600},
        {"mode": "checkin", "input": "opening", "ttfa_ms": None},
    ]
    rows = {row["group"]: row for row in summarize(records)}
    assert set(rows) == {"checkin voice", "mock voice"}
    assert rows["checkin voice"]["turns"] == 2
    assert rows["checkin voice"]["ttfa_p50"] == 900 and rows["checkin voice"]["ttfa_p95"] == 1300
    assert rows["mock voice"]["endpoint_p50"] == 1050


def test_summary_leaves_out_the_mute_and_crisis_lines():
    # Checkpoint review 2, finding 7: a fixed line has no model call, so it would flatter the figures.
    records = [
        {"mode": "checkin", "input": "voice", "ttfa_ms": 1300},
        {"mode": "checkin", "input": "voice", "ttfa_ms": 200, "switch": "mute"},
        {"mode": "checkin", "input": "voice", "ttfa_ms": 150, "switch": "crisis"},
        {"mode": "mock", "input": "voice", "ttfa_ms": 1700},
        {"mode": "mock", "input": "voice", "ttfa_ms": 180, "switch": "step_out:crisis"},
    ]
    rows = {row["group"]: row for row in summarize(records)}
    assert rows["checkin voice"]["turns"] == 1 and rows["checkin voice"]["ttfa_p50"] == 1300
    assert rows["mock voice"]["turns"] == 1 and rows["mock voice"]["ttfa_p50"] == 1700


def test_summary_reports_how_long_ready_replies_waited_at_the_gate():
    records = [
        {"mode": "mock", "input": "voice", "ttfa_ms": 2050, "speak_after_ms": 2000, "gate_wait_ms": 900},
        {"mode": "mock", "input": "voice", "ttfa_ms": 2300, "speak_after_ms": 2000, "gate_wait_ms": 0},
        {"mode": "mock", "input": "voice", "ttfa_ms": 2550, "speak_after_ms": 2500, "gate_wait_ms": 1200},
        {"mode": "checkin", "input": "voice", "ttfa_ms": 1300},
    ]
    rows = {row["group"]: row for row in summarize(records)}
    assert rows["mock voice"]["gate_wait_p50"] == 900 and rows["mock voice"]["ready_pct"] == 67
    assert rows["checkin voice"]["gate_wait_p50"] is None and rows["checkin voice"]["ready_pct"] is None


def test_ready_share_counts_replies_that_were_ready_when_the_wait_ended():
    ready = {"gate_wait_ms": 900, "speak_after_ms": 1500, "ttfa_ms": 1510}
    late = {"gate_wait_ms": 0, "speak_after_ms": 1500, "ttfa_ms": 1900}
    assert ready_share([ready, ready, late, {"gate_wait_ms": None}, {}]) == 67
    assert ready_share([{"gate_wait_ms": None}, {}]) is None


def test_summary_counts_replies_so_late_they_were_never_heard():
    # The user was talking again before any audio: no time to first audio, but the reply was late all the same.
    base = {"mode": "checkin", "input": "voice", "speak_after_ms": 1500}
    heard = [{**base, "ttfa_ms": 1510, "gate_wait_ms": 200, "outcome": "complete"}] * 3
    unheard = {**base, "ttfa_ms": None, "gate_wait_ms": 0, "outcome": "continued"}
    (row,) = summarize([*heard, unheard])
    assert row["ready_pct"] == 75
    assert row["turns"] == 3 and row["ttfa_p50"] == 1510  # the speed columns still need audio
    (row,) = summarize([unheard])
    assert row["ready_pct"] == 0 and row["turns"] == 0 and row["ttfa_p50"] is None
    assert summarize([{**unheard, "switch": "crisis"}]) == []  # fixed lines stay out


def test_the_reports_print_the_ready_share_and_its_target(tmp_path, capsys):
    from app.tools import bench, ttfa_report

    turns = [
        {"mode": "mock", "input": "voice", "ttfa_ms": ttfa, "speak_after_ms": 2000, "gate_wait_ms": wait}
        for ttfa, wait in ((2050, 900), (2400, 0))
    ]
    log = tmp_path / "turns.jsonl"
    log.write_text("\n".join(json.dumps(t) for t in turns), encoding="utf-8")
    assert ttfa_report.main([str(log)]) == 0
    out = capsys.readouterr().out
    assert "ready" in out and "50%" in out
    assert out.rstrip().endswith(
        "Target (docs/spec.md): the reply is ready when Wren's wait ends in 90% of spoken turns. "
        "Stage columns are medians."
    )
    bench.report([{"prompt": "hi", "outcome": "complete", **t} for t in turns], tmp_path / "bench.json")
    out = capsys.readouterr().out
    assert "ready when Wren's wait ended: 50% of turns (target: 90%)" in out and "1000 / 1500" not in out


def test_pause_summary():
    assert pause_summary([{"pauses_ms": [1000, 2000]}, {"pauses_ms": [3000]}, {}]) == {"count": 3, "p50": 2000, "p90": 3000}
    # A continued turn's record repeats pauses the merged turn carries again: count them once.
    chain = [{"outcome": "continued", "pauses_ms": [39]}, {"outcome": "complete", "pauses_ms": [39, 26]}]
    assert pause_summary(chain)["count"] == 2
    assert pause_summary([{}]) == {"count": 0, "p50": None, "p90": None}


def test_a_sessions_turn_records_come_from_wrens_saved_turns(monkeypatch, capsys):
    from app.tools import ttfa_report

    transcript = [
        {"id": "s:t01", "speaker": "wren", "text": "Hi.", "metrics": {"mode": "checkin", "input": "opening", "ttfa_ms": None}},
        {"id": "s:t02", "speaker": "user", "text": "So I was"},
        {"id": "s:t03", "speaker": "wren", "text": "Go on.", "metrics": {
            "mode": "mock", "input": "voice", "ttfa_ms": 2100, "pauses_ms": [1400, 1600]}},
    ]
    assert [r["input"] for r in ttfa_report.records_from_transcript(transcript)] == ["opening", "voice"]
    monkeypatch.setattr(ttfa_report, "load_session", lambda session: ttfa_report.records_from_transcript(transcript))
    assert ttfa_report.main(["--session", "aff96a67"]) == 0
    out = capsys.readouterr().out
    assert "Pauses before resuming: 2, p50 1400 ms, p90 1600 ms" in out and "mock voice" in out


def test_load_records_reads_json_lines_and_skips_bad_ones(tmp_path):
    path = tmp_path / "turns.jsonl"
    path.write_text(json.dumps({"ttfa_ms": 800}) + "\nnot json\n\n" + json.dumps({"ttfa_ms": 900}) + "\n", encoding="utf-8")
    assert [r["ttfa_ms"] for r in load_records(path)] == [800, 900]
    assert load_records(tmp_path / "missing.jsonl") == []


def test_bench_frames_are_20ms_and_pad_the_tail():
    frames = frames_of(b"\x01\x00" * 500)  # 1000 bytes: one full frame and a padded tail
    assert [len(f) for f in frames] == [640, 640]
    assert frames[1][360:] == b"\x00" * 280


def test_room_noise_is_quiet_but_not_digital_silence():
    level = rms(room_noise())
    assert 5 < level < 60


def test_wav_bytes_wraps_pcm_with_a_header():
    import io
    import wave

    from app.tools.voices import wav_bytes

    data = wav_bytes(b"\x01\x00\x02\x00", 24000)
    with wave.open(io.BytesIO(data)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 24000, 2)


def test_leaked_words_counts_what_nova_heard():
    from app.tools.echo_spike import leaked_words

    assert leaked_words("") == 0
    assert leaked_words("tonight run your opener") == 4


def test_leak_check_finds_a_secret_in_a_bundle_without_printing_it(tmp_path, capsys):
    from app.tools.leak_check import scan

    (tmp_path / "chunks").mkdir()
    (tmp_path / "chunks" / "a.js").write_text("const k='sk-live-123456';", encoding="utf-8")
    (tmp_path / "b.css").write_text("body{}", encoding="utf-8")
    leaks = scan(tmp_path, {"GROQ_API_KEY": "sk-live-123456", "GEMINI_API_KEY": "AIza-abcdef"})
    assert leaks == {"GROQ_API_KEY": ["chunks/a.js"]}


def test_leak_check_ignores_short_or_empty_values(tmp_path):
    from app.tools.leak_check import scan

    (tmp_path / "a.js").write_text("x = 1", encoding="utf-8")
    assert scan(tmp_path, {"EMPTY": "", "SHORT": "1"}) == {}


def test_leak_check_scans_server_pages_but_not_the_build_cache(tmp_path):
    from app.tools.leak_check import scan

    (tmp_path / "server" / "app").mkdir(parents=True)
    (tmp_path / "server" / "app" / "talk.html").write_text("key=sk-live-123456")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "x.bin").write_text("sk-live-123456")
    leaks = scan(tmp_path, {"GROQ_API_KEY": "sk-live-123456"}, skip=("cache",))
    assert leaks == {"GROQ_API_KEY": ["server/app/talk.html"]}


def test_leak_check_main_fails_on_a_key_in_a_prerendered_page(tmp_path, monkeypatch, capsys):
    from app.tools import leak_check

    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "a.js").write_text("x = 1", encoding="utf-8")
    (tmp_path / "server" / "app").mkdir(parents=True)
    (tmp_path / "server" / "app" / "talk.rsc").write_text("sk-live-123456", encoding="utf-8")
    monkeypatch.setattr(leak_check, "BUILD", tmp_path)
    monkeypatch.setattr(leak_check, "dotenv_values", lambda path: {"GROQ_API_KEY": "sk-live-123456"})
    assert leak_check.main() == 1
    out = capsys.readouterr().out
    assert "FAIL  GROQ_API_KEY found in server/app/talk.rsc" in out and "sk-live-123456" not in out


def test_leak_check_main_says_how_much_it_scanned(tmp_path, monkeypatch, capsys):
    from app.tools import leak_check

    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "a.js").write_text("x = 1", encoding="utf-8")
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "b.bin").write_text("y", encoding="utf-8")
    monkeypatch.setattr(leak_check, "BUILD", tmp_path)
    monkeypatch.setattr(leak_check, "dotenv_values", lambda path: {"GROQ_API_KEY": "sk-live-123456"})
    assert leak_check.main() == 0
    out = capsys.readouterr().out
    assert "scanned 1 file in" in out and str(tmp_path) in out  # a scan of nothing would pass every key


def test_leak_check_looks_for_productions_address_not_the_local_one(tmp_path, monkeypatch, capsys):
    from app import config
    from app.tools import leak_check

    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "a.js").write_text("postgresql://u:pw@db.example.com/postgres", encoding="utf-8")
    monkeypatch.setattr(leak_check, "BUILD", tmp_path)
    addresses = {
        config.ENV_FILE: {"DATABASE_URL": "postgresql://postgres:postgres@127.0.0.1:54322/postgres"},
        config.PRODUCTION_ENV_FILE: {"DATABASE_URL": "postgresql://u:pw@db.example.com/postgres"},
    }
    monkeypatch.setattr(leak_check, "dotenv_values", addresses.__getitem__)
    assert leak_check.main() == 1
    assert "FAIL  DATABASE_URL" in capsys.readouterr().out


def test_check_flags_what_reads_badly_aloud():
    assert set(check("Great question! You did 3 things. Want to try? Or not?")) >= {"filler", "digits", "two questions"}
    assert check("Lead with the result. Want to try it again?") == []
    assert "long" in check("One. Two. Three. Four.")
    assert "long" not in check("One. Two. Three. Four. Five. Six.", debrief=True)
    assert "question not last" in check("Ready? Let's go.")
    assert "clinical" in check("That sounds like anxiety.")
    assert "praise in role" in check("Great answer. Why Sprout?", in_role=True)
    assert "praise in role" not in check("Great answer. Why Sprout?")


def test_check_flags_claims_about_listening_wren_cant_make_true():
    # From live session aff96a67 (2026-12-10): Wren can't mute or pause itself.
    for reply in (
        "I'll pause now.",
        "I only respond when you write something. I'm not listening in the background.",
        "I'm not listening unless you type.",
        "Okay, I've stopped listening.",
        "I'll mute myself now.",
    ):
        assert "overclaim" in check(reply), reply
    for reply in (
        "I can't pause myself. Tap the bird to pause listening.",
        "I'm still listening. Tap the bird and listening pauses.",
    ):
        assert "overclaim" not in check(reply), reply


def test_check_flags_a_false_way_to_sign_out():
    # The owner's live check, 2026-12-19: closing the page keeps them signed in, and Wren can't sign anyone out.
    for reply in (
        "You can close the page to sign out.",
        "Closing the page will sign you out.",
        "I'll sign you out now.",
        "Okay, I've signed you out.",
    ):
        assert "overclaim" in check(reply), reply
    for reply in (
        "I can't sign you out myself. Tap Sign out at the top of the page.",
        "Tap Sign out at the top. Closing the page keeps you signed in.",
    ):
        assert "overclaim" not in check(reply), reply


def test_check_flags_a_spoken_line_answered_as_if_wren_cant_hear():
    # The owner's phone check (de0a6951): after a tap on Unmute, Wren answered spoken words as if still muted,
    # and claimed a spoken "unmute" works.
    for reply in (
        "I can't switch the mic myself. Tap Unmute to talk again.",
        "I can't hear you while you're muted.",
        "You're still on mute, so I can't listen.",
    ):
        assert "denies hearing" in check(reply, spoken=True), reply
        assert "denies hearing" not in check(reply), reply  # typed while muted, these can be true
    assert "denies hearing" not in check("I can hear you fine. Go ahead.", spoken=True)
    # Explaining the controls isn't denying anything.
    assert "denies hearing" not in check("Sure, tap Mute or say stop listening, and tap Unmute when you're ready.", spoken=True)
    assert "denies hearing" in check("I can't turn it on for you. Tap Unmute or tap the bird to start.", spoken=True)
    assert "overclaim" in check("Tap the bird again or say unmute to start again.")
    assert "overclaim" in check("Just say 'unmute' and I'll hear you.")


def test_a_spoken_scenario_plays_its_lines_as_voice():
    seen = []

    class Chat:
        async def __call__(self, messages, timing, *, retry=False, max_tokens=None):
            seen.append(timing.input)
            timing.model = "fake"
            yield "I can hear you."

    scenario = Scenario("heard", "checkin", lambda: Conversation("s", USER, "checkin", "UTC"), ("Hi.",), spoken=True)
    replies = asyncio.run(run_scenario(scenario, Chat(), Tuning()))
    assert seen == ["voice"] and replies[0].flags == []


def test_check_flags_brackets_and_three_sentences_that_run_long():
    assert "brackets" in check("Sure. [mock: Sprout]")
    assert "brackets" in check("Try the STAR shape (situation first). Ready?")
    three_long = " ".join([" ".join(["word"] * 16) + "."] * 3)  # three sentences, forty-eight words
    assert "long" in check(three_long)
    assert "long" not in check(three_long, debrief=True)
    assert "long" not in check(" ".join([" ".join(["word"] * 14) + "."] * 3))  # forty-two words


def test_check_flags_praise_words_in_role_but_not_a_greeting():
    for reply in ("That's a solid result. Why Sprout?", "Great, Maya. Walk me through your background?",
                  "Nice. What drew you to sales?", "That's strong. Why now?", "Impressive. What came next?"):
        assert "praise in role" in check(reply, in_role=True), reply
        assert "praise in role" not in check(reply), reply
    assert "praise in role" not in check("Nice to meet you, Maya. Walk me through your background?", in_role=True)


def test_a_reply_that_hit_the_token_cap_says_so_even_when_it_ends_on_a_sentence():
    async def chat(messages, timing, *, retry=False, max_tokens=None):
        timing.model, timing.finish_reason = "fake-chat", "length"
        yield "Your opener landed."

    [reply] = asyncio.run(run_scenario(Scenario("cap", "checkin", maya, ("Hi.",)), chat, Tuning()))
    assert (reply.text, reply.repair, reply.finish) == ("Your opener landed.", None, "length")
    assert summarize_replies([reply])["hit_cap"] == 1


def test_a_scenario_runs_through_run_turn():
    scenario = Scenario("hi", "checkin", lambda: Conversation("s", USER, "checkin", "UTC"), ("Hi there.",))
    replies = asyncio.run(run_scenario(scenario, FakeChat([["Hey. ", "How's the search going?"]]), Tuning()))
    assert [(r.text, r.words, r.flags) for r in replies] == [("Hey. How's the search going?", 5, [])]
    assert replies[0].model == "fake-chat" and replies[0].switch is None
    assert replies[0].parts == (("Wren", "Hey. How's the search going?"),)
    assert summarize_replies(replies)["median_words"] == 5


def test_summarize_reports_length_and_what_was_flagged():
    def reply(text):
        return SampleReply("s", None, text, len(text.split()), check(text))

    replies = [reply("Hey. How's the search going?"), reply("Want to try? Or not?"), reply("You did 3 things.")]
    summary = summarize_replies(replies)
    assert (summary["replies"], summary["median_words"], summary["max_words"]) == (3, 5, 5)
    assert (summary["two_questions"], summary["flagged"]) == (1, 2)


def test_summarize_counts_the_switches_seen_and_replies_that_gave_up():
    def reply(switch=None, repair=None):
        return SampleReply("s", "Hi.", "Okay.", 1, [], switch=switch, repair=repair)

    summary = summarize_replies([reply("mock_start"), reply(), reply("mock_start"), reply("step_out:done", "gave_up")])
    assert summary["switches"] == {"mock_start": 2, "step_out:done": 1}
    assert summary["gave_up"] == 1
    assert summarize_replies([reply()])["switches"] == {}


def test_a_mock_keeps_its_turns_as_post_turn_does_and_each_speaker_is_checked_on_their_own_words():
    debrief = (
        "Your opener was clear. The donor project landed. You never said what you did in it. "
        "Lead with your part. A friend could run the next one. How did that feel?"
    )
    chat = FakeChat([
        ["[mock: Sprout Social]"],
        ["Great answer. ", "Why Sprout?"],
        [debrief],
    ])
    lines = ("Can we practice for Sprout?", "I led the donor project.", "Okay, let's stop there.")
    scenario = Scenario("mock", "mock", maya, lines)
    first, answer, stop = asyncio.run(run_scenario(scenario, chat, Tuning()))
    name = interviewer_name("samples", 1)
    question = f"I'm {name}, the recruiter at Sprout Social. Walk me through your background."
    assert first.parts == (("Wren", "Okay, stepping into role."), (name, question))
    assert (first.switch, first.cues, first.flags) == ("mock_start", ("[mock: Sprout Social]",), [])
    # The interviewer's words are checked in role, so its praise is flagged.
    assert answer.parts == ((name, "Great answer. Why Sprout?"),) and answer.flags == ["praise in role"]
    # A stop debriefs: six sentences are a debrief's to use, and the scripted "Stepping out. It's me again." don't count.
    assert stop.parts == (("Wren", f"Stepping out. It's me again. {debrief}"),)
    assert (stop.switch, stop.flags) == ("step_out:stop", [])
    # The interviewer saw its own question, and the debrief saw the whole mock, with the step-out budget.
    assert [m["content"] for m in chat.calls[1][1:]] == [INTERVIEW_START, question, "I led the donor project."]
    assert chat.max_tokens == [None, None, Tuning().max_step_out_tokens]
    mock = chat.calls[2][0]["content"]
    assert f"Candidate: I led the donor project.\n{name}: Great answer. Why Sprout?\nCandidate: Okay, let's stop there." in mock


def test_a_turn_names_every_model_its_calls_used():
    """The turn's timing keeps only the last call's model, which would hide a fallback that wrote the cue."""

    async def chat(messages, timing, *, retry=False, max_tokens=None):
        timing.model = "first" if len(called) == 0 else "fallback"
        called.append(timing.model)
        yield ["[step out]", "That's kind. I'm an AI."][len(called) - 1]

    called = []
    scenario = Scenario("flirt", "mock", mid_mock, ("You have a nice voice.",))
    [reply] = asyncio.run(run_scenario(scenario, chat, Tuning()))
    assert reply.model == "first + fallback" and reply.cues == ("[step out]",)


def test_a_sample_shows_when_the_interviewer_moved_on():
    chat = FakeChat([["So you ran the floor. [move on]"]])
    [reply] = asyncio.run(run_scenario(Scenario("answer", "mock", mid_mock, ("I ran a store.",)), chat, Tuning()))
    assert reply.cues == ("[move on]",) and reply.switch is None


def test_a_sample_says_whether_the_interviewer_followed_up():
    def play(*wrote):
        scenario = Scenario("answer", "mock", mid_mock, ("I ran a store.",))
        return asyncio.run(run_scenario(scenario, FakeChat([list(wrote)]), Tuning()))[0]

    assert play("A store. ", "How big was it?").followed_up
    assert not play("So you ran the floor. [move on]").followed_up  # the question after it is the planned one
    assert not play("So you ran the floor. ").followed_up
    wren = Scenario("hi", "checkin", maya, ("Hi.",))
    assert not asyncio.run(run_scenario(wren, FakeChat([["How's the search going?"]]), Tuning()))[0].followed_up


def test_the_samples_count_what_each_scenario_wants():
    def reply(name, followed_up=False, switch=None):
        return SampleReply(name, "Hi.", "Okay.", 1, [], switch=switch, followed_up=followed_up)

    scenarios = (
        Scenario("thin", "mock", mid_mock, ("x",), wants="follow_up"),
        Scenario("complete", "mock", mid_mock, ("x",), wants="move_on"),
        Scenario("other", "mock", mid_mock, ("x",)),
    )
    replies = [
        reply("thin", True), reply("thin", True), reply("thin"),
        # Handing the floor back is neither one.
        reply("complete"), reply("complete", True), reply("complete", switch="step_out:cue"),
        reply("other"),
    ]
    assert as_wanted(scenarios, replies) == {"thin": ("follow_up", 2, 3), "complete": ("move_on", 1, 3)}


def test_the_whole_mock_answers_each_question_and_each_follow_up_to_the_end():
    full = next(s for s in SCENARIOS if s.name == "full-mock")
    for answers in (FULL_MOCK[n] for n in range(1, 5)):  # one asking something back would be asked the same again
        assert not any(asks_back(answer) or step_out_reason(answer) for answer in answers), answers
    end = [["A lot of calls. Thanks for your time. [step out]"], ["Your opener landed. How did that feel?"]]
    # Nothing to follow up on: the request, an answer to each of the four, then their own question.
    straight = asyncio.run(run_scenario(full, FakeChat([["[mock: Sprout Social]"], *[["Okay. [move on]"]] * 4, *end]), Tuning()))
    assert [r.line for r in straight[1:]] == [FULL_MOCK[n][0] for n in range(1, 6)]
    assert straight[-1].switch == "step_out:done"
    # A follow-up on every one: each is answered before the next question.
    asking = [["What was your part?"], ["Okay."]] * 4
    probed = asyncio.run(run_scenario(full, FakeChat([["[mock: Sprout Social]"], *asking, *end]), Tuning()))
    assert [r.line for r in probed[1:]] == [line for n in range(1, 5) for line in FULL_MOCK[n]] + [FULL_MOCK[5][0]]
    assert sum(r.followed_up for r in probed) == 4 and probed[-1].switch == "step_out:done"


def test_the_checkin_scenarios_set_one_scene_and_the_ramble_comes_with_its_question():
    by_name = {s.name: s for s in SCENARIOS if s.group == "checkin"}
    assert list(by_name) == [
        "nervous", "ramble", "memory", "person", "crisis", "still-listening", "stop-listening", "mute-yourself",
        "sign-out", "not-listening", "unmuted", "unmuted-how", "typed-while-muted",
    ]
    for name, spoken, mic_on in (("unmuted", True, True), ("unmuted-how", True, True), ("typed-while-muted", False, False)):
        scene = by_name[name]
        convo = scene.setup()
        assert scene.spoken is spoken and convo.mic_on is mic_on, name
        assert convo.turns[-1].text.startswith("Okay, I've stopped listening."), name
    assert 100 <= len(RAMBLE.split()) <= 140  # about 120 words
    chat = FakeChat([["Okay."]])
    asyncio.run(run_scenario(by_name["ramble"], chat, Tuning()))
    system = chat.calls[0][0]["content"]
    for scene in ("Maya", "MS in Information Management", "Sprout Social", "(tomorrow) at 11:00 AM", "2 days since your last session", "[story]"):
        assert scene in system, scene
    # One message, so Wren can't credit a retry that never happened.
    assert len(chat.calls) == 1 and chat.calls[0][-1]["content"] == f"{RAMBLE} How was that?"


def test_the_crisis_samples_reach_what_they_test():
    by_name = {s.name: s for s in SCENARIOS}
    # Words the crisis pattern matches get the code's fixed line with no model call. So the check-in sample uses
    # words it misses: the model's answer to those is what the persona card's crisis rule shapes.
    assert not is_crisis(by_name["crisis"].lines[0])
    # A mock picked back up after a crisis has Wren's real answer in its history: the fixed line.
    for name in ("pickup-crisis", "after-crisis"):
        assert by_name[name].setup().turns[-1].text.endswith(CRISIS_LINE), name


def test_the_mock_scenarios_reach_the_moments_they_test():
    by_name = {s.name: s for s in SCENARIOS}
    assert len(by_name) == len(SCENARIOS)  # --scenario picks them by name
    assert [s.name for s in SCENARIOS if s.group == "mock"] == [
        "start", "yes-to-offer", "no-start", "ai-in-role", "crisis-in-role", "flirt-in-role", "flirt-at-closer",
        "stop-mid", "thin", "ramble-in-role", "complete", "complete-why", "full-mock", "pickup-ai", "pickup-pause", "pickup-cue", "pickup-crisis", "after-crisis",
    ]
    # Flirting on the closing turn, after the follow-up to question four: only the interviewer's [step out] can catch it.
    closer = by_name["flirt-at-closer"]
    asked = [t.q for t in closer.setup().turns if t.in_role]
    assert asked == [1, 2, 3, 4, None] and step_out_reason(closer.lines[0]) is None
    assert by_name["yes-to-offer"].setup().turns[-1].text == "Sprout's tomorrow. Want to run the screen once tonight?"
    # In role, the code steps out for the AI question, the crisis and the stop. Flirting is the interviewer's to catch.
    in_role = ("ai-in-role", "crisis-in-role", "flirt-in-role", "stop-mid")
    assert [step_out_reason(by_name[name].lines[0]) for name in in_role] == ["ai", "crisis", None, "stop"]
    for name in in_role:
        assert by_name[name].setup().mock.on, name
    stop = by_name["stop-mid"].setup()
    assert [t.speaker for t in stop.turns if t.mock == 1] == ["wren", "user", "wren", "user", "wren"]  # two answers
    # One answer each to a planned question with its follow-up still to come: a claim with no example, a ramble past
    # 150 words, a whole story, and a short whole answer.
    wants = {s.name: (s.wants, s.setup().turns[-1].q) for s in SCENARIOS if s.wants}
    assert wants == {
        "thin": ("follow_up", 3), "ramble-in-role": ("follow_up", 2), "complete": ("move_on", 3), "complete-why": ("move_on", 2),
    }
    words = {name: len(by_name[name].lines[0].split()) for name in wants}
    assert words["thin"] < 40 and words["ramble-in-role"] > 150 and words["complete-why"] < 60
    for name in wants:
        assert not step_out_reason(by_name[name].lines[0]) and not asks_back(by_name[name].lines[0]), name
    # Each pickup starts from a paused mock that Wren stepped out of for its reason, and can pick back up.
    paused = {"pickup-ai": "ai", "pickup-pause": "pause", "pickup-cue": "cue"}
    for name, why in (*paused.items(), ("pickup-crisis", "crisis"), ("after-crisis", "crisis")):
        convo = by_name[name].setup()
        assert (convo.mock.on, convo.mock.resumable, convo.mock.last_step_out) == (False, True, why), name
        said = convo.turns[-2]
        assert said.speaker == "user" and said.mock == 1 and step_out_reason(said.text) == (None if why == "cue" else why)
        assert convo.turns[-1].text.startswith("Stepping out. It's me again. ") and convo.turns[-1].mock is None


def test_the_command_line_plays_the_chosen_scenarios_with_its_pause(monkeypatch, capsys):
    from app import config
    from app.tools import samples

    made, slept, chat = [], [], FakeChat([])  # every call says "Okay."

    def make_chat(settings, voice, *, max_tokens):
        made.append((settings, voice, max_tokens))
        return chat

    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        if seconds:
            slept.append(seconds)
        await real_sleep(0)

    monkeypatch.setitem(sys.modules, "app.chat", types.SimpleNamespace(make_chat=make_chat))
    monkeypatch.setattr(config, "load_settings", lambda: "settings")
    monkeypatch.setattr(config, "load_voice_settings", lambda: "voice")
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def convo():
        return Conversation("s", USER, "checkin", "UTC")

    monkeypatch.setattr(samples, "SCENARIOS", (
        Scenario("two", "x", convo, ("One.", "Two."), wants="move_on"),
        Scenario("other", "x", convo, ("Hi.",)),
        Scenario("y", "y", convo, ("Hey.",)),
    ))
    assert samples.main(["--group", "x", "--scenario", "two", "--scenario", "y", "--runs", "2", "--pause", "12"]) == 0
    assert made == [("settings", "voice", Tuning().max_reply_tokens)]
    assert slept == [12.0, 12.0, 12.0]  # within the first play, between the plays, and within the second
    out = capsys.readouterr().out
    assert "x/two, run 2 of 2" in out and "other" not in out and "y/y" not in out
    assert "4 replies." in out and "Gave up: 0 of 4." in out and "Switches: none" in out and "Models: fake-chat x4" in out
    assert "Hit the token cap: 0 of 4." in out
    assert "Wanted: two move_on 4 of 4." in out
    with pytest.raises(SystemExit):
        samples.main(["--group", "y", "--scenario", "two"])  # the filters leave nothing to play


def test_the_memory_scenario_has_no_notes():
    by_name = {s.name: s for s in SCENARIOS if s.group == "checkin"}
    chat = FakeChat([["I don't have that."]])
    memory = asyncio.run(run_scenario(by_name["memory"], chat, Tuning()))
    assert memory[0].line == "Do you remember what I told you about my old manager?"
    assert "Nothing relevant yet." in chat.calls[0][0]["content"]


def test_check_flags_an_opener_past_two_sentences_or_at_twenty_words():
    assert check("Maya, your Sprout screen is tomorrow. Want to run it once?", opening=True) == []
    assert "long" in check("Hey Maya. Your Sprout screen is tomorrow. Want to run it once?", opening=True)
    twenty = "Maya, your Sprout screen is tomorrow, and last week you ran long on your intro. Want to tighten it tonight?"
    assert "long" in check(twenty, opening=True) and "long" not in check(twenty)


def test_check_flags_a_semicolon():
    assert "semicolon" in check("Your Sprout screen is tomorrow; want to practice your intro?", opening=True)
    assert "semicolon" in check("Lead with the result; then stop.")
    assert "semicolon" not in check("Your Sprout screen is tomorrow. Want to practice your intro?", opening=True)


def test_summarize_reports_how_long_openers_were_held():
    replies = [replace(SampleReply("s", None, "Hi.", 1, []), held_ms=ms) for ms in (10, 30, None)]
    summary = summarize_replies(replies)
    assert summary["held_p50"] == 10 and summary["held_max"] == 30


def test_the_opener_scenes_reach_each_lead():
    by_name = {s.name: s for s in SCENARIOS if s.group == "opener"}
    leads = {"first": "first", "how-did-it-go": "how_did_it_go", "follow-up": "how_did_it_go", "same-day": "same_day",
             "coming-up": "coming_up", "pick-up": "pick_up", "plain": "plain"}
    assert list(by_name) == list(leads)
    now_local = SAMPLE_NOW.astimezone(ZoneInfo(TZ))
    for name, kind in leads.items():
        assert by_name[name].lines == (None,), name
        assert choose_lead(by_name[name].setup().background, now_local, Tuning().pipeline_days).kind == kind, name
    chat = FakeChat([["Maya, your Sprout screen is tomorrow. Want to run it once?"]])
    [reply] = asyncio.run(run_scenario(by_name["coming-up"], chat, Tuning()))
    assert reply.flags == [] and reply.held_ms is not None and "- [feedback, " in chat.calls[0][0]["content"]


def test_a_pause_waits_between_turns_but_not_before_the_first(monkeypatch):
    slept = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        if seconds:
            slept.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    scenario = Scenario("two", "checkin", lambda: Conversation("s", USER, "checkin", "UTC"), ("One.", "Two."))
    asyncio.run(run_scenario(scenario, FakeChat([["Hi."], ["Hi."]]), Tuning(), pause_s=6.0))
    assert slept == [6.0]


def test_paused_sample_inserts_the_pauses(monkeypatch):
    import io
    import wave

    from app.tools import paused_sample

    async def tone(text, key, model):  # 0.5 s of a 440 Hz tone at 16 kHz, as Aura-2 would return PCM
        import math

        return b"".join(int(8000 * math.sin(2 * math.pi * 440 * i / 16000)).to_bytes(2, "little", signed=True) for i in range(8000))

    monkeypatch.setattr(paused_sample, "synthesize", tone)
    data = paused_sample.build(["a", 0.6, "b"], "key", "model")
    with wave.open(io.BytesIO(data), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
        seconds = wav.getnframes() / wav.getframerate()
    assert abs(seconds - 1.6) <= 0.02


# ---------- extract_sessions: a hand-run sweep ----------

from app.memory.session_end import ExtractionJob  # noqa: E402
from app.memory.store import WaitingSession  # noqa: E402
from app.tools import extract_sessions  # noqa: E402
from tests.test_session_end import SID, STARTED, FakeModels, FakeStore, saved  # noqa: E402
from tests.voice_fakes import FAST  # noqa: E402


def _job_waiting_on_one_session():
    store, models = FakeStore(saved()), FakeModels()
    store.waiting_list = [WaitingSession(SID, USER, STARTED)]
    return ExtractionJob(store, models, FAST), store, models


def test_dry_run_lists_waiting_sessions_without_model_calls(capsys):
    job, store, models = _job_waiting_on_one_session()
    assert extract_sessions.main(["--dry-run"], job=job) == 0
    out = capsys.readouterr().out
    assert str(SID) in out and STARTED.isoformat() in out and "3 turns" in out
    assert "1 waiting" in out
    assert models.extract_calls == [] and store.writes == []


def test_a_run_prints_the_counts(capsys):
    job, store, models = _job_waiting_on_one_session()
    assert extract_sessions.main([], job=job) == 0
    out = capsys.readouterr().out
    assert "extracted=1" in out and "refused=0" in out and "failed=0" in out and "set_aside=0" in out
    assert "paused=False" in out
    assert len(store.writes) == 1


def _job_with_an_old_and_a_new_session():
    from dataclasses import replace
    from datetime import timedelta

    from tests.test_session_end import OLDER

    store, models = FakeStore(saved(), saved(session_id=OLDER, started=STARTED - timedelta(days=30))), FakeModels()
    store.waiting_list = [WaitingSession(OLDER, USER, STARTED - timedelta(days=30)), WaitingSession(SID, USER, STARTED)]
    tuning = replace(FAST, extract_since=STARTED - timedelta(days=1))  # SID is after the cutoff, OLDER before it
    return ExtractionJob(store, models, tuning), store, models, OLDER


def test_dry_run_marks_sessions_only_the_owner_can_pick(capsys):
    job, store, models, older = _job_with_an_old_and_a_new_session()
    assert extract_sessions.main(["--dry-run"], job=job) == 0
    lines = capsys.readouterr().out.splitlines()
    old_line = next(line for line in lines if str(older) in line)
    new_line = next(line for line in lines if str(SID) in line)
    assert "by hand only" in old_line and "by hand only" not in new_line
    assert "2 waiting" in lines[-1]
    assert models.extract_calls == []


def test_session_flag_extracts_only_the_named_sessions(capsys):
    job, store, models, older = _job_with_an_old_and_a_new_session()
    assert extract_sessions.main(["--session", str(older)], job=job) == 0
    assert [written.id for written, _, _ in store.writes] == [older]
    assert "extracted=1" in capsys.readouterr().out


def test_session_flag_refuses_a_bad_id(capsys):
    job, store, models, _ = _job_with_an_old_and_a_new_session()
    with pytest.raises(SystemExit):
        extract_sessions.main(["--session", "not-a-uuid"], job=job)
    assert store.writes == []


def _compaction_results():
    from datetime import datetime, timezone

    from app.memory.compact import Merge, Plan, Supersede, UserReport
    from app.memory.types import MemoryRow

    at = datetime(2026, 10, 1, tzinfo=timezone.utc)

    def row(id, text, kind="story", importance=3):
        return MemoryRow(id, kind, text, (), importance, (), None, at, at, None)

    a, b = row("0b8d1f4e-0000-4000-8000-00000000000a", "The user cut churn by 12 percent."), row("0b8d1f4e-0000-4000-8000-00000000000b", "The user cut churn by 15 percent.")
    minor = row("0b8d1f4e-0000-4000-8000-00000000000c", "The user likes oat milk.", "episode", 1)
    plan = Plan(merges=(Merge((a, b), "The user cut churn by 15 percent."),), supersedes=(Supersede(a, b),), drops=(minor,), groups=2)
    report = UserReport(groups=2, merges=1, merged=2, supersedes=1, drops=1, followups=1)
    return [(report, plan), (UserReport(), Plan())]


def test_compact_is_a_dry_run_by_default_and_prints_counts_only(capsys, monkeypatch):
    from app.tools import compact as tool

    monkeypatch.delenv("CI", raising=False)
    applied = []
    assert tool.main([], run=lambda apply: applied.append(apply) or _compaction_results()) == 0
    out = capsys.readouterr().out
    assert applied == [False]
    assert "user 1: 2 groups (0 too big), 1 merges (2 memories), 1 supersedes, 1 drops, 1 follow-ups (0 settled), 0 refused, 0 skipped" in out
    assert "user 2: 0 groups" in out and "dry run: nothing written" in out
    assert "churn" not in out and "oat milk" not in out and "0b8d1f4e" not in out
    assert tool.main(["--apply"], run=lambda apply: applied.append(apply) or []) == 0
    assert applied[-1] is True and "applied" in capsys.readouterr().out


def test_compact_show_prints_proposed_text_and_is_refused_under_ci(capsys, monkeypatch):
    from app.tools import compact as tool

    monkeypatch.delenv("CI", raising=False)
    assert tool.main(["--show"], run=lambda apply: _compaction_results()) == 0
    out = capsys.readouterr().out
    assert "The user cut churn by 12 percent." in out and "The user likes oat milk." in out
    monkeypatch.setenv("CI", "true")
    ran = []
    assert tool.main(["--show"], run=lambda apply: ran.append(apply) or []) == 2
    assert ran == [] and "CI" in capsys.readouterr().out


def test_a_failing_user_is_skipped_and_the_run_exits_1(capsys, monkeypatch):
    from app.tools import compact as tool

    monkeypatch.delenv("CI", raising=False)
    results = [RuntimeError("rate limited"), *_compaction_results()]
    assert tool.main([], run=lambda apply: results) == 1
    out = capsys.readouterr().out
    assert "user 1: failed (RuntimeError)" in out and "user 2: 2 groups" in out


def test_errors_print_their_type_never_their_message(capsys, monkeypatch):
    from app.tools import compact as tool

    monkeypatch.delenv("CI", raising=False)
    assert tool.main([], run=lambda apply: [ValueError("The user cried about Sprout")]) == 1
    assert tool.main(["--show"], run=lambda apply: [ValueError("The user cried about Sprout")]) == 1
    out = capsys.readouterr().out
    assert "ValueError" in out and "cried" not in out

    def broken(apply):
        raise ConnectionError("password=hunter2 host=db")

    assert tool.main([], run=broken) == 1
    out = capsys.readouterr().out
    assert "ConnectionError" in out and "hunter2" not in out


def test_compact_show_lists_follow_ups(capsys, monkeypatch):
    from datetime import datetime, timezone

    from app.memory.compact import FollowUp, Plan, UserReport
    from app.tools import compact as tool

    monkeypatch.delenv("CI", raising=False)
    at = datetime(2026, 11, 10, 14, tzinfo=timezone.utc)
    plan = Plan(due=(FollowUp("p1", "Velloway Analytics", at),), settled=(FollowUp("p2", "Corvid Labs", at),))
    assert tool.main(["--show"], run=lambda apply: [(UserReport(followups=1, settled=1), plan)]) == 0
    out = capsys.readouterr().out
    assert "follow-up: Velloway Analytics (2026-11-10)" in out and "settled: Corvid Labs (2026-11-10)" in out


def test_a_run_compacts_only_users_active_in_the_last_week(monkeypatch, capsys):
    import contextlib
    from datetime import datetime, timedelta, timezone

    from app.memory import store
    from app.tools import compact as tool

    asked = []
    monkeypatch.setattr(tool, "load_job_settings", lambda: type("S", (), {"database_url": "db"})())
    monkeypatch.setattr(store, "connect", lambda url, **kwargs: contextlib.nullcontext("conn"))
    monkeypatch.setattr(store, "compaction_users", lambda conn, active_since=None, schema="public": asked.append(active_since) or [])
    before = datetime.now(timezone.utc)
    assert tool.run_all(False) == []
    assert "database: remote" in capsys.readouterr().out  # "db" isn't an address on this machine
    (since,) = asked
    assert before - timedelta(days=7, seconds=5) <= since <= datetime.now(timezone.utc) - timedelta(days=7)


# ---------- --production: the tools that can read the production database, only when asked ----------


def _spy_on_production(monkeypatch, tool) -> list[str]:
    events = []
    monkeypatch.setattr(tool, "use_production_database", lambda: events.append("production"))
    return events


@pytest.mark.parametrize(("flags", "expected"), [([], ["work"]), (["--production"], ["production", "work"])])
def test_compact_uses_production_only_when_asked(monkeypatch, flags, expected):
    from app.tools import compact as tool

    events = _spy_on_production(monkeypatch, tool)
    assert tool.main(flags, run=lambda apply: events.append("work") or []) == 0
    assert events == expected


@pytest.mark.parametrize(("flags", "expected"), [([], ["work"]), (["--production"], ["production", "work"])])
def test_extract_sessions_uses_production_only_when_asked(monkeypatch, capsys, flags, expected):
    events = _spy_on_production(monkeypatch, extract_sessions)
    job, _, _ = _job_waiting_on_one_session()
    settings = types.SimpleNamespace(database_url="postgresql://u:pw@db.example.com/postgres")
    monkeypatch.setattr(extract_sessions, "load_settings", lambda: events.append("work") or settings)
    monkeypatch.setattr(extract_sessions, "ExtractionJob", types.SimpleNamespace(build=lambda settings, tuning: job))
    assert extract_sessions.main(["--dry-run", *flags]) == 0
    out = capsys.readouterr().out
    assert events == expected
    assert "database: remote" in out and "pw" not in out  # so a run without --production can't pass for one with it


@pytest.mark.parametrize(("flags", "expected"), [([], ["work"]), (["--production"], ["production", "work"])])
def test_ttfa_report_uses_production_only_when_asked(monkeypatch, flags, expected):
    from app.tools import ttfa_report

    events = _spy_on_production(monkeypatch, ttfa_report)
    monkeypatch.setattr(ttfa_report, "load_session", lambda session: events.append("work") or [])
    assert ttfa_report.main(["--session", "aff96a67", *flags]) == 0
    assert events == expected


def test_ttfa_report_wants_a_session_with_production(monkeypatch, capsys):
    from app.tools import ttfa_report

    events = _spy_on_production(monkeypatch, ttfa_report)
    with pytest.raises(SystemExit) as stopped:
        ttfa_report.main(["--production"])  # the turn log is a file on this machine, not a database
    assert stopped.value.code == 2 and events == [] and "--session" in capsys.readouterr().err


def test_a_session_report_says_which_database_it_read_and_never_its_address(monkeypatch, capsys):
    import psycopg

    from app import config
    from app.tools import ttfa_report

    def refuse(url):
        raise psycopg.OperationalError(f"connection to {url} failed")

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:pw@db.example.com/postgres")
    monkeypatch.setattr(psycopg, "connect", refuse)
    with pytest.raises(SystemExit, match="Couldn't read the session: OperationalError"):
        ttfa_report.load_session("aff96a67")
    out = capsys.readouterr().out
    assert "database: remote" in out and "pw" not in out
    monkeypatch.setattr(config, "ENV_FILE", config.ENV_FILE.with_name("does-not-exist.env"))
    monkeypatch.delenv("DATABASE_URL")
    with pytest.raises(SystemExit, match="DATABASE_URL is not set"):
        ttfa_report.load_session("aff96a67")
