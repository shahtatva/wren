# Listening controls: patience and mute

Design, 2026-12-10 · For [spec.md](../../spec.md) features 1 (voice with barge-in) and 2 (mock interviews) · Evidence: the owner's live session of 2026-12-10 (`aff96a67`) · Builds on: [voice-loop design](2026-10-16-voice-loop-design.md), [room-noise design](2026-11-06-room-noise-design.md), [Perch UI](2026-11-11-perch-ui-design.md) · Replaces: [end-of-turn gaps plan](../plans/2026-10-19-end-of-turn-gaps.md) · Rules: [CLAUDE.md](../../../CLAUDE.md)

## Build notes (2026-12-11)

Built from [plans/2026-12-10-listening-controls.md](../plans/2026-12-10-listening-controls.md) in twelve tasks on branch `listening-controls`, with a fresh review after Task 4 and after Task 8, and a whole-branch review at the end. The ledger of every call made along the way is kept locally in `logs/listening-controls/ledger.md`, which git ignores.

1. **What shipped.** Everything in this design, with the owner's seven decisions as recommended: the two clocks and the eight timing values (`Tuning`), `sounds_unfinished`, K9, D05 and D09, the four new turn-record fields and `ttfa_report --session`, the paused sample and the e2e checks, `wants_mute` and the server's mute, the page's `mic` message and `Vad.reset()`, the Mute button and "Not listening", and the persona lines.
2. **Where the build differs from this doc.**
   - **The wait for quiet.** A final that arrives while the owner's own voice is heard again waits at most `utterance_end_wait_s` (1 s), like UtteranceEnd. Only the owner's voice holds it, not people nearby, who would otherwise add about a second to every turn.
   - **The user's turn goes out when the gate opens**, even if the reply isn't ready, so the page doesn't say "Listening" past the gate.
   - **"Stop listening" over Wren** mutes without a page pause, and one word ("Mute.") is enough, unless it's Wren's own words heard back. After words of the same turn that sound unfinished, it's the end of an answer, not a request.
   - **While muted**, Deepgram's late words are dropped, except a crisis, which is answered at once. The mic stays off.
   - **The mute line** is "Okay, I've stopped listening. Tap Unmute to talk again, or type to me." The mute command is saved without a mock id, so the interviewer never reads it as an answer.
   - **`Vad.reset()`** keeps what it learned about the room's talkers, as the server does, so Wren can still be paused right after an unmute.
   - **`voice_e2e.py`'s interruption** is three times the question's level in the file. While Wren plays, Chrome turns the mic down about threefold, so that's the question's level as the page hears it. The room-noise rule is unchanged.
3. **Checks** (servers from the branch, memory off through a throwaway dev user).
   - voice `pytest`: 896 passed, 26 skipped. The database tests weren't run on this branch. evals: 56 passed. web: 145 of 145, lint, `tsc` and build clean. Leak check: none of the five keys.
   - Latency bench, check-ins: TTFA p50 1,250 ms and p95 2,172 ms over 6 turns, against 1,346 and 1,835 ms before (one slow model turn sets the p95). Mocks (`--mode mock`): p50 2,099 ms and p95 2,955 ms, against 2,108 and 2,475 ms before. A finished mock sentence can't be answered before its 2.0 s gate, so the mock p50 sits just over the 2.0 s target.
   - The paused sample: both new checks passed in 8 of 8 runs, with Wren's voice 1.1 to 1.8 s after the last word and nothing shown before it. On master they failed 2 of 2: Wren talked over the pauses, and the page showed two or three lines.
   - `session_e2e.py --mode both`, three runs with `sample.wav`: the text session passed every check. The spoken one passed whole once. Twice, the pause after "with Dolan." measured about 0.9 to 1.0 s from Nova-3's word timing, longer than the 0.8 s gate for a sentence that sounds finished. Wren started, the page paused it, and "scheduled for Thursday" was split off once and lost once. Master did the same in 2 of 3.
   - `voice_e2e.py`: all 8 checks, including "pauses Wren fast" (212 ms), which failed on master. `perch_board_e2e.py`: 5 of 5. Look at 390 × 844 and 375 × 667, light and dark: the button sits under the status line, the message box stays in view, and Tab goes Wren, Mute, message, Send, with a ring.
   - Samples (`--group checkin --runs 3`): all 12 replies about the controls were true.
