# End-of-Turn Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Wren stops talking over the owner's thinking pauses in a check-in. When it does start too soon, the words the owner says over it are no longer lost.

**Architecture:** Two changes, options A and B, chosen by the owner on 2026-12-19.

- **A** raises one `Tuning` default. In a check-in, after words that sound finished, the speaking gate goes from 0.8 s to 1.5 s.
- **B** changes when a page pause resumes. The session tracks, on the server clock, how far Nova-3's finals have transcribed the audio. A pause holds until those finals cover the owner's latest voice. It still ends at `pause_cap_s` (2.5 s).

**Tech Stack:**
- Python 3.14 and the FastAPI WebSocket voice session (`voice/`), tested with pytest.
- The Playwright browser checks in `web/e2e/`.

**Spec:**
- [listening controls design](../specs/2026-12-10-listening-controls-design.md): the speaking gate, under "The numbers".
- [voice loop design](../specs/2026-10-16-voice-loop-design.md): "Barge-in: stop fast, then confirm".
- The owner's decision below.

## Design decisions (owner, 2026-12-19)

The spoken browser check (`session_e2e.py --mode voice`) failed 3 of 3 runs on master, and 1 of 2 runs before D01. Its sample pauses about 1.0 s after "with Dolan.". Nova-3 closes that with a period, so the words sound finished and get the 0.8 s check-in gate. Then two things go wrong:

- **Wren starts too soon.** The reply goes out about 0.9 s after the last word, during the pause.
- **The page pauses Wren for "scheduled for Thursday", and the server gets those words late.** It waits `confirm_window_s` (1.2 s) for them, but Nova-3's words for that speech arrive about 1.25 s after it starts. There are two outcomes:
  - The words lose the race. The server resumes Wren, and the words then arrive while Wren is speaking with no page pause. They're dropped as the room's ("ignored words while Wren spoke: no pause from the page"). The 2026-12-09 runs did this.
  - The words win. They become a turn of their own, and Wren answers a fragment.

The decisions:

1. **A: the check-in gate after words that sound finished goes from 0.8 s to 1.5 s.**
   - The listening-controls design set 0.8 s and said to re-tune it from real pauses.
   - The owner's sessions from 2026-12-11 to 12-19 hold 14 mid-turn pauses (`pauses_ms`), with a median of 1.33 s. 12 are over 0.8 s, 10 are 1.5 s or less, and 4 run 2.6 to 3.0 s.
   - With the query rewrite gone (eafe73e), a reply with memory on is ready about 1.2 to 1.35 s after the last word. So most turns wait about 0.15 to 0.3 s more.
   - Unchanged: the gate after words that sound unfinished (2.0 s), the mock gates and every think hold.
   - These pauses only count a turn where the owner went on before Wren spoke. A longer pause became a barge-in and isn't in the data. So re-tune again after another week of pauses.
2. **B: a page pause waits for Nova-3's words for the owner's voice.**
   - The pause holds until Nova-3's finals cover the owner's latest voice, as well as until they're quiet. A pause that gets no final still ends at `pause_cap_s` (2.5 s).
   - B never shortens a pause. `confirm_window_s` (1.2 s) stays the least a pause lasts.
   - Words that arrive during a pause are judged when they arrive, as they are today. That covers a crisis, a request to stop listening, an interruption, a backchannel and echo.
3. **Not now: C**, joining words that come in Wren's first second or so to the turn before them. It's only worth doing if turns still split after A and B (see "Left open").

## Global Constraints

