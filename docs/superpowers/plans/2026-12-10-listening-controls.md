# Listening Controls Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Wren waits through the owner's thinking pauses without answering later than today, and the owner can mute the mic with a visible button or by saying "stop listening".

**Architecture:**
- **Two clocks.** A turn still commits early (think), but its reply reaches the page only once the owner has been quiet for a mode- and wording-dependent gate (speak). Until then, the existing `_continue` merge path absorbs resumed speech.
- **Mute.** A whole-message "stop listening" is caught in code. The server mutes, tells the page, and says one fixed line. The page gets a quiet Mute button beside the bird.

**Tech Stack:** Python 3.14 with FastAPI (`voice/`), pytest with the fakes in `voice/tests/voice_fakes.py`. Next.js 16 and React (`web/`), with `node --test`. Playwright e2e in `web/e2e/`. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-10-listening-controls-design.md`. It replaces `docs/superpowers/plans/2026-10-19-end-of-turn-gaps.md`: Task 2 below is that plan's task 1, revised for review 22's P1, and its task 2 is dropped.

## Global Constraints

**Latency:**
- TTFA for check-ins: p50 at most 1,000 ms and p95 at most 1,500 ms on the bench, memory off.
- TTFA for mocks: p50 at most 2,000 ms and p95 at most 3,000 ms (design decision 2).
- Barge-in: playback pauses within 300 ms of the user's first sound. The page side is unchanged.

**Timing values** (design, section 3):

| | Think hold, finished | Think hold, unfinished | Gate, finished | Gate, unfinished |
| --- | --- | --- | --- | --- |
| Check-in | 0 s | 0.8 s | 0.8 s | 2.0 s |
| Mock | 0.6 s | 1.2 s | 2.0 s | 3.0 s |

`utterance_end_wait_s` = 1.0 s.

**What can end or change a turn:**
- Only voice that's clearly the owner's (`ClearVoice`) cancels a waiting reply.
- Room words never become, or join, a user turn.
- Echo and backchannels never become, or join, a user turn.

**What skips the gate and the think hold:** typed turns, the opening, any text where `step_out_reason(text) == "crisis"`, and any text where `wants_mute(text)`.

**Unchanged rules:**
- Every turn still logs its timing record (`log_turn` and `turns.jsonl`).
- Text mode runs the same pipeline as voice (CLAUDE.md).

**Copy:**
- Every user-facing string and prompt line goes through the `wren-voice` skill.
- After a prompt change, run `python -m app.tools.samples --group checkin --runs 3`.

**Process:**
- Work on a branch. Don't merge, push or deploy without the owner's go-ahead.
- Show the owner the plan before the voice-loop tasks start.

**Environment (Windows):**
- Run the voice tests with the main checkout's `voice/.venv`.
- e2e:
  - Both servers must run with memory off (a throwaway `WREN_DEV_USER_ID`, because the dev database is production's).
  - Pass `ALLOWED_ORIGINS=http://localhost:3000` in the server's process env.
  - Keep the machine awake, because Modern Standby freezes runs.

## Review Focus

1. **A reply that's ready only after its gate has passed** must go out at once, with no added wait. Task 4: `test_a_slow_reply_goes_out_as_soon_as_it_is_ready`.
2. **The socket closing while a ready reply waits at the gate** must save the owner's words, and nothing of Wren's. Task 4: `test_closing_during_the_gate_saves_only_the_owners_words`.
3. **A crisis line that sounds unfinished** ("I want to die and") gets no think hold and no gate. Task 3: `test_a_crisis_line_gets_no_think_hold`. Task 4: `test_a_crisis_line_skips_the_gate`.
4. **A typed "stop listening" while Wren speaks, or while an interviewer has the floor:**
   - It interrupts Wren and mutes.
   - The line is Wren's, not the interviewer's.
   - The mock stays on.
   Task 8: `test_typed_stop_listening_mid_reply_mutes`, `test_stop_listening_in_a_mock_keeps_the_mock`.
5. **Unmute after the idle pause or a mute.** The page's `Vad` starts fresh, so a stale "speaking" can't fire a barge-in onset. Task 9: `test_unmute_resets_the_vad`.

---

### Task 1: Measure pauses, and take baselines

**Files:**
- Modify: `voice/app/voice/metrics.py` (`TurnTiming`), `voice/app/voice/session.py` (`_continue`, `_commit`, `_start_reply`), `voice/app/tools/ttfa_report.py`
- Test: `voice/tests/test_metrics.py`, `voice/tests/test_session.py`, `voice/tests/test_tools.py`

**Interfaces:**
- Produces:
  - `TurnTiming.pauses_ms: list[int]` (default empty), carried in `record()` as `"pauses_ms"`.
  - `VoiceSession._prefix_pauses: list[int]`.
  - `ttfa_report.pause_summary(turns: list[dict]) -> dict` (`count`, `p50`, `p90`).
  - `ttfa_report.main(["--session", "<uuid>"])`.

