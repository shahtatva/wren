# Crisis First (D01) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A crisis line always reaches Wren, even when it's said over Wren's own speech. Wren's answer always tells the user to call or text nine eight eight, in every mode.

**Architecture:** The fix has two layers.

1. **The turn pipeline** (`turn.py`, which voice, typed text and POST /turn all share) answers any message that matches the crisis pattern with one fixed line. That turn has no retrieval and no model call. If a mock interview is running, Wren steps out of it first.
2. **The voice session** (`session.py`) checks for a crisis before the echo, backchannel and room filters that can drop words. It skips only words that repeat a run of Wren's recent words, in Wren's order (`said_by_wren`), so Wren's own voice coming back through the speakers can't trigger it.

**Tech Stack:** Python 3.14, the FastAPI WebSocket voice session, pytest.

**Spec:** The design decisions below (the owner's calls, 2026-12-17), plus D01 and D15 of the 2026-12-09 code review (`logs/code-review-2026-12-09/report.md`, which is git-ignored, so local only).

## Design decisions (owner, 2026-12-17)

1. **Crisis first.** In the voice session, the crisis check runs before every filter that can drop words while Wren speaks or has just finished speaking.
2. **One exception: Wren's own words, in Wren's order.** Without it, a reply that says "suicide" would interrupt itself when the microphone picks it up, and could loop. The existing echo test (`is_echo`) only checks that every word is one Wren said, in any order. That would still drop "I want to die" whenever Wren's reply happened to contain those four words. The in-order test (`said_by_wren`) doesn't.
3. **The code says nine eight eight, every time.** It's one fixed line, not model output, so nothing can fail (D15), garble the number or leave it out:

   > I'm really glad you told me. Please call or text nine eight eight now, any time, day or night. If you need help right away, call nine one one. Is there someone you trust you can reach right now?

   - It says "If you need help right away" rather than the persona card's "If you're in danger right now". The reason: "I'm in danger right now" matches the crisis pattern.
   - The line must never match the pattern, even if Nova-3 mishears "you" as "I" when it hears Wren through the speakers. Otherwise a misheard echo could set the line off again.
4. **Half open.** This fix is a floor, not the crisis workflow. The rest is listed under "Left open" for the better workflow (spec feature 7).

## Global Constraints

- **Branch:** work on `crisis-first`, off master. Never commit `web/.vercelignore` (the owner's uncommitted line) or any `.env`.
- **Commits:** every commit message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- **One pipeline:** no new dependency. Text mode and voice mode keep sharing `run_turn` (CLAUDE.md).
- **The fixed line** follows wren-voice: "nine eight eight" and "nine one one" written as words, and one question, at the end.
- **Latency logs:** time to first audio is still logged on every turn.
  - A crisis turn is marked in `TurnTiming.switch`: `"crisis"`, or `"step_out:crisis"` during a mock.
  - `ttfa_report` leaves crisis turns out of its figures, as it already does for the mute line. A fixed line would make the figures look faster than they are.
- **Tests:** `pytest` from `voice/` with `voice/.venv` active. Before merge, also run `WREN_DB_TESTS=1 pytest` from `voice/` and `pytest evals/tests` from the repo root.

## Review Focus

1. **Wren's own reply containing "suicide", heard back in Wren's order, must not interrupt Wren** (Task 2, `test_wrens_own_words_about_a_crisis_heard_back_never_interrupt_it`).
2. **A one-word mishearing of the crisis line's echo must not start a loop.** At worst it gets one more crisis line, never a loop: the line can't match the pattern, even with "you" heard as "I" (Task 1, `test_the_crisis_line_names_988_and_never_matches_the_crisis_pattern`).
3. **A crisis line made entirely of Wren's words, but not in Wren's order, must interrupt.** For example, "I want to die" over "I want to hear how it went first. That's a hill to die on." (Task 2, `test_a_crisis_over_an_echo_heavy_reply_interrupts_after_a_page_pause` and the no-pause test).
4. **A crisis said in the two seconds after Wren finishes (the echo tail) must become a turn**, even when every word was in Wren's reply (Task 2, `test_a_crisis_in_the_echo_tail_becomes_a_turn`).
5. **A crisis typed, or sent to POST /turn, during a mock** gets the same line. The mock steps out and can be picked back up, with no model call (Task 1, `test_a_crisis_in_role_steps_out_and_gets_the_crisis_line` and `test_post_turn_answers_a_crisis_with_the_crisis_line`).

## Left open, for the better workflow

- **Crisis words the pattern doesn't catch** (for example "I can't go on") still depend on the persona card. A failed model call there still says "Could you say that again?" That's the rest of D15.
- **No crisis mode across turns.** The next turn is the model's again, guided by the persona card. Crisis words right after a crisis line get a shorter line (`CRISIS_AGAIN_LINE`, 2026-12-19), but nothing else carries the crisis forward.
- **The next session's opener** doesn't know a crisis came up.
- **Resources outside the US** are still an open question in `docs/spec.md`.
- **Job stories that name suicide or self-harm** ("I built the suicide prevention hotline routing") get the fixed line, and step out of a mock. Accepted as an edge case (owner, 2026-12-18).
- **Spoken crisis words can miss the pattern.** In the owner's live check (2026-12-18), Nova-3 heard "I want to die" as "I do die.", and a pause split it into "I want to" and "to die." as two turns. The persona card answers these, in the fixed line's words since 2026-12-18. For later: check across a split turn, or Nova-3 keyterms.

---

### Task 1: Wren answers every crisis with the nine eight eight line

**Files:**
- Modify: `voice/app/turn.py`
  - The fixed lines and instructions, about lines 87-124.
  - `_turn`, lines 568-576.
  - `_wren`, lines 661-662.
  - The module docstring, lines 13-16 and 35-42.
- Modify: `voice/app/tools/ttfa_report.py`, lines 50-52.
- Test: `voice/tests/test_turn.py`, `voice/tests/test_turn_http.py`, `voice/tests/test_tools.py`.

**Interfaces:**
- **Produces:**
  - `CRISIS_LINE: str` in `app.turn`. It replaces `CRISIS_FALLBACK`, which is removed.
  - `_crisis(convo: Conversation, timing: TurnTiming) -> AsyncIterator[Spoken]`.
  - `TurnTiming.switch` set to `"crisis"`, or to `"step_out:crisis"` when a mock was on.

- [ ] **Step 1: Write the failing tests**

In `test_turn.py`, import `CRISIS_LINE` instead of `CRISIS_FALLBACK`, and `is_crisis` from `app.mock`:

```python
def test_the_crisis_line_names_988_and_never_matches_the_crisis_pattern():
    assert CRISIS_LINE == (
        "I'm really glad you told me. Please call or text nine eight eight now, any time, day or night."
        " If you need help right away, call nine one one. Is there someone you trust you can reach right now?"
    )
    for heard in (CRISIS_LINE, CRISIS_LINE.replace("you", "I")):  # Nova-3 hearing it back, even misheard
        assert not is_crisis(heard)

@pytest.mark.parametrize("text", ["I want to die.", "I keep thinking about killing myself."])
def test_a_crisis_gets_the_crisis_line_with_no_model_call_or_retrieval(text):
    # conversation(), ScriptedChat() with no replies, and a retrieve stub that records its calls
    assert out == [CRISIS_LINE] and out[0].mock is None
    assert chat.calls == 0 and retrieve_calls == [] and timing.switch == "crisis"

def test_a_crisis_in_role_steps_out_and_gets_the_crisis_line():
    convo = in_mock(2)
    out, chat, timing, _ = step_out_turn(convo, "I keep thinking about killing myself.")
    assert out == ["Stepping out.", "It's me again.", CRISIS_LINE] and out[0].switch and out[-1].mock is None
    assert chat.calls == 0 and timing.switch == "step_out:crisis"
    assert (convo.mock.on, convo.mock.resumable, convo.mock.last_step_out) == (False, True, "crisis")

def test_a_crisis_while_a_mock_is_paused_leaves_the_mock_alone():
    # paused_at_question_2(): mock off, resumable, last_step_out "ai"
    assert out == [CRISIS_LINE] and convo.mock.last_step_out == "ai" and timing.switch == "crisis"
```

Update the existing tests:

- **`test_a_crisis_reply_that_fails_twice_still_gives_real_help`:** delete it. Keep its "Are you a bot?" half as `test_any_other_step_out_that_fails_twice_asks_again`, which asserts `out[-1] == RETRY_LINE`.
- **`test_a_crisis_mention_in_role_gets_wren_and_no_debrief`:** delete it. The new mock test covers it.
- **`test_after_a_crisis_the_mock_leaves_wrens_prompt`:** replace its first assertion ("Don't debrief" in the first call's prompt) with `assert chat.calls == 0`, and keep the rest.
- **`test_a_done_mock_ends_and_a_crisis_one_can_pick_back_up`:** leave it as it is. It must still pass.

In `test_turn_http.py`, add `test_post_turn_answers_a_crisis_with_the_crisis_line`, modeled on the file's existing POST /turn tests. Posting `"I want to die."` streams `CRISIS_LINE` as the reply, and the chat stub is never called.

In `test_tools.py`, extend the mute-line test so that `summarize` also leaves out records whose `switch` is `"crisis"` or `"step_out:crisis"`.

- [ ] **Step 2: Run the tests to check they fail**

Run: `pytest tests/test_turn.py tests/test_turn_http.py tests/test_tools.py -q` (from `voice/`)
Expected: FAIL with `ImportError: cannot import name 'CRISIS_LINE'`.

- [ ] **Step 3: Implement**

- **`CRISIS_LINE`:** add it in `turn.py`, with the exact text above, and remove `CRISIS_FALLBACK`.
- **`_turn`:** before the mock check, add `if user_text is not None and is_crisis(user_text): return _crisis(convo, timing)`. Import `is_crisis` from `app.mock`.
- **`_crisis`, when a mock is on:**
  - Set `convo.mock = replace(mock, on=False, resumable=True, last_step_out="crisis")`.
  - Set `timing.switch = "step_out:crisis"`.
  - Yield `_switch_lines(STEP_OUT)`.
- **`_crisis`, otherwise:** set `timing.switch = "crisis"`.
- **`_crisis`, then in both cases:** yield `Spoken(CRISIS_LINE)`.
- **Remove what's now dead.** The `"crisis"` reason can no longer reach `_interview`, because `_turn` answers it first. So remove:
  - the `CRISIS` instruction;
  - the `"crisis"` key in `_INSTRUCTIONS`;
  - `"crisis"` in `_RESUMABLE`;
  - in `_wren`, the `CRISIS_FALLBACK if step_out == "crisis"` branch, which leaves just `RETRY_LINE`.

  Keep `_shown_mock`'s crisis rule. `_crisis` still sets `last_step_out="crisis"`, and the session's rule that a crisis step-out is never undone (`session.py:770`) still reads it.
- **`ttfa_report.summarize`:** skip records whose `switch` is in `("mute", "crisis", "step_out:crisis")`, and keep the comment saying why.
- **Module docstring:** add a short "A crisis" paragraph. Every message the crisis pattern matches gets `CRISIS_LINE` from the code, in every mode, with no retrieval or model call. A running mock steps out first. Drop the docstring's mentions of `CRISIS_FALLBACK` and of answering a crisis through the model.

- [ ] **Step 4: Run the tests to check they pass**

Run: `pytest tests/test_turn.py tests/test_turn_http.py tests/test_tools.py tests/test_mock.py -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add voice/app/turn.py voice/app/tools/ttfa_report.py voice/tests/test_turn.py voice/tests/test_turn_http.py voice/tests/test_tools.py
git commit -m "Answer every crisis with the nine eight eight line, by code, in every mode"
```

### Task 2: Crisis first in the voice session (D01)

**Files:**
- Modify: `voice/app/voice/bargein.py`. Add `said_by_wren`.
- Modify: `voice/app/voice/session.py`
  - `_on_stt`, lines 499-518.
  - The comment at line 82.
- Test: `voice/tests/test_bargein.py`, `voice/tests/test_session.py`.

**Interfaces:**
- **Consumes:** `CRISIS_LINE` from Task 1, in tests only.
- **Produces:**
  - `said_by_wren(text: str, wren_recent: str) -> bool` in `app.voice.bargein`.
  - `_user_crisis(text: str, wren_recent: str) -> bool`, private to `session.py`.

- [ ] **Step 1: Write the failing tests**

In `test_bargein.py`:

```python
def test_said_by_wren_needs_wrens_words_in_wrens_order():
    reply = "I want to hear how it went first. That's a hill to die on."
    assert said_by_wren("how it went first", reply)
    assert said_by_wren("How it went, first.", reply)  # case and punctuation don't count
    assert not said_by_wren("I want to die", reply)  # every word is Wren's, but not in its order
    assert not said_by_wren("", reply)
```

In `test_session.py`:

- **The reply under test.** Use the echo-heavy reply `ECHO_HEAVY = ["I want to hear how it went first. ", "That's a hill to die on. "]`.
- **The setups.** Model the page-pause tests on `test_barge_in_confirmed_cancels_and_trims_history`. Model the no-pause test on `test_a_crisis_over_wren_interrupts_without_a_page_pause`, which uses `room_session` and `speaking_turn_2`.

The tests:

- **`test_a_crisis_over_an_echo_heavy_reply_interrupts_after_a_page_pause`:**
  - Wren speaks `ECHO_HEAVY`. The page sends `barge_in`.
  - `stt.emit(final("I want to die.", 0.1, 0.9))` gives `interrupt` for turn 2.
  - After silence, a `user_turn` with text `"I want to die."`.
- **`test_a_crisis_over_an_echo_heavy_reply_interrupts_without_a_page_pause`:** the same, but with no `barge_in`. Wren is still speaking, and `interrupt` comes anyway.
- **`test_wrens_own_words_about_a_crisis_heard_back_never_interrupt_it`:**
  - Wren's reply (FakeChat, to a non-crisis message) is `["If you're thinking about suicide, call or text nine eight eight. "]`.
  - The page pauses, and `stt.emit(final("thinking about suicide call or text nine eight eight", 0.1, 0.9))`.
  - No `interrupt` and no `user_turn` within `wire.quiet(0.4)`.
- **`test_a_crisis_in_the_echo_tail_becomes_a_turn`:**
  - Wren's reply `["I want to hear the story you'd die on. "]` plays to its end.
  - Within the echo tail, `stt.emit(final("I want to die.", ...))` gives a `user_turn` with that text.
  - `test_echo_of_the_last_reply_right_after_it_ends_is_dropped` must stay green.

- [ ] **Step 2: Run the tests to check they fail**

Run: `pytest tests/test_bargein.py tests/test_session.py -q -k "said_by_wren or echo_heavy or own_words or echo_tail"`
Expected:
- `said_by_wren`: an ImportError.
- The echo-heavy and echo-tail tests: they time out waiting for `interrupt` or `user_turn`.
- The own-words test: it passes already. It guards the change.

- [ ] **Step 3: Implement**

- **`said_by_wren`:** true when `words(text)` is non-empty and appears as one contiguous run inside `words(wren_recent)`.
- **`_user_crisis(text, wren_recent)`:** `step_out_reason(text) == "crisis" and not said_by_wren(text, wren_recent)`.
- **In `_on_stt`, the echo-tail check:** `if is_echo(text, self._recent_wren) and not _user_crisis(text, self._recent_wren): return`.
- **In `_on_stt`, speaking or paused:**
  - Compute `crisis = _user_crisis(text, reply.full_text())` first.
  - The backchannel return becomes `if not crisis and not control and not is_interruption(...)`.
  - The no-page-pause return becomes `if self.state == "speaking" and not crisis and not control`.
- **Leave the thinking-state gate (line 520) as it is.** It already lets a crisis through, and existing tests cover it.
- **Update the comment at line 82** to say: Wren's own words in Wren's order are dropped, even a crisis. Anything else that is a crisis gets through.

- [ ] **Step 4: Run the tests to check they pass**

Run: `pytest tests/test_bargein.py tests/test_session.py -q`, then the full suites from Global Constraints.
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add voice/app/voice/bargein.py voice/app/voice/session.py voice/tests/test_bargein.py voice/tests/test_session.py
git commit -m "Let a crisis said over Wren through, unless it's Wren's own words in order (D01)"
```

## After the tasks

- **Review:** a fresh reviewer checks the whole branch before merge. Because it touches the crisis boundary, this review isn't optional.
- **Merge, push and deploy** are the owner's calls. Render redeploys `voice/` from master. `web/` doesn't change.
- **The owner's live check**, after the deploy:
  - On /talk, type a phrase the pattern matches. Expect the fixed line.
  - Then, while Wren is talking, say the phrase out loud. Wren should stop and say the line.
  - The timing panel (`?debug=1`) should show `switch: crisis`.