- **Branch:** work on `end-of-turn`, off master at eafe73e. The plan file is the branch's first commit.
  - Never commit `web/.vercelignore` (the owner's uncommitted line) or any `.env`.
- **Commits:** every commit message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- **The owner approved A and B only.** CLAUDE.md asks for a plan before changes to the voice loop. Anything beyond A and B, such as C or other timing values, goes back to the owner.
- **These values stay as they are:**
  - `speak_checkin_unfinished_s` (2.0 s), `speak_mock_s` (2.0 s) and `speak_mock_unfinished_s` (3.0 s)
  - every think hold
  - `confirm_window_s` (1.2 s) and `pause_cap_s` (2.5 s)
- **These still skip the gate:** typed turns, the opening, a crisis and "stop listening".
- **A crisis comes first.** B delays only a resume, never words.
- **Time to first audio** is still logged on every voice turn. `gate_wait_ms` shows how much of it was the gate.
- **No memory evals.** Nothing here touches extraction, retrieval, ranking or embeddings, which is the memory-evals skill's scope.
- **No new dependency, no schema change, no user-facing copy.**
- **Tests:**
  - Run `pytest` from `voice/`. On this machine that's `.venv/Scripts/python -m pytest`.
  - Before merge, also run `WREN_DB_TESTS=1 pytest` from `voice/`, and `pytest evals/tests` from the repo root.
- **Browser checks run with memory off.** Use a `WREN_DEV_USER_ID` that isn't in `auth.users`, because the dev database is production's. `voice/app/config.py` loads `.env` with `override=False`, so a variable set for the process wins.

## Review Focus

1. **Speech-to-text hangs up during a pause.** No words can come, so the pause must resume once the owner is quiet, not at the cap. Test: Task 2, `test_a_pause_stops_waiting_for_words_when_speech_to_text_hangs_up`.
2. **A reconnect after voice the old stream never transcribed.** Deepgram's clock restarts at zero, and words for the old stream's audio never come. A later pause must not wait for them. Test: Task 2, `test_after_speech_to_text_reconnects_a_pause_doesnt_wait_for_the_old_streams_words`.
3. **Words that turn out to be a backchannel or echo.** The filters drop them before the endpoint sees them, but they still end the wait, so the pause resumes then, not at the cap. Test: Task 2, `test_a_pause_resumes_once_its_words_turn_out_to_be_a_backchannel`.
4. **Nova-3 sends no final for the voice.** This happens in a noisy room where the silence detector never sends Finalize, or when a message is lost. The pause still ends at `pause_cap_s`. Test: Task 2, `test_a_pause_whose_words_never_come_ends_at_the_cap`.
5. **Deepgram's real windows.** `through` is Deepgram's `start + duration`. If the window of a final returned after Finalize stopped short of the audio sent, every pause would run to the cap.
   - The parser test checks the message shape (Task 2, Step 1).
   - What a live window covers shows only in the browser. In Task 3, a barge-in's `resume` should come well before 2.5 s.

## Left open, for the owner

- **The spec's check-in target for time to first audio** is p50 ≤ 1.0 s and p95 ≤ 1.5 s (`docs/spec.md`).
  - With a 1.5 s gate, Wren's voice can't start sooner than 1.5 s after a spoken check-in turn that sounds finished.
  - The listening-controls design kept 1.0 s for check-ins on purpose, and gave mocks their own target.
  - The owner decides between two options:
    1. Give spoken check-ins their own target.
    2. Keep the target and report the gate apart. `gate_wait_ms` already shows the gate's share.
- **C (joining words that come in Wren's first second or so)**, only if turns still split after A and B.
- **A one-word continuation over Wren** ("Thursday.") still counts as a backchannel and is dropped. The two-word rule in `bargein.py` is unchanged.
- **Pauses over 1.5 s after words that sound finished** (4 of the 14, at 2.6 to 3.0 s) still get talked over in a check-in.

---

### Task 1: A longer check-in gate after words that sound finished

**Files:**
- Modify: `voice/app/voice/tuning.py` (`speak_checkin_s`, and the comment above the gates)
- Modify: `web/e2e/session_e2e.py` (`QUIET_AFTER_S`)
- Modify: `docs/superpowers/specs/2026-12-10-listening-controls-design.md`
  - the "Check-in" row of the table in "The numbers", and its "Check-in, finished" bullet
  - the two lines that put the cost of a wrong "unfinished" at 1.2 s
- Modify: `docs/superpowers/specs/2026-10-16-voice-loop-design.md` (step 4 of "How the policy decides")
- Test: `voice/tests/test_session.py`

**Interfaces:**
- Produces: `Tuning().speak_checkin_s == 1.5`. Nothing changes shape.

- [ ] **Step 1: Write the failing test.** Put it after `test_owner_voice_during_the_gate_merges_without_the_page_seeing_it`. Add `from app.voice.tuning import Tuning` to the imports.

```python
def test_a_one_second_pause_after_a_finished_sounding_sentence_keeps_the_floor():
    # The browser sample: about a second's pause after "with Dolan.", which Nova-3 closes with a period, so the words
    # sound finished. The owner's real mid-turn pauses ran a median 1.33 s (14 of them, 2026-12-11 to 12-19).
    chat = FakeChat([OPENING, ["never heard"], ["Thursday with Dolan, got it."]])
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
```

- [ ] **Step 2: Run it.**
  - Run: `.venv/Scripts/python -m pytest tests/test_session.py -k one_second_pause -q`, from `voice/`.
  - Expected: FAIL at the first `assert not`. At 0.8 s, turn 2's `user_turn` and `segment` reach the page.

- [ ] **Step 3: Set `speak_checkin_s: float = 1.5` in `voice/app/voice/tuning.py`.** Add one comment line above the gates with the evidence: the median of 1.33 s over 14 pauses, and that 0.8 s covered 2 of them and 1.5 s covers 10 (2026-12-19).

- [ ] **Step 4: Run the test again.**
  - Run: the Step 2 command.
  - Expected: PASS.

- [ ] **Step 5: Move the browser check and the docs to 1.5 s.**
  - `web/e2e/session_e2e.py`: set `QUIET_AFTER_S = 1.3`. Its comment says the check-in gate after words that sound finished is 1.5 s, with 0.2 s of slack. The slack covers Nova-3's word timing and the page's own onset detection: once a ready reply waits at the gate, its voice lands right on 1.5 s.
  - The listening-controls design:
    - The table row becomes `| Check-in | 0 s | 0.8 s | 1.5 s | 2.0 s |`.
    - The "Check-in, finished" bullet becomes "**1.5 s** (0.8 s until 2026-12-19)", followed by the evidence from decision 1 in two sentences.
    - Add a pointer to this plan's "Left open" for the spec target.
    - The cost of a wrong "unfinished" becomes "1.0 s (mock) or 0.5 s (check-in)" in section 2, and "1.0 s at most" in its known-limits line.
  - The voice-loop design, step 4: "check-ins 1.5 and 2.0 s".

- [ ] **Step 6: Run the whole voice suite.**
  - Run: `.venv/Scripts/python -m pytest -q`, from `voice/`.
  - Expected: all pass.

- [ ] **Step 7: Commit.**

```bash
git add voice/app/voice/tuning.py voice/tests/test_session.py web/e2e/session_e2e.py docs/superpowers/specs/2026-12-10-listening-controls-design.md docs/superpowers/specs/2026-10-16-voice-loop-design.md
git commit -m "Wait 1.5 s after a check-in sentence that sounds finished: the owner's pauses ran a median 1.33 s"
```

### Task 2: A page pause waits for Nova-3's words

**Files:**
- Modify: `voice/app/voice/events.py` (`Transcript`)
- Modify: `voice/app/voice/stt.py` (`parse_stt`)
- Modify: `voice/app/voice/session.py`
  - `__init__`, `_connect_stt`, `_on_stt` and `_tick`
  - new methods `_note_final` and `_words_pending`
  - the module docstring
- Modify: `voice/app/voice/tuning.py` (the comments on `confirm_window_s` and `pause_cap_s`)
- Modify: `docs/superpowers/specs/2026-10-16-voice-loop-design.md`: the three places that say when a pause ends (the room-noise rule list, the turn table's "Not confirmed" row, and "Confirm with words")
- Test: `voice/tests/test_deepgram.py` and `voice/tests/test_session.py`

**Interfaces:**
- Produces: `Transcript.through: float | None = None`.
  - It says where the audio this result covers ends, in audio seconds (Deepgram's `start + duration`, past any quiet after the last word).
  - A final has transcribed everything before it.
  - `None`, which only tests leave it as, means the end of the last word.
- Produces, private to the session:
  - `VoiceSession._finals_at: float`: the server time up to which Nova-3's finals cover the audio.
  - `VoiceSession._words_pending() -> bool`

- [ ] **Step 1: Write the failing parser test** in `voice/tests/test_deepgram.py`. The fixture `results()` has `start` 1.0 and `duration` 2.5.

```python
def test_parse_results_report_where_their_window_ends():
    with_words = parse_stt(results("Sprout moved my screen.", [(1.1, 1.4), (1.5, 2.9)]))
    without = parse_stt(results("", [], is_final=True))
    assert with_words.through == 3.5 and without.through == 3.5  # past the last word's end at 2.9
```

In the three tests that compare whole `Transcript`s, add `through=3.5` to the expected value: `test_parse_results_uses_last_word_end`, `test_parse_marks_results_that_came_from_finalize` and `test_parse_results_without_words_falls_back_to_the_window`.

- [ ] **Step 2: Run them.**
  - Run: `.venv/Scripts/python -m pytest tests/test_deepgram.py -q`.
  - Expected: FAIL. `Transcript` has no `through`.

- [ ] **Step 3: Add the field, and have the parser fill it.**
  - Add `through: float | None = None` to `Transcript` in `events.py`, after `from_finalize`, with the comment from Interfaces.
  - In `parse_stt`, set it from the message's own `start` plus `duration`, whether or not there are words.

- [ ] **Step 4: Run them again.**
  - Run: the Step 2 command.
  - Expected: PASS.

- [ ] **Step 5: Write the failing session tests.** Put them after `test_a_pause_holds_through_the_gaps_between_words`, with this helper first. Add `import math` to the imports.

```python
def finalized(text: str = "", start: float = 0.0, end: float = 0.0) -> Transcript:
    """Deepgram's answer to the session's Finalize: a final whose window runs past all the audio sent so far."""
    return Transcript(text, True, False, start, end, from_finalize=True, through=math.inf)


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
```

- [ ] **Step 6: Run them.**
  - Run: `.venv/Scripts/python -m pytest tests/test_session.py -k "words_of_speech or turn_out_to_be or never_come" -q`.
  - Expected: all three FAIL.
    - The first two fail at `assert not [... "resume"]`, because the pause resumes once the owner is quiet, before the words.
    - The third fails at the elapsed-time assertion.

- [ ] **Step 7: Make a pause wait for the words.** All in `session.py`:
  - `__init__`: `self._finals_at = 0.0`.
  - `_note_final(t: Transcript) -> None` maps `t.through` (or `t.end` when `through` is `None`) to the server clock with `self.timeline.arrival_of`, and raises `self._finals_at` to it. It never lowers it, and it skips a `None` arrival.
  - `_on_stt`: call `_note_final` for every final Transcript, as its first statement, before the mute check and before every filter. Words the filters drop still settle the wait.
  - `_words_pending() -> bool`: `self.you.last_at is not None and self.you.last_at > self._finals_at`. That's when the owner's voice was last heard (200 ms of it, the page's onset rule) after the audio Nova-3 has finalized.
  - `_tick`: a pause resumes when this holds.

    ```python
    self.state == "paused" and reply is not None and paused_for >= tuning.confirm_window_s
    and ((quiet and not self._words_pending()) or paused_for >= tuning.pause_cap_s)
    ```

    `quiet` is `not self.you.clear_within(now, tuning.vad_silence_ms / 1000)`, as today.

- [ ] **Step 8: Run the three tests, then the whole file.**
  - Run: the Step 6 command, then `.venv/Scripts/python -m pytest tests/test_session.py -q`.
  - Expected: the three pass.
    - `test_a_pause_holds_through_the_gaps_between_words` fails, because it now waits for words up to its 5 s cap.
    - `test_a_pause_holds_while_the_user_is_still_talking` and `test_pauses_extend_the_playback_deadline` may pass only by reaching the 2.5 s cap.
  - In all three of those tests, add `stt.emit(finalized())` after the silence and before waiting for `resume`. It stands for Deepgram's answer to the Finalize that the silence makes the session send, with no words in the murmur. Ledger it as a ruling.
  - Run the file again. Expected: all pass.

- [ ] **Step 9: Write the tests for the two cases where no words can come.**

```python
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
```

- [ ] **Step 10: Run them.**
  - Run: `.venv/Scripts/python -m pytest tests/test_session.py -k "hangs_up or old_streams" -q`.
  - Expected: both FAIL with a timeout waiting for `resume`. Each pause waits for words up to the 5 s cap.

- [ ] **Step 11: Make the wait end when no words can come.**
  - `_words_pending` returns `False` while `self.stt is None`.
  - `_connect_stt` sets `self._finals_at = clock.now()` right after `self.timeline.reset()`. Words for the old stream's audio never come.

- [ ] **Step 12: Run them again.**
  - Run: the Step 10 command.
  - Expected: PASS.

- [ ] **Step 13: Update the comments and the design.**
  - **The session docstring:** after "Barge-in pauses fast in the browser and is confirmed here with real words.", add "A pause holds until the owner is quiet and Nova-3's finals cover their voice, since the words can come after the voice stops, but never past the cap without words."
  - **The `_tick` comment** on resuming says the same.
  - **The `tuning.py` comments:**
    - `confirm_window_s` becomes "the least a paused barge-in waits for real words".
    - `pause_cap_s` becomes "a pause ends by then without words, however noisy the room, even if Nova-3's finals never came".
  - **The voice-loop design:**
    - The room-noise rule becomes: "**A pause holds** while the owner's voice continues, counting the gaps between words, then until Nova-3's finals cover that voice, and never past 2.5 s without words."
    - The turn table's "Not confirmed" row: the pause resumes "at least 1.2 s in, once the owner is quiet and Nova-3's finals cover their voice, or at 2.5 s whatever the room".
    - "Confirm with words" becomes: "A pause with no words ends once the owner's voice stops and Nova-3's finals cover it, or at 2.5 s, however noisy the room."

- [ ] **Step 14: Run the whole voice suite.**
  - Run: `.venv/Scripts/python -m pytest -q`, from `voice/`.
  - Expected: all pass.

- [ ] **Step 15: Commit.**

```bash
git add voice/app/voice/events.py voice/app/voice/stt.py voice/app/voice/session.py voice/app/voice/tuning.py voice/tests/test_deepgram.py voice/tests/test_session.py docs/superpowers/specs/2026-10-16-voice-loop-design.md
git commit -m "Hold a page pause until Nova-3's words for the owner's voice are in, still never past the cap"
```

### Task 3: Check it in the browser

**Files:**
- Modify: `docs/superpowers/specs/2026-12-10-listening-controls-design.md` (a dated build note with the results)

**Interfaces:**
- Consumes: Task 1's gate, and Task 2's wait.

- [ ] **Step 1: Start both servers.**
  - The voice server: from `voice/`, with `WREN_DEV_USER_ID` set for the process to a fresh UUID that isn't in `auth.users` (memory off), run `.venv/Scripts/python -m uvicorn app.main:app --port 8000` in the background.
  - The web app: from `web/`, run `npm run dev` in the background.
  - Expected: `http://localhost:8000/health` answers 200, and `http://localhost:3000/talk` loads.

- [ ] **Step 2: Run the spoken session five times.**
  - Run: `voice/.venv/Scripts/python web/e2e/session_e2e.py --mode voice`, from the repo root, five times.
  - Expected: every run passes these checks:
    - "the spoken sentence ends up as one answered turn"
    - "the whole sample is one answered turn"
    - "Wren stayed quiet through the pauses"
  - If a run has a `barge_in`, check the server log for "ignored words while Wren spoke". It must not appear.

- [ ] **Step 3: Run the paused sample twice.**
  - Run: `voice/.venv/Scripts/python web/e2e/session_e2e.py --mode voice --sample evals/audio/paused-checkin.wav --reference "I have a phone screen with Acme on Thursday and I want to practice my opener"`.
  - Expected: every check passes. Its pauses follow words that sound unfinished, so the gate there is still 2.0 s.

- [ ] **Step 4: Run the typed session once, and the barge-in check once.**
  - Run: `voice/.venv/Scripts/python web/e2e/session_e2e.py --mode text`, then `voice/.venv/Scripts/python web/e2e/voice_e2e.py`.
  - Expected: every check passes, including "pauses Wren fast" and "server confirms the interruption".

- [ ] **Step 5: Record the results, stop the servers, and commit.**
  - Add a dated build note to the listening-controls design ("Re-tune, 2026-12-19") with:
    - runs passed out of runs made
    - TTFA, and how much of it was the gate
    - any `barge_in` and how it ended
  - If a run fails, use systematic-debugging. If the cause is a split turn, which is C's territory, report it to the owner instead of fixing it here.

```bash
git add docs/superpowers/specs/2026-12-10-listening-controls-design.md
git commit -m "Record the browser checks for the 1.5 s check-in gate and the pause that waits for words"
```

## After the tasks

1. **Final review.** A fresh reviewer on the most capable model reviews the whole branch against this plan, with the Review Focus list.
2. **Fixes.** Fix what it finds, or bring the owner anything I disagree with.
3. **Test suites.** Run all three before merge:
   - `pytest` from `voice/`
   - `WREN_DB_TESTS=1 pytest` from `voice/`
   - `pytest evals/tests` from the repo root
4. **Finishing menu.** Then show the finishing-a-development-branch menu. Don't merge, push or deploy without the owner's go-ahead: Render deploys master on every push.
5. **Live-check steps for the owner**, in PowerShell syntax. Include:
   - a thinking pause mid-sentence in a check-in
   - a cough while Wren talks, which should resume well before 2.5 s
   - talking over Wren