- [ ] **Step 0: Record baselines before any change.** Write the numbers in `logs/listening-controls/ledger.md`, which git ignores.
  - Run `cd voice && python -m app.tools.bench --barge-in` with memory off and the server up. Record TTFA p50 and p95.
  - Run `python web/e2e/session_e2e.py --mode voice` three times. Record each check's pass or fail.
  - Run `python web/e2e/voice_e2e.py` once. Record each check's pass or fail.
- [ ] **Step 1: Write the failing tests**
  - `test_record_carries_pauses`: `TurnTiming(turn=2, mode="checkin", input="voice", pauses_ms=[1200, 900]).record()["pauses_ms"] == [1200, 900]`.
  - `test_a_merged_turn_records_the_pause_it_absorbed` (test_session):
    1. A `speaking_session` with `hang_before={1}`.
    2. Commit `final("Can you help me tighten my", 0.1, 0.9)`, then send 15 `LOUD` frames, then `final("tell me about yourself?", 1.0, 1.6)`.
    3. Turn 3's `metrics` message has `pauses_ms` of length 1, with a value of at least 0.
  - `test_pause_summary`: `pause_summary([{"pauses_ms": [1000, 2000]}, {"pauses_ms": [3000]}, {}]) == {"count": 3, "p50": 2000, "p90": 3000}`.
- [ ] **Step 2: Run them and see them fail.** Run `cd voice && pytest tests/test_metrics.py tests/test_session.py tests/test_tools.py -k "pauses or pause_summary" -v`. Expected: FAIL (no field, no function).
- [ ] **Step 3: Implement.**
  - **In `_continue`:** append `round((clock.now() - reply.timing.speech_end) * 1000)` to `self._prefix_pauses` when `speech_end` is set, after first extending it with `reply.timing.pauses_ms`.
  - **In `_start_reply`:** a turn built from a prefix takes `pauses_ms = self._prefix_pauses` and resets the list. The reset happens wherever `_prefix` is reset.
  - **In `ttfa_report`:** print a line `pauses before resuming: n, p50, p90 ms`.
  - **Add `--session <uuid>`:** read that session's `transcript` from `public.sessions` with `DATABASE_URL`, in a read-only transaction. Collect each turn's `metrics`, then report as for `turns.jsonl`. Never print the connection string.
- [ ] **Step 4: Run them and see them pass.** Same command. Expected: PASS. Then run `cd voice && pytest -q`: all pass.
- [ ] **Step 5: Commit.** "Record the pauses a merged turn absorbed, and report them"

### Task 2: Don't commit while the silence detector hears speech (K9)

**Files:**
- Modify: `voice/app/voice/endpoint.py` (`EndOfTurn`), `voice/app/voice/tuning.py`, `voice/app/voice/session.py` (`__init__`, `_on_stt`)
- Test: `voice/tests/test_endpoint.py`, `voice/tests/test_session.py`

**Interfaces:**
- Produces:
  - `EndOfTurn.on_transcript(t, now, speaking: bool = False)`
  - `EndOfTurn.on_utterance_end(e, now, speaking: bool = False)`
  - `Tuning.utterance_end_wait_s: float = 1.0`
  - `EndOfTurn.__init__(..., utterance_end_wait_s: float = 1.0)`

- [ ] **Step 1: Write the failing tests.**
  - **In test_endpoint**, the four tests of the October plan's task 1, step 1 (`docs/superpowers/plans/2026-10-19-end-of-turn-gaps.md`), with the same values:
    - `test_a_candidate_end_waits_while_the_user_is_speaking_again`
    - `test_utterance_end_waits_while_the_user_is_still_speaking`
    - `test_utterance_end_commits_after_the_wait_if_speech_never_stops`
    - `test_new_words_cancel_an_utterance_end_wait`
  - **In test_session:** `test_a_final_that_arrives_after_speech_resumed_does_not_split_the_turn`, from that plan's step 5.
- [ ] **Step 2: Run them and see them fail.** Run `cd voice && pytest tests/test_endpoint.py tests/test_session.py -k "speaking_again or still_speaking or never_stops or cancel_an_utterance or does_not_split" -v`. Expected: FAIL (unexpected keyword).
- [ ] **Step 3: Implement.**
  - **While `speaking`:**
    - A candidate end returns `None` and keeps the finals buffered.
    - `on_utterance_end` sets `_deadline = now + utterance_end_wait_s` and returns `None`.
  - **In `_on_stt`:** pass `speaking=self.vad.speaking`.
  - **Review 22's P1:** `speaking` gates only these two commit points. It never touches `_on_audio`'s `_continue` branch, so `test_resumed_speech_while_thinking_merges_before_any_words_arrive` stays green unchanged.
  - Update `endpoint.py`'s module docstring.
- [ ] **Step 4: Run them and see them pass.** Run `cd voice && pytest -q`. Expected: all pass, including `test_resumed_speech_while_thinking_merges_before_any_words_arrive`.
- [ ] **Step 5: Commit.** "Don't end a turn while the silence detector hears speech"

### Task 3: Does it sound finished? Think holds by wording