4. **Open, for the owner.**
   - **Re-tune after a week of real pauses.** `ttfa_report --session <id>` reads a session's `pauses_ms`, `unfinished` and gate waits from the database.
   - **A pause of about a second after a finished-sounding phrase** in a check-in still gets talked over, as the sample shows. That's the 0.8 s value working as decided. The pause data says whether to raise it.
   - **Barge-in on a phone.** In Chrome, speech over Wren reaches the page at about a third of its level, and the page's room yardstick learns from the owner's first words. A real barge-in may need a raised voice. Check it in step 5 below.

### The owner's phone check

1. In a check-in, say "I have a screen with…", wait about a second, then say "…Acme on Thursday." Wren waits, and one line shows.
2. Start a mock. Answer a question with two pauses of about two seconds mid-sentence. The interviewer waits both times.
3. In the mock, give a short finished answer. The interviewer replies within about two seconds.
4. Say "stop listening".
   - Wren says it stopped, the status says Muted, and the button says Unmute.
   - Talk, and nothing happens. Type, and Wren answers.
   - Tap Unmute, talk, and Wren hears you.
5. Tap Mute while Wren is talking. Then tap Wren to unmute. Also try cutting in on Wren at a normal speaking level.
6. With the mic on, ask "are you listening?". Wren says yes, truthfully.
7. Afterwards, run `python -m app.tools.ttfa_report --session <that session's id>` from `voice/`, and record the pauses and the gate waits, so the timing values can be re-tuned.

## Re-tune (2026-12-19)

Built from the [end-of-turn plan](../plans/2026-12-19-end-of-turn.md) on branch `end-of-turn`. That plan's "Design decisions" has the evidence and the owner's calls.

1. **What changed.**
   - The check-in gate after words that sound finished went from 0.8 s to 1.5 s.
   - A page pause now holds until Nova-3's finals cover the owner's voice, not only until they're quiet. It still ends at 2.5 s without words.
   - During a pause, once the owner is quiet, the session sends `Finalize` itself if the silence detector hasn't. The final review found that steady room talk can keep the detector from ever hearing quiet. Without this, a cough over Wren in a café would have held Wren silent to the 2.5 s cap, where it used to end at 1.2 s.
2. **Browser checks**, on servers from the branch with memory off. Runs 4 and 5 of the first batch don't count: the machine slept mid-batch and lost DNS. Runs 6 and 7 replaced them.
   - **`session_e2e.py --mode voice` with `sample.wav`, five valid runs.**
     - "The spoken sentence ends up as one answered turn" passed 5 of 5. On master it failed 3 of 3 (2026-12-19).
     - "Wren stayed quiet through the pauses" passed 5 of 5. Wren's voice started 1.97 to 2.11 s after the last word, and no run had a barge-in.
     - "The whole sample is one answered turn" passed 3 of 5. In the other 2, Nova-3 heard "I have a" as "Our" (WER 30%). That's speech-to-text accuracy: each of those turns was still one line, with every later word in it.
     - TTFA was 1,504 to 1,543 ms, with memory off, so nearly all of it is the gate.
     - The fake mic's timing check ("the page heard the sample when expected") failed in runs 6 and 7, at 17.2 and 16.9 s against 14.7 ± 2 s. It has failed on and off since 2026-11-12, and it doesn't measure turn-taking.
   - **The paused sample, two runs.** Every turn-taking check passed, with WER 0%, and Wren's voice started 1.64 to 1.72 s after the last word. Run 1 failed only the fake mic's timing check.
   - **`--mode text`:** 25 of 25.
   - **`voice_e2e.py`:** 8 of 8, including "pauses Wren fast" (209 ms) and "server confirms the interruption".
   - **The server log** has no "ignored words while Wren spoke" in any run.
   - **After the final review's fix** (the pause sends its own `Finalize`):
     - `voice_e2e.py` passed 8 of 8.
     - A sixth spoken run passed every turn-taking check. Wren's voice started +2.02 s after the last word.
     - Its words missed again: Nova-3 heard "Recruiter screening with Tolan", dropping "I have a".
   - **Master (eafe73e), three spoken runs right after, on the same machine:**
     - Nova-3 dropped "I have a" and heard "Tollin" in all 3. The misses at the start of the sample come from speech-to-text and the fake mic, not this branch.
     - 2 of the 3 runs lost "scheduled for Thursday" entirely. That's the drop this branch fixes. The branch lost it in none of its six spoken runs.