**Files:**
- Modify: `voice/app/voice/endpoint.py`, `voice/app/voice/tuning.py`, `voice/app/voice/session.py` (`__init__`, `_start`, `_finish`), `voice/tests/voice_fakes.py` (`FAST`)
- Test: `voice/tests/test_endpoint.py`, `voice/tests/test_session.py`, `voice/tests/test_voice_config.py`

**Interfaces:**
- **Consumes:** Task 2's `EndOfTurn` signature.
- **Produces:**
  - `sounds_unfinished(text: str, *, mock: bool = False) -> bool`, in `endpoint.py`.
  - `EndOfTurn(hold_for: Callable[[str], float], utterance_end_wait_s: float = 1.0)`. This replaces `hold_s`. The callable gets the buffered text and returns the think hold.
  - `Tuning` fields, with the values from Global Constraints:
    - `think_checkin_s`, `think_checkin_unfinished_s`, `think_mock_s`, `think_mock_unfinished_s`
    - `speak_checkin_s`, `speak_checkin_unfinished_s`, `speak_mock_s`, `speak_mock_unfinished_s`
  - `Tuning.think_hold_s(mode: str, unfinished: bool) -> float`
  - `Tuning.speak_after_s(mode: str, unfinished: bool) -> float`
  - Removed: `hold_checkin_s`, `hold_mock_s`, `hold_s(mode)`.
  - `VoiceSession._think_hold(text: str) -> float`: 0.0 for crisis or `wants_mute` text, else `tuning.think_hold_s(self.convo.turn_mode, sounds_unfinished(text, mock=...))`.
    - `wants_mute` comes from Task 7. Until then, the crisis check only.

- [ ] **Step 1: Write the failing tests.**
  - `test_sounds_unfinished` (parametrized):
    - **True:**
      - "I have a phone screen with"
      - "and the hardest part was"
      - "So we mapped every answer to the"
      - "I was going to, um"
      - "Thursday, and"
      - "because"
      - "it was..."
    - **False:**
      - "I have a phone screen with Acme on Thursday."
      - "What questions do you have for me?"
      - "Yes."
      - "That's what I'd bring to the team."
    - **Mock rule:** `sounds_unfinished("So the", mock=True)` is True, and `sounds_unfinished("Yes, I did.", mock=True)` is False. A short answer counts only when it ends on an unfinished word.
  - `test_tuning_holds_and_gates`:
    - `Tuning().think_hold_s("checkin", False) == 0.0`
    - `Tuning().think_hold_s("mock", True) == 1.2`
    - `Tuning().speak_after_s("checkin", False) == 0.8`
    - `Tuning().speak_after_s("mock", True) == 3.0`
  - `test_an_unfinished_final_waits_the_think_hold` (test_endpoint):
    1. `EndOfTurn(lambda text: 0.8 if text.endswith("with") else 0.0)`.
    2. A `from_finalize` final "I have a screen with" at now 1.0 returns `None`.
    3. `poll(1.7)` returns `None`, and `poll(1.81)` commits it.
  - `test_a_crisis_line_gets_no_think_hold` (test_session):
    1. With think holds of 5 s in the session's tuning, `final("I want to die and", 0.1, 0.9)` with `from_finalize`.
    2. `user_turn` turn 2 arrives within 0.5 s.
- [ ] **Step 2: Run them and see them fail.** Run `cd voice && pytest tests/test_endpoint.py tests/test_voice_config.py tests/test_session.py -k "unfinished or holds_and_gates or think_hold" -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - The word lists and rules are design section 2, verbatim.
  - The mock short-answer rule: fewer than 4 words and ending on a word from the lists.
  - `EndOfTurn._candidate_end` calls `hold_for(" ".join(self._finals))`.
  - Delete the `endpoint.hold_s = …` lines in `_start` and `_finish`. `hold_for` reads `convo.turn_mode` on each call.
  - `FAST` sets all eight think and speak fields to 0.0, and keeps every other field.
- [ ] **Step 4: Run them and see them pass.** Run `cd voice && pytest -q`. Expected: all pass. The old hold-0.7 test in test_endpoint becomes a `hold_for` test with the same values.
- [ ] **Step 5: Commit.** "Hold a turn longer only when its words sound unfinished"

### Task 4: The speaking gate

**Files:**
- Modify: `voice/app/voice/session.py` (`Reply`, `_start_reply`, `_generate`, `_speak`, `_finish`, plus a new `_reply_send` and `_release`), `voice/app/voice/metrics.py`
- Test: `voice/tests/test_session.py`

**Interfaces:**
- **Consumes:** `Tuning.speak_after_s`, `sounds_unfinished` and `VoiceSession._think_hold` from Task 3.
- **Produces:**
  - `Reply.speak_at: float | None`: the server-clock time the gate opens. `None` means no gate.
  - `Reply.released: bool`.
  - `Reply.outbox: list[dict | bytes]`.
  - `TurnTiming.unfinished: bool | None`, `TurnTiming.speak_after_ms: int | None` and `TurnTiming.gate_wait_ms: int | None`, all in `record()`.
  - `VoiceSession._reply_send(reply: Reply, message: dict | bytes) -> None` (async).
  - `VoiceSession._release(reply: Reply) -> None` (async).

- [ ] **Step 1: Write the failing tests.** Each uses `speaking_session` with a tuning that sets `speak_checkin_s=0.8` and `speak_checkin_unfinished_s=2.0`, with every other gate and hold at 0. Times are on the fake clock or `wire` timeouts.
  - **`test_a_ready_reply_waits_for_the_gate`:**
    1. Commit `final("I have a screen on Thursday.", 0.1, 0.9)`.
    2. No `user_turn` and no `segment` within `wire.quiet(0.5)`.
    3. Then `user_turn` turn 2, `segment` and audio arrive.
    4. The `metrics` record has `speak_after_ms == 800`, `unfinished is False` and `gate_wait_ms > 0`.
  - **`test_owner_voice_during_the_gate_merges_without_the_page_seeing_it`:**
    1. Commit "I have a screen with", then 15 `LOUD` frames 0.5 s later, then `final("Acme on Thursday.", 1.4, 2.0)`.
    2. The page never sees `user_turn` turn 2, nor `reply_end` turn 2.
    3. `user_turn` turn 3 has the text "I have a screen with Acme on Thursday.".
  - **`test_a_slow_reply_goes_out_as_soon_as_it_is_ready`:**
    1. A FakeChat that hangs 1.5 s before its first token.
    2. `user_turn` and the first audio arrive within 0.3 s of the hang ending: no extra wait.
    3. `gate_wait_ms == 0`.
  - **`test_typed_turns_and_the_opening_skip_the_gate`:**
    - The opening's audio arrives with no gate wait.
    - A `user_text` gets its `user_turn` within 0.2 s.
  - **`test_a_crisis_line_skips_the_gate`:** "I want to die" spoken gets `user_turn` within 0.3 s, even with gates of 5 s.
  - **`test_room_talk_during_the_gate_cancels_nothing`:**
    1. During the gate, send frames at the room's learned level (the room-noise helpers in test_session), with no words.
    2. The reply is released normally, with no `continued` outcome.
    3. Room words during the gate are Task 5's D05 test.
  - **`test_closing_during_the_gate_saves_only_the_owners_words`:**
    1. Close the socket while a ready reply waits.
    2. The saved records are the one user turn, with no Wren turn.
    3. This one may already pass: it pins the behavior through the change.
- [ ] **Step 2: Run them and see them fail.** Run `cd voice && pytest tests/test_session.py -k "gate or slow_reply or skip_the_gate" -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - **`_start_reply` sets `speak_at`:**
    - `self.timeline` arrival of `speech_end` plus `speak_after_s(turn_mode, unfinished)`, for spoken turns.
    - `None` for typed turns, the opening, crisis text and mute text.
    - A `user_turn` goes into the outbox, not to the socket, when `speak_at` is set.
  - **Every message the reply sends** goes through `_reply_send`:
    - `mock`, `segment`, audio frames, `segment_end` and the first-audio `metrics`.
    - Released: `_send` directly.
    - Not released and `clock.now() >= speak_at`: `_release` first.
    - Otherwise: append to `outbox`.
  - **`_generate` waits for the gate:** after each segment's text-to-speech ends, if the reply still isn't released, sleep until `speak_at`, then `_release`. That way a whole first segment's audio is buffered and goes out at once.
  - **`_release`:** sets `released`, sends the outbox in order, sets `timing.first_audio_sent` when the first audio frame actually leaves, and sets `gate_wait_ms` (release time minus the first outbox entry's time, or 0).
  - **State stays `thinking` until `first_audio_sent`**, so `_continue` covers the gate.
  - **In `_finish`, a reply that was never released:**
    - `continued` or `interrupted` sends only `metrics`: no `interrupt`, no `reply_end`.
    - `failed` releases first (`user_turn`), then sends the error as today.
- [ ] **Step 4: Run them and see them pass.** Run `cd voice && pytest -q`. Expected: all pass. Existing tests keep their timing, because `FAST` gates are 0, so `speak_at` is at most "now" and `_reply_send` sends at once.
- [ ] **Step 5: Commit.** "Let Wren think during a pause, and speak only after the gate"

### Task 5: Fix what the longer thinking window exposes (D05, D09)

**Files:**
- Modify: `voice/app/voice/session.py` (`_on_stt`, `_start_reply`, `_continue`, `_tick`, `_shutdown`), `voice/app/voice/endpoint.py` (`on_transcript`)
- Test: `voice/tests/test_session.py`, `voice/tests/test_endpoint.py`. The review's repro tests in `logs/code-review-2026-12-09/repro/` and `verify/D05-*.json` and `D09-*.json` give the exact sequences.

**Interfaces:**
- Produces: `PREFIX_RESUME_S = 1.5` in `session.py`. It's how long a continued turn waits for words after resumed voice before it's answered on its own, and it covers Nova-3's lag of about 1 s.

- [ ] **Step 1: Write the failing tests.**
  - **`test_a_room_backchannel_while_thinking_does_not_cancel_the_reply` (D05 a):**
    1. A reply is thinking, with the speaking gate at 0.8 s.
    2. `final("Yeah.")` arrives with no owner voice in the last `heard_you_s`.
    3. No new `user_turn` besides the released turn 2, and the reply completes.
  - **`test_a_commit_while_thinking_merges_instead_of_interrupting`:**
    1. The owner's voice is heard, then a second commit arrives while turn 2 is thinking.
    2. Expect `reply_end` turn 2 `continued` (or nothing, if unreleased), never `interrupt`.
    3. The next `user_turn` holds both texts.
  - **`test_an_empty_final_clears_a_stale_interim` (test_endpoint):**
    1. `interim("hmm")`, then `final("")`.
    2. `has_words()` is False.
  - **`test_a_cough_after_a_commit_still_gets_an_answer` (D09):**
    1. Commit "Sprout moved my screen".
    2. 15 `LOUD` frames (continued), `interim("hmm")`, `final("")`, then 2 s of silence.
    3. `user_turn` turn 3 "Sprout moved my screen" arrives within 3 s.
  - **`test_closing_with_a_pending_prefix_saves_it`:**
    1. As above, but close the socket before the deadline.
    2. The persisted records include the user's "Sprout moved my screen".
- [ ] **Step 2: Run them and see them fail.** Run `cd voice && pytest tests/test_session.py tests/test_endpoint.py -k "backchannel_while_thinking or merges_instead or stale_interim or cough_after or pending_prefix" -v`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - **In `_on_stt`, thinking state:** a transcript with no `real_words` and no `_heard_you(now)` returns before the endpoint.
  - **In `_start_reply`:** when the current reply is thinking with no audio sent, and the new turn is spoken, call `_continue`, not `_interrupt`.
  - **`on_transcript`:** clear `_interim` on every final.
  - **`_continue`:** arm `_prefix_deadline = now + PREFIX_RESUME_S`. VAD start and new words already defer it.
  - **`_shutdown`:** when `_prefix` is set, add it as a user turn and persist it before `close_session`.
- [ ] **Step 4: Run them and see them pass.** Run `cd voice && pytest -q`. Expected: all pass.
- [ ] **Step 5: Commit.** "Keep room backchannels and coughs from stalling or splitting a turn"

### Task 6: A paused sample, and honest e2e checks

**Files:**
- Create: `voice/app/tools/paused_sample.py`, `evals/audio/paused-checkin.wav`
- Modify: `web/e2e/session_e2e.py` (adds `--sample`, `--reference` and two checks), `web/e2e/voice_e2e.py` (`build_mic` level), `CLAUDE.md` ("Commands")
- Test: the e2e runs themselves, plus `voice/tests/test_tools.py` for the sample builder's silence lengths

**Interfaces:**
- **Consumes:** `app.tools.bench.synthesize(text, key, model)`.
- **Produces:**
  - `paused_sample.build(parts: list[str | float], key: str, model: str) -> bytes`: 16 kHz mono 16-bit WAV. A string is spoken, and a float is that many seconds of quiet room noise.
  - `python -m app.tools.paused_sample` writes `evals/audio/paused-checkin.wav` from `PAUSED_CHECKIN = ["I have a phone screen with", 0.6, "Acme on Thursday, and", 1.4, "I want to practice my opener."]`.

- [ ] **Step 1: Write the failing test.** `test_paused_sample_inserts_the_pauses`, with `synthesize` monkeypatched to return 0.5 s of tone: `build(["a", 0.6, "b"], …)` lasts 1.6 s plus or minus 20 ms.
- [ ] **Step 2: Run it and see it fail.** Run `cd voice && pytest tests/test_tools.py -k paused_sample -v`. Expected: FAIL (no module).
- [ ] **Step 3: Implement.**
  - **The builder.** Resample to 16 kHz as `session_e2e.py` does for `sample.wav`.
  - **`session_e2e.py --sample PATH --reference TEXT`:** default `sample.wav` and its reference. Two new checks:
    - "the whole sample is one answered turn": exactly one user line, with WER at most 25% against the reference.
    - "Wren stayed quiet through the pauses": no Wren audio on the page's clock before the sample's last word plus 0.8 s.
  - **`voice_e2e.py` (design decision 6):** `build_mic` scales the interruption clip to the question clip's RMS.
  - **`CLAUDE.md`:** document `--sample` and the tool.
- [ ] **Step 4: Run and verify.**
  - Run `cd voice && pytest tests/test_tools.py -v`. Expected: PASS.
  - Generate the wav with `python -m app.tools.paused_sample`.
  - With both servers up: run `python web/e2e/session_e2e.py --mode voice --sample evals/audio/paused-checkin.wav --reference "I have a phone screen with Acme on Thursday and I want to practice my opener"` three times. Expected: both new checks PASS 3 of 3.
  - Run `python web/e2e/voice_e2e.py`. Expected: "pauses Wren fast" PASS.
  - Record every run in the ledger.
- [ ] **Step 5: Commit.** "Add a paused sample and check that Wren waits through it". Include the wav.

### Task 7: Catch "stop listening"

**Files:**
- Create: `voice/app/voice/controls.py`
- Test: `voice/tests/test_controls.py`

**Interfaces:**
- **Consumes:** `app.mock._CRISIS`. Import it as is: don't copy the pattern.
- **Produces:** `wants_mute(text: str) -> bool`.

- [ ] **Step 1: Write the failing tests** (parametrized):
  - **True:**
    - "Stop listening."
    - "Wren, stop listening."
    - "Okay, stop listening to me for now."
    - "Can you stop listening?"
    - "Please don't listen."
    - "Mute."
    - "Mute yourself."
    - "Could you mute the mic?"
    - "Go on mute."
    - "Turn the mic off."
    - "Turn off the mic please."
    - "I want you to stop listening."
    - "Stop hearing me."
  - **False:**
    - "Why am I not able to mute you?"
    - "Are you still listening?"
    - "So I cannot stop you from listening, I don't want to."
    - "I learned to stop listening to the noise and focus."
    - "Pause."
    - "Stop."
    - "Stop the interview."
    - "I want to stop listening to my thoughts and die." (crisis first)
- [ ] **Step 2: Run them and see them fail.** Run `cd voice && pytest tests/test_controls.py -v`. Expected: FAIL (no module).
- [ ] **Step 3: Implement.**
  - It's a whole-message regex, using the opener and trailer shapes of `_PLAIN_STOP` in `app/mock.py`.
  - The core phrases and request forms are design section 8, verbatim.
  - It returns False first when `_CRISIS.search(text)`.
  - Wire it into `VoiceSession._think_hold` (Task 3) and the gate's skip list (Task 4).
- [ ] **Step 4: Run them and see them pass.** Run `cd voice && pytest -q`. Expected: all pass.
- [ ] **Step 5: Commit.** "Recognize a request to stop listening"

### Task 8: The server mutes on request

**Files:**
- Modify: `voice/app/voice/session.py` (`_commit`, `_on_user_text`, `_generate`, `_tick`, plus a new `_mute_on_request`), `voice/app/voice/metrics.py` (nothing new beyond `switch`)
- Test: `voice/tests/test_session.py`

**Interfaces:**
- **Consumes:** `wants_mute` (Task 7), `_reply_send` and `_release` (Task 4).
- **Produces:**
  - `MUTED_LINE = "Okay, I've stopped listening. Tap Unmute when you want to talk again."` in `session.py`. It's final only after a wren-voice pass in this task.
  - `Reply.fixed: str | None`: when set, `_generate` speaks it as one Wren segment (`Spoken` with `mock=None`, `switch=False`) instead of calling `run_turn`.
  - The server message `{"type": "mic", "on": False, "reason": "asked"}`.
  - The `voice` message reason `"muted"`.
  - `timing.switch == "mute"`.

- [ ] **Step 1: Write the failing tests.**
  - **`test_spoken_stop_listening_mutes`:**
    1. Commit "Stop listening."
    2. Expect, in order:
       - `{"type": "mic", "on": false, "reason": "asked"}`
       - `user_turn` with that text
       - a `segment` whose text is `MUTED_LINE`
    3. No chat call for that turn.
    4. Later `LOUD` frames and `final("hello there")` make no `user_turn` within `wire.quiet(0.5)`.
    5. When the reply ends, `voice` with `available: false` and `reason: "muted"`.
  - **`test_typed_stop_listening_mid_reply_mutes`:**
    1. While turn 2 is speaking, `user_text` "stop listening".
    2. `interrupt` turn 2, then the `mic` message, then the `MUTED_LINE` segment.
  - **`test_stop_listening_in_a_mock_keeps_the_mock`:**
    1. In a session with an interviewer on the floor, commit "Stop listening.".
    2. The segment has no `role`.
    3. `convo.mock.on` is still True.
    4. After `{"type": "mic", "on": true}` and an answer, the interviewer replies (`role: "interviewer"`).
  - **`test_a_question_about_muting_goes_to_the_model`:** "Why can't I mute you?" gets a chat call and no `mic` message.
  - **`test_unmute_by_tap_reconnects_hearing`:** after the mute, the page's `{"type": "mic", "on": true}` brings `voice` with `available: true`, and words become a turn again.
- [ ] **Step 2: Run them and see them fail.** Run `cd voice && pytest tests/test_session.py -k "stop_listening or about_muting or unmute_by_tap" -v`. Expected: FAIL.
- [ ] **Step 3: Implement `_mute_on_request(text, kind)`.** `_commit` and `_on_user_text` call it when `wants_mute(text)`, instead of the normal reply. It runs these steps in order:
  1. Interrupt any reply in flight.
  2. Set `mic_on = False`, and clear the endpoint, `_prefix` and `_prefix_pauses`.
  3. Send the `mic` message.
  4. Start a reply with `fixed=MUTED_LINE` and no gate.
  - The fixed reply saves like any turn (user, then Wren as heard).
  - The ticker's close for a muted mic sends reason `"muted"`.
  - Run the line through the wren-voice checklist and record the final copy in the ledger.
- [ ] **Step 4: Run them and see them pass.** Run `cd voice && pytest -q`. Expected: all pass.
- [ ] **Step 5: Commit.** "Mute the mic when the owner asks, and say so"

### Task 9: The page follows the server's mute, and starts its VAD fresh

**Files:**
- Modify: `web/lib/voice/protocol.ts` (the server `mic` message, and the `voice` reason `"muted"`), `web/lib/voice/client.ts` (`onMessage`, `setMic`, `NOTICES` handling, `ClientEvent`), `web/lib/voice/vad.ts` (`reset()`), `web/app/talk/talk.tsx` (`onEvent`)
- Test: `web/tests/protocol.test.ts`, `web/tests/client.test.ts`, `web/tests/vad.test.ts`

**Interfaces:**
- **Consumes:** the server messages from Task 8.
- **Produces:**
  - `ClientEvent` `{ type: "mic"; on: boolean; reason: "asked" }`
  - `Vad.reset(): void`

- [ ] **Step 1: Write the failing tests.**
  - **`protocol.test.ts`:** `parseServerMessage('{"type":"mic","on":false,"reason":"asked"}')` returns that object. An unknown reason returns null.
  - **`client.test.ts`, `test_server_mute_turns_the_mic_off`:**
    - After the `mic` message, the fake mic's `setEnabled(false)` has been called.
    - No more frames are sent.
    - A `{type: "mic", on: false, reason: "asked"}` event is emitted.
  - **`client.test.ts`, `test_a_muted_voice_message_shows_no_notice`:** `voice` with `available: false, reason: "muted"` emits `hearing: false` and no `notice` event.
  - **`client.test.ts`, `test_unmute_resets_the_vad`:**
    1. Feed loud frames until the Vad reports speaking, then `setMic(false)`, then `setMic(true)`.
    2. The next quiet frame doesn't produce an onset.
    3. `vad.onsetAt` is null.
  - **`vad.test.ts`:** `reset()` returns the detector to its constructed state.
- [ ] **Step 2: Run them and see them fail.** Run `cd web && npm test`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.**
  - The client's `mic` handler sets `micOn`, calls `mic.setEnabled(on)` and emits the event.
  - `setMic(true)` and a `voice` message with `available: true` both call `vad.reset()`.
  - `talk.tsx` sets `micOn` from the event.
- [ ] **Step 4: Run them and see them pass.** Run `cd web && npm test && npm run lint`. Expected: all pass, lint clean.
- [ ] **Step 5: Commit.** "Follow a mute the server makes, and start listening fresh on unmute"

### Task 10: The Mute button, and an honest status line

**Files:**
- Modify: `web/lib/bird-state.ts` (`birdView`, `ACTION`), `web/app/talk/stage.tsx` (a new `MuteButton`, the hint row), `web/app/talk/talk.tsx` (passes `onMute`), the dev board under `web/app/dev/` (a muted tile)
- Test: `web/tests/bird-state.test.ts`, `web/e2e/perch_board_e2e.py`, plus any e2e that names "Turn the mic on" (grep `web/e2e`)

**Interfaces:**
- **Consumes:** `micOn`, `hearing` and `status`.
- **Produces:**
  - `BirdView.mute: { shown: boolean; label: "Mute" | "Unmute" }`
  - `BirdView.hint: string | null`: null while the Mute button shows.
  - `MuteButton({ label, onClick })`.

- [ ] **Step 1: Write the failing tests** in `bird-state.test.ts`. Each replaces today's row for that state.
  - `view("listening", { hearing: false })` gives:
    - status "Not listening"
    - label "Unmute"
    - `mute: { shown: true, label: "Unmute" }`
    - hint null
  - `view("listening", { micOn: false })` gives status "Muted", label "Unmute" and `mute.label` "Unmute".
  - `view("listening")` gives label "Mute" and `mute: { shown: true, label: "Mute" }`.
  - `view("idle")` gives hint "Tap Wren to start" and `mute.shown` false.
  - `view("reconnecting")` gives hint "Tap Wren to reconnect" and `mute.shown` false.
  - `view("listening", { mock: true })` gives `mute.shown` false: the mic button is the control. The hint is "Tap the mic to mute".
- [ ] **Step 2: Run them and see them fail.** Run `cd web && npm test`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - **Labels and status:**
    - Rename the "Turn the mic on" label to "Unmute" (design decision 3), with `ACTION.Unmute`.
    - `stage.tsx`'s `off` check follows the new label.
    - The status is "Not listening" when started, with the mic on but not hearing.
  - **The button:**
    - `MuteButton` uses `QUIET`, `min-h-11`, `MicGlyph` at `size-5` with its slash when the label is "Unmute", and `text-ink-soft` when on, `text-wren` when muted.
    - Its accessible name is its visible text.
    - It sits in the hint's row and calls the same toggle as the bird (`onTalk`).
    - Focus stays on it after a toggle.
  - **Dev board:** add the muted tile.
  - **e2e selectors:** update any that name the old label.
  - **Copy:** "Not listening", "Mute" and "Unmute" go through wren-voice.
- [ ] **Step 4: Verify.**
  - Run `cd web && npm test && npm run lint && npm run build`. Expected: all pass. A `SecurityFatalError` from the build is the known advisories gate: record it, don't work around it.
  - Run `python web/e2e/perch_board_e2e.py`. Expected: all pass.
  - **Look check** at 390×844 and 375×667, light and dark:
    - the button sits under the status line and doesn't push the input out of view
    - the Tab order is Wren, Mute, message, Send
    - the focus ring is visible
- [ ] **Step 5: Commit.** "Add a Mute button beside Wren, and say Not listening when it isn't"

### Task 11: Persona lines for the new controls

Start this task only after branch `live-session-fixes` (fork A's persona lines for today's controls) is merged into this branch's base, or rebased in.

**Files:**
- Modify: `voice/app/prompts/persona.md` (fork A's control lines), `voice/app/tools/samples.py` (scripted turns)
- Test: the prompt tests in `voice/tests/test_turn.py`, then the samples run

**Interfaces:**
- **Consumes:** fork A's persona section on the app's controls.

- [ ] **Step 1: Load the `wren-voice` skill.** Replace fork A's lines with design section 10's three lines, edited under that skill.
- [ ] **Step 2: Add scripted check-in turns** to `samples.py`: "Are you still listening?", "Can you mute yourself?" and "I don't want you listening right now." Skip any that fork A already added.
- [ ] **Step 3: Run the checks.**
  - Run `cd voice && pytest -q`. Expected: all pass, with prompt snapshots updated where they pin the text.
  - Run `python -m app.tools.samples --group checkin --runs 3`.
  - Expected: every reply is true about the controls. It names Mute, Unmute or "stop listening" correctly, never claims Wren isn't listening or has paused itself, asks at most one question, and reads well aloud.
  - Record the replies in the ledger.
- [ ] **Step 4: Commit.** "Tell Wren the truth about its mic controls"

### Task 12: Document, verify the whole branch, and hand over the phone check

**Files:**
- Modify:
  - `docs/superpowers/specs/2026-10-16-voice-loop-design.md`: the "Turn lifecycle" table, and "How the policy decides" steps 0-3.
  - `docs/superpowers/specs/2026-12-10-listening-controls-design.md`: add build notes at the top.
  - `docs/superpowers/plans/2026-10-19-end-of-turn-gaps.md`: add a one-line "Superseded by 2026-12-10-listening-controls" note at the top.

- [ ] **Step 1: Update the voice-loop design.**
  - **Turn lifecycle rows:**
    - thinking (gate closed) → the owner's voice → `_continue`, and the page sees nothing.
    - thinking, gate opens → release `user_turn` and the outbox.
    - any, `wants_mute` → interrupt, mute, say `MUTED_LINE`.
  - **"How the policy decides":**
    - step 2 becomes the think hold by wording
    - a new step 4 is the speaking gate
  - Replace the mode-dependent hold text.
- [ ] **Step 2: Run every suite.**
  - Run `cd voice && pytest -q` and `WREN_DB_TESTS=1 pytest -q`, piping the DB output through `sed -E 's/password=[^ ]+/password=***/g'`.
  - Run `pytest evals/tests` from the repo root.
  - Run `cd web && npm test && npm run lint && npm run build`.
  - Run `python -m app.tools.leak_check`.
  - Expected: all pass. The build's advisories gate, if it fires, is recorded.
- [ ] **Step 3: Check the latency.**
  - Run `cd voice && python -m app.tools.bench --barge-in`, memory off. Expected: TTFA p50 within 100 ms of Task 1's baseline, p50 at most 1,000 ms and p95 at most 1,500 ms.
  - Run `python -m app.tools.ttfa_report`. Expected: the pauses line prints.
- [ ] **Step 4: Run the e2e suites.**
  - `session_e2e.py --mode both` 3 times, with the default sample. Expected: the same or better than the baseline.
  - The paused sample 3 times. Expected: both new checks 3 of 3.
  - `voice_e2e.py` and `perch_board_e2e.py` once each. Expected: all pass.
- [ ] **Step 5: Hand over the owner's phone check.** Write it into the design's build notes:
  1. In a check-in, say "I have a screen with… [one second] Acme on Thursday." Wren waits, and one line shows.
  2. Start a mock. Answer a question with two pauses of about two seconds mid-sentence. The interviewer waits both times.
  3. In the mock, give a short finished answer. The interviewer replies within about two seconds.
  4. Say "stop listening".
     - Wren says it stopped, the status says Muted, and the button says Unmute.
     - Talk, and nothing happens. Type, and Wren answers.
     - Tap Unmute, talk, and Wren hears you.
  5. Tap Mute while Wren is talking. Then tap Wren to unmute.
  6. With the mic on, ask "are you listening?". Wren says yes, truthfully.
  7. Afterwards, run `python -m app.tools.ttfa_report --session <that session's id>` and record the pauses and the gate waits in the ledger, so the decision-1 values can be re-tuned.
- [ ] **Step 6: Commit.** "Document the listening controls and record the checks"