3. **Deepgram's windows, probed directly.** A final returned after `Finalize` reaches exactly the audio sent: 4.50 s after speech, and 6.00 s after quiet only, as an empty final. So a pause's wait ends with Deepgram's answer to the session's `Finalize`.
   - In the same probe, the spoken final's last word ended at 3.84 s, but its window ran to 4.45 s. That's why the wait reads the window's end (`Transcript.through`), not the last word's.
4. **Not covered in the browser.** No run had a false barge-in, so a pause resuming after words that don't count wasn't seen live. The session tests cover it. The owner's next live check should include a cough while Wren talks: Wren should carry on well before 2.5 s.

## Why

After a live session on 2026-12-10 the owner reported two problems with how Wren listens.

1. **Wren takes the floor during a thinking pause.** "I'm a person who sometimes takes a break while speaking. Wren directly started saying again, so I didn't get a chance to take a second and answer." This happened mostly in the mock interview.
2. **There's no way to tell Wren to stop listening.** Saying so did nothing. Only a tap on the bird mutes, and the owner wants a visible mute button as well: "a tap on Wren and a tap on a mute button."

The second problem has a worse side. Wren's prompt says nothing about the app's controls, so the model made them up. With the mic on, Wren said "I'm not listening unless you type" (turns t35 and t37), "I'll pause now" (t31), and "The interface you're using doesn't include a mute control" (t29). Telling someone you aren't listening while you are breaks trust. Fork A's persona lines (branch `live-session-fixes`) fix the claims for today's controls. This design changes the controls themselves.

## What the session shows

All numbers come from the turn metrics saved in `sessions.transcript` for session `aff96a67` (41 saved turns, 8.5 minutes).

**When Wren spoke.** These are the 15 spoken check-in turns Wren answered:

| Stage | Median | Range |
| --- | --- | --- |
| Last word → turn committed (`endpoint_ms`) | 482 ms | 361-892 ms |
| Retrieval (`retrieval_ms`) | 498 ms | 403-911 ms |
| Committed → first audio (`turn_to_audio_ms`) | 1,162 ms | 933-1,844 ms |
| **Last word → first audio (`ttfa_ms`)** | **1,672 ms** | 1,329-2,342 ms |

In the mock, the interviewer's turns committed 1,145-1,185 ms after the last word (the 0.7 s mock hold) and spoke 554-634 ms later, with no retrieval. So Wren's voice started **about 1.75 s after the owner stopped**, in both modes.

**Early commits.** The server numbers every reply it starts, and only answered ones are saved. The saved numbers skip 28 times across 19 spoken turns. That's 28 replies started and then cancelled because the owner went on talking before Wren said a word (outcome `continued`).
- 9 of the 19 turns had at least one.
- The job description the owner read aloud had 10.
- One answer in the mock (the chatbot challenge) had 6, even with the 0.7 s hold.

In that answer, each of those 6 pauses outlasted about 1.1 s (300 ms of quiet, about 100 ms for Nova-3's final, then the 0.7 s hold) and ended before about 1.75 s, when Wren's voice would have started. **Thinking pauses of 1.1-1.75 s came six times in one answer.** A pause just a little longer gets talked over. That's the owner's report.

**What early commits cost.** The counter reached 48 in 8.5 minutes, and 28 of those replies were thrown away. Each check-in one ran a query rewrite, retrieval and a chat call first. Groq's free tier allows about 8K tokens a minute per model (`voice/app/chat.py`), and a turn's context was 1-2.5K tokens. Cancelled calls are a real share of that budget, so the fix must not add more.

**Why the hold is in the wrong place.** Today's hold delays when Wren *starts thinking*. Every millisecond of patience is added straight to the reply time, which is why the check-in hold is 0 and the mock hold only 0.7 s. Patience belongs on when Wren *starts speaking*. Thinking can start early and run during the pause.

## Goals

1. **A thinking pause doesn't hand Wren the floor.** In a mock: up to 3 s after words that sound unfinished, and up to 2 s after words that sound finished. In a check-in: 2 s and 0.8 s.
2. **A finished sentence is answered no later than today.** No added TTFA in the bench, and none for check-ins with memory on.
3. **Fewer wasted model calls than today, not more.**
4. **A visible Mute button beside the bird.** Saying "stop listening" mutes. Unmuting is a tap.
5. **Honest controls.** Wren never says it isn't listening while the mic is on. The page never says "Listening" when it isn't.

## Non-goals

- **A trained end-of-turn model** (Deepgram Flux, or a local turn detector). The STT adapter already emits events a Flux adapter could emit (voice-loop design, "End of turn with Nova-3"). Revisit it once the pause numbers below come in from real sessions.
- **Joining words to a turn after Wren has started speaking** (task 2 of the October plan). The speaking gate below makes it rare, and it carried review 22's P2 (`_joining` never expires) and P3 (echo leaks into joins). It's dropped.
- **Batch 5 items this design doesn't need:** D06 (the page shows "Listening" between sentences), ML-3 (the playback deadline model), D20 (a stalled Gemini fallback) and K14 (room words while listening). They stay in the review report's batch 5. D06 is the natural next one.
- **The crisis gaps D01 and D02** stay with the crisis batch and spec feature 7. This design only promises not to make them worse.
- **A speaker mute**, which would turn off Wren's voice. Mute here means the mic.
- **Unmuting by voice.** A muted mic can't hear "start listening".

## Design: patience

### 1. Think early, speak late

Two clocks replace today's single hold.

- **Think** is when the server commits the turn and starts the reply: retrieval, the model and text-to-speech. It works as today, except for a short think hold (section 3).
- **Speak** is when the reply may reach the page. A reply that's ready waits at a **speaking gate** until the owner has been quiet for `speak_after` seconds, counted from their last word. A reply that isn't ready yet goes out as soon as it is, because the gate has already passed.

Until the gate opens, nothing about the reply reaches the page: no `user_turn`, no `segment`, no audio. The session's state stays `thinking`, so the existing merge path covers resumed speech. When the owner's own voice comes back (`ClearVoice`, unchanged from the room-noise work), `_continue` cancels the reply and keeps their words. Words that arrive go through the same path. The reply that comes after carries the whole answer.

When the gate opens, the server sends `user_turn`, then any segments that are waiting with their audio, then streams the rest as today.

- After the gate, resumed speech before the first audio still merges, as today. The page gets the `drop`.
- After the first audio, the barge-in rules apply as today. That's the October plan's task 2, which is dropped.

**The gate never applies to:**
- a typed turn
- the opening
- a turn the crisis pattern matches (`step_out_reason(text) == "crisis"`, in any mode): a crisis must never wait
- the mute command (section 8)

### 2. Does it sound finished?

`sounds_unfinished(text) -> bool` is a pure function in `voice/app/voice/endpoint.py`. Words that sound unfinished get the longer gate and think hold. It's true when the committed text, with any merged prefix:

- **Ends on a word that needs more after it:**
  - conjunctions: and, but, or, so, because, cause, since, while, although, though, if, when, whether, then, that, which, who, where
  - prepositions: to, of, in, on, at, for, with, from, about, into, like, as, than
  - articles and determiners: the, a, an, my, our, their, his, her, its, this, these, those, some
  - fillers: um, uh, er, hmm, you know, I mean
  - linking verbs or auxiliaries ending a clause: is, are, was, were, be, been, have, has, had, will, would, can, could, should
- **Ends in a comma, a dash or an ellipsis.**
- **Is under four words** in a mock answer, outside the step-out phrases. "So the…" or "Well, I" isn't an answer.

Nova-3's punctuation alone can't decide it. `smart_format` puts a period at a pause mid-sentence. Tonight it wrote "but it is not. Being received." and "evolving into few? Few years." The trailing word is the stronger sign. A wrong "finished" costs what today costs. A wrong "unfinished" costs at most 1.0 s (mock) or 0.5 s (check-in) on that one reply.

### 3. The numbers

| | Think hold (finished) | Think hold (unfinished) | Speaking gate (finished) | Speaking gate (unfinished) |
| --- | --- | --- | --- | --- |
| Check-in | 0 s | 0.8 s | 1.5 s | 2.0 s |
| Mock | 0.6 s | 1.2 s | 2.0 s | 3.0 s |

**Why these numbers.**
- **Mock, finished: 2.0 s.** That's just above the 1.75 s at which the owner was talked over, and above the 1.1-1.75 s thinking pauses measured six times in one answer.
- **Mock, unfinished: 3.0 s.** Mid-sentence, a thinking pause can run longer, and the cost lands only on words that sound unfinished.
- **Check-in, finished: 1.5 s** (0.8 s until 2026-12-19). The owner's 14 mid-turn pauses from 2026-12-11 to 12-19 ran a median of 1.33 s, and 12 of them were longer than 0.8 s. Wren now waits them out: 10 were 1.5 s or less. With the query rewrite gone, a reply with memory on is ready about 1.2 to 1.35 s after the last word, so most turns wait about 0.15 to 0.3 s more. 0.8 s had kept the spec's p50 target of 1.0 s reachable. That target is now the owner's call ([end-of-turn plan](../plans/2026-12-19-end-of-turn.md), "Left open").
- **Check-in, unfinished: 2.0 s.** It covers the job description's mid-sentence pauses.
- **Think holds:** set so the model still finishes before the gate. Mock pipeline is about 0.6 s: commit at about 0.4 s + 0.6 s hold + 0.6 s pipeline is about 1.6 s, before the 2.0 s gate. That cuts the cancelled calls a long answer causes.

**What it costs**, as the time from the last word to Wren's voice:

| Case | Today | With this design |
| --- | --- | --- |
| Check-in, finished, memory on (reply ready at about 1.65 s) | about 1.65 s | about 1.65 s (the gate passed already) |
| Check-in, finished, memory off (ready at about 1.0 s) | about 1.0 s | about 1.0 s |
| Check-in, unfinished-sounding pause | about 1.65 s, often talked over | about 2.4 s, and pauses up to 2 s are safe |
| Mock, finished | about 1.75 s | 2.0 s (+0.25 s) |
| Mock, unfinished-sounding pause | about 1.75 s, talked over | 3.0 s |

Since 2026-12-19, a check-in that sounds finished waits 1.5 s, so Wren's voice starts about 1.5 s after the last word, with memory on or off.

**Mocks get their own TTFA target.** p50 of at most 2.0 s and p95 of at most 3.0 s, because a patient interviewer is the point. The spec's 1.0 s / 1.5 s stays for check-ins (decision 2).

All eight values live in `Tuning` (`voice/app/voice/tuning.py`). They replace `hold_checkin_s`, `hold_mock_s` and `hold_s(mode)`. The test fixture `FAST` sets every one to 0, so existing session tests keep their timing.

### 4. What the page shows while Wren waits

Nothing new. During the gate the bird stays in its listening pose, the status says "Listening", and the live caption of the owner's words stays on screen, because no `user_turn` has cleared it. That's the honest state, since Wren is still listening.

Today the page shows the owner's line, switches to "Thinking", then drops the line and shows it again longer. That happened 28 times on 2026-12-10. It stops, because nothing is sent until the gate opens. A countdown or "waiting" cue was considered and left out: it would invite the owner to hurry.

### 5. What the longer wait exposes

The thinking state now lasts longer. Three known defects in it become more likely, so they're fixed in the same work:

- **D05:** a "yeah" or "okay" from the room while Wren prepares a reply commits as a new turn and cancels the reply. **Fix:** while thinking, a transcript with no real words doesn't reach the endpoint buffer unless the owner's voice was heard within `heard_you_s`. A commit while a reply is thinking merges through `_continue`, never `_interrupt`.
- **D09:** a cough just after a commit can leave Wren silent. The reply is continued, then nothing re-arms the commit. **Fix:**
  - `EndOfTurn` clears the interim on any final, including an empty one.
  - `_continue` arms the prefix deadline (`PREFIX_GRACE_S`).
  - `_shutdown` saves a pending prefix as a user turn.
- **K9, the end-of-turn race** (the October plan's task 1, revised for review 22's P1):
  - A final or UtteranceEnd that arrives while the silence detector hears speech doesn't commit.
  - UtteranceEnd waits at most `utterance_end_wait_s` (1.0 s), so a noisy room still commits.
  - **P1:** task 1 as first written broke `test_resumed_speech_while_thinking_merges_before_any_words_arrive`. It must stay green: the `speaking` flag only blocks new commits, never the `_continue` merge.

The room-noise rule holds throughout. Only voice that's clearly the owner's (`ClearVoice`) cancels a waiting reply. Room talkers during the gate cancel nothing. Room words are dropped by the `_heard_you` gate, as today.

### 6. Measuring it

The numbers above come from one session. The build adds what's needed to tune them from the owner's real use.

**New fields in the turn record** (`TurnTiming`, saved with Wren's turn and logged to `turns.jsonl`):

| Field | What it holds |
| --- | --- |
| `pauses_ms` | For each continued commit folded into this turn, how long the owner was quiet before resuming: their last word's arrival to the resumed voice |
| `unfinished` | Whether the turn's text sounded unfinished |
| `speak_after_ms` | The gate this turn used |
| `gate_wait_ms` | How long a ready reply waited at the gate. 0 when the pipeline was slower than the gate |

These are saved in the database, so production sessions can be read back. Render's logs can't be reached from here.

**Reading them:**
- `python -m app.tools.ttfa_report` gets a pauses line (count, p50, p90 of `pauses_ms`) and a `gate wait p50` column.
- `ttfa_report --session <id>` reads one session's turn metrics from the database, read-only.

**Before and after:**
- The latency bench (`python -m app.tools.bench --barge-in`, memory off): finished sentences, so TTFA p50 must stay within 100 ms of its baseline.
- A new paused check-in sample for `session_e2e.py`, synthesized with Aura-2 like the bench's. It has a 0.6 s pause after "with" and a 1.4 s pause after "and", and must end as one user turn with no Wren audio before its last word plus the gate.
- Mock pauses are checked in session tests and in the owner's phone check, since the e2e page always starts a check-in.

## Design: mute

### 7. The Mute button

**Today:**
- Tapping the bird toggles the mic (`talk.tsx` `onTalk`, then `VoiceClient.setMic` and the server's `_on_mic`).
- The bird's label reads "Mute" or "Turn the mic on". When muted, the status says "Muted" and the pose is tucked.
- In a mock, a round mic button takes the bird's place and does the same.

**The button:**
- **Where:** on the bird screen, during a session, a Mute button sits in the hint's row under the status line. Before a session, and while reconnecting, the hint stays ("Tap Wren to start", "Tap Wren to reconnect"). In a session, the button does that job, so the "Tap Wren to mute" hint goes.
- **Look:** quiet, so the bird stays the one bold thing on screen. It's the `QUIET` button style, with a small mic glyph (the `MicGlyph` already in `stage.tsx`, at 20 px) and a text label, at least 44 px tall (`min-h-11`).
  - Muted, the glyph gets its slash and the label reads "Unmute".
  - Ink-soft when on, wren when muted, so the muted state reads at a glance.
- **Names:**
  - The visible label is the accessible name: "Mute" or "Unmute". The vocabulary is one chain: Mute, then the status "Muted", then "Tap Unmute when…".
  - Renaming the bird's muted label from "Turn the mic on" to "Unmute" keeps one vocabulary. The e2e selectors change with it (decision 3).
- **Both work.** A tap on the bird or a tap on the button toggles the mic. When listening is off for any reason (muted, or paused after quiet), both turn it back on.
- **Keyboard order:** wordmark, What Wren knows, Sign out, Wren, Mute, message, Send. Focus stays on the button after a toggle.
- **In a mock**, the round mic button already is the mute control, so no second button is added.

### 8. "Stop listening"

**Where it's caught.** A short spoken or typed message that asks Wren to stop listening is caught in code, not by the model, the way step-out and crisis are caught. `wants_mute(text) -> bool` is a pure function in `voice/app/voice/controls.py`.
- **Whole message only**, after the same openers and trailers `_PLAIN_STOP` allows (okay, so, please, Wren, now, for now, for a bit).
- **Core phrases:**
  - stop listening (to me)
  - don't listen (to me), do not listen
  - mute, mute yourself, mute the mic, mute my mic
  - go on mute
  - turn off the mic, turn the mic off
  - stop hearing me
- **Request forms count:** "can you …", "could you …", "please …", "I want you to …", "I need you to …".
- **Never when the crisis pattern matches.** Crisis comes first.
- **Not "pause"**, because in a mock "pause" already steps out (`_PLAIN_PAUSE`) (decision 5).
- **Not questions about muting.** "Why can't I mute you?", "Are you still listening?" and "So I cannot stop you from listening?" go to the model. The persona lines tell it the truth.
- **Not in an answer.** "I learned to stop listening to the noise" is too long, so it goes on as an answer.

**What happens.** On a committed spoken turn or a typed one that wants mute, the server does this in order:
1. Interrupts any reply in flight.
2. Sets `mic_on = False`, so audio is ignored from then on, and clears the endpoint buffer and any prefix.
3. Sends the page `{"type": "mic", "on": false, "reason": "asked"}`. The page sets its mic off exactly as a tap would.
4. Speaks a fixed line in Wren's voice, through text-to-speech with no model call, and saves it as a normal turn (`switch: "mute"` in the metrics). Recommended copy, which the build runs through wren-voice: **"Okay, I've stopped listening. Tap Unmute when you want to talk again."**
5. When the ticker closes speech-to-text, the reason is `"muted"`, not `"idle"`, so the page shows no "I paused listening" notice. The status line already says "Muted".

**In a mock**, the line is still Wren's. A control breaks role like a boundary does, the mock stays where it is, and the interviewer keeps the floor once the mic is back on (decision 4).

### 9. Unmute, and the idle pause

- **Unmute is a tap**, on the bird or the button.
- **No clipped words.** The server reconnects speech-to-text inside `_on_mic` before it reads the next frame. Frames sent meanwhile wait in the socket's buffer, so speech right after the tap isn't clipped. That's how today's code already behaves.
- **K10's VAD reset:** on unmute, and whenever hearing comes back, the page resets its `Vad`, as the server already builds a new `EnergyVad` on connect. A stale "speaking" from before the mute can't fire an onset.
- **The idle pause stays.** After 120 s without speech, speech-to-text closes.
  - The status line now says "Not listening" whenever the mic is on but nothing is hearing: idle, or speech-to-text down. Today it says "Listening" with the bird's eyes shut and the notice saying "I paused listening". That's the page's own small honesty bug.
  - The Mute button reads "Unmute" in that state too, since a tap turns listening back on.

### 10. Honest controls

**Persona lines once mute ships.** They replace fork A's lines for today's controls. Draft, for the build's wren-voice pass:
- You can hear them only while their mic is on. They turn it off by tapping Mute or by saying "stop listening", and back on by tapping Unmute. You can't switch it either way yourself.
- While the mic is on, you're listening. Never say you aren't, and never say you've paused or muted yourself.
- While it's off you hear nothing, and they can still type to you.

**Checking them.** The samples group gets scripted turns for "are you still listening?", "can you mute yourself?" and "I don't want you listening". Run `python -m app.tools.samples --group checkin --runs 3`, and check every reply against the truth.

**Crisis.** While muted, Wren hears nothing, so a crisis said aloud can't reach it. The design keeps that honest rather than hidden:
- **Muting is always plain.** The status says "Muted", the button says "Unmute", and the spoken line says Wren stopped listening.
- **Typing stays.** The text box stays on screen and live while muted, and typed messages get the same crisis handling as today.
- **No accidental mute.** `wants_mute` never fires on a message the crisis pattern matches, and it never fires on a long message.
- **The gate never delays a crisis line** (section 1).
- **No silent unmute.** Wren never turns the mic back on by itself.

## Wire protocol changes

| Direction | Message | Change |
| --- | --- | --- |
| server → page | `user_turn` | Sent when the speaking gate opens, not at commit |
| server → page | `reply_end` | Not sent for a reply cancelled before its gate opened. The page never saw it. Its `metrics` still go out, for the debug panel |
| server → page | `mic` (new) | `{"type": "mic", "on": false, "reason": "asked"}`: the server muted at the owner's spoken or typed request |
| server → page | `voice` | New reason `"muted"`. The page shows no notice for it |
| page → server | `mic` | Unchanged |

`web/lib/voice/protocol.ts` parses the new message, and `VoiceClient` emits `{type: "mic", on, reason}`. `talk.tsx` sets `micOn` from it.

## Decisions for the owner

Each has a recommended default the plan uses.

1. **The eight timing values** (section 3). Recommended: as in the table. Re-tune after a week of `pauses_ms` from the owner's sessions.
2. **Mocks get their own TTFA target**, p50 at most 2.0 s and p95 at most 3.0 s, with check-ins keeping 1.0 s and 1.5 s. Recommended: yes.
3. **One vocabulary:** rename the bird's "Turn the mic on" label to "Unmute", and update the e2e selectors. Recommended: yes.
4. **In a mock, "stop listening" gets Wren's spoken line**, not a silent mute. Recommended: the spoken line, because the owner may not be looking at the screen.
5. **"Pause" doesn't mute.** It keeps its mock meaning, which is step out and hold. Recommended: leave it out.
6. **`voice_e2e.py`'s red barge-in check:** fix the test, by re-synthesizing the interruption at the question's level, rather than loosen the room-noise rule. Recommended: fix the test. The room-noise rule is deliberate, and the test's interruption reaches the page at about 0.1 against 0.3-0.7 for the question.
7. **Deepgram Flux** as the end-of-turn signal. Recommended: not now. Measure first with `pauses_ms`.

## Risks

- **A real finish that sounds unfinished** ("…that's what I'd bring to the team." is fine, but "…and that's it, so" isn't) waits the long gate once. That's the cost of a wrong guess: 1.0 s at most.
- **The owner pauses longer than the gate.** Wren speaks, and the owner barges in as today. `pauses_ms` shows how often, and the numbers move.
- **Groq's free tier.** The think holds cut cancelled calls, but a long, halting answer still costs some. The turn record shows them.
- **A false mute in a short answer.** "Mute." as a one-word answer is unlikely in an interview. The whole-message rule and the crisis-first order limit it, and unmuting is one tap.
- **A test-suite ripple.** Tests that wait for `user_turn` right after a commit keep working only because `FAST` sets every gate to 0. New tests set the gates explicitly.
