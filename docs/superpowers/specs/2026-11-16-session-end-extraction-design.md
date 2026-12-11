# Session-end extraction design

Draft 2026-11-16, revised 2026-12-10 against master da2dc93 · For [spec.md](../../spec.md) features 3, 4 and 5, and the facts feature 6 waits on · Rules: [CLAUDE.md](../../../CLAUDE.md) and the wren-voice skill · Plan: [2026-12-10-session-end-extraction.md](../plans/2026-12-10-session-end-extraction.md)

## What changed on 2026-12-10

The owner's live session that night (aff96a67, 41 turns, a check-in with a mock inside it) is the reason for this revision. They talked, opened "What Wren knows", found it empty, came back to talk, and Wren knew nothing. This revision keeps the November design and changes six things:

1. **Extraction starts as soon as the page ends a session,** not at the next sweep. Opening "What Wren knows" from the talk page ends the session, so the owner looks at the page seconds later.
2. **"What Wren knows" says when it's still saving.** The page reads again until the session lands, and the "doesn't save memories yet" line goes.
3. **Turn ids keep the shape E1 measured.** The model sees `aff96a67:t05` (the session's first 8 hex characters), the same shape as the eval's `maya-s03:t07`, not a bare `t05`.
4. **`has_row` decides memory-off.** `live.adopt()` (3b51945) can turn a memory-off conversation on, so the sweep checks `Conversation.has_row`, not how the conversation began.
5. **An E1 gate before merge.** The eval's atomic arm runs the same post-extraction step as the live job. The run hits the cache and makes no Flash calls.
6. **Must land first: D03.** Once real memories exist, the review's D03 (/knows shows the previous user's memories after sign-out) leaks real data on a shared device.

Done since November: the first-session fix this design listed as to-do (`previous_session()` counts only sessions where Wren was heard, 27c0c42, on master).

## Why

Wren saves every live session's transcript and does nothing with it. `extract()` has no caller outside the eval harness. On 2026-12-10 the database held 4 sessions:

- two on 2026-11-06, 9 turns each;
- aff96a67, 41 turns;
- fd104e83, 3 turns.

None was extracted. There were 0 memories, 0 pipeline rows and no summaries. So:

- Retrieval searches an empty table on every turn. Tonight's "Do you have any information on me?" got "I don't have any details yet".
- The opener only ever gives the first-session line or the plain check-in.
- "What Wren knows" is empty apart from the owner's time zone.

Until this is fixed, "you could just prompt Claude" is a fair description of the live product. This step runs extraction after every live session and writes what it keeps.

## What happens after a session

1. The session is judged to be over (rules below).
2. A background job reads the transcript, the user's current pipeline and their time zone.
3. It calls `extract()` with the same prompt the evals measure. It drops any memory that cites a crisis turn, then embeds the memories it kept.
4. It writes one sentence that sums up the session, from what extraction kept.
5. In one transaction it saves the memories, the pipeline rows and the summary, and marks the session extracted.

From then on, the next session's opener, every turn's retrieval and the "What Wren knows" page see it. Retrieval reads the table on every turn, so a session already running sees the new memories on its next turn. Its opener and background don't change: those load once when it opens.

## When a session is over

A sweep runs about once a minute inside the voice server. The job can also be woken at once.

| Case | When it's extracted |
| --- | --- |
| The page ended it: stop, sign-out, or leaving the talk page (it sends `end`) | At once, after the socket's last saves finish |
| The page closed or the connection dropped, and nobody came back | After five quiet minutes |
| The phone locked and reconnected within five minutes | Not yet. The session resumes as it does today |
| The user came back after more than five minutes | The old session is extracted. A new one starts, and Wren opens it |
| Typed turns over POST /turn | Five minutes after the last one |
| The server restarted first (Render sleep, a redeploy) | On the first sweep after it starts again |
| Memory was off for the whole conversation (`has_row` false) | Never. Nothing was saved |

How the sweep knows:

- **Conversations in memory.** `Conversation` gains two facts: how many sockets are attached, and whether the page ended it. A conversation is over when:
  - no socket is attached;
  - no turn is running (its lock is free);
  - and either the page ended it, or it has been quiet for `Tuning.extract_after_s` (300).

  The sweep takes it out of the registry and queues it, if `has_row` is true. A conversation with `has_row` false leaves the registry after 30 quiet minutes, as `evict_idle()` was written to do but nothing ever called it. Nothing with a socket attached is ever removed.
- **At once on `end`.** The socket's `_shutdown` waits for its saves (up to 5 s, as today), then wakes the job. The job takes the conversation on that wake rather than a minute later.
- **Sessions only in the database.** After a restart the registry is empty, so the sweep also asks the database for sessions that:
  - have a user turn;
  - have `extracted_at` null;
  - aren't in the registry;
  - and went quiet more than five minutes ago.

  Quiet is counted from `ended_at`, or from 45 minutes after `started_at` (the session cap) when the server died before writing `ended_at`. This is how the four saved sessions get extracted on the first deploy. fd104e83 has no `ended_at`, so it's taken once 45 minutes have passed since it started.

## Not losing turns

A reconnect can race the job. Four rules keep every turn:

- `open_session()` no longer resumes a session that has `extracted_at` set. It starts a new one, and the page gets the new id with `resumed: false`.
- A session that is back in the registry is skipped, whether it was queued, waiting for a retry or found by the database scan.
- The final write checks, in its own transaction, that the session is still unextracted and its transcript has the length the job read. If not, it writes nothing and the session waits for a later sweep. The cost is one wasted extraction call.
- A resumed session gets `ended_at` cleared, so the database never calls a live session finished. This matters when two servers share one database, as a local dev server and Render do: each sees only its own registry.

Two servers can still both extract the same finished session. The write check makes the second one a no-op, at the cost of one call. A typed-only session that runs past 50 minutes on one server could be extracted early by the other. That's a dev-only case and is left as it is.

The review's batch 4 (D10, D12, D13, D21, D23, with K2) loses or reorders turns before they reach the transcript. Extraction reads whatever the transcript holds: a lost turn's facts are missed, and nothing wrong is written. Those fixes make extraction better, but they don't block it. See "Review findings" below.

## What gets written

One transaction per session, run as that user (`as_user`), so row-level security applies to every write:

- **Memories:** with kind, text, entities, importance, source session, source turns and embedding.
- **Pipeline rows:** company, role, stage, date, time, notes and `source_session`. When an item replaces P2, the row P2 stood for gets `superseded_by` set to the new row. If the owner deleted or changed that row on the "What Wren knows" page in the meantime, the new row is simply added. If two items in one session replace the same row, the later one supersedes the earlier one.
- **The session:** `summary` and `extracted_at`.

Details:

- **Order.** One session at a time. One user's sessions go oldest first, because a "moved to Friday" has to land on the right row.
- **Pipeline shown to extraction.** All of the user's current rows (`superseded_by` null), in a stable order (date, time, company, id), so P1, P2 and so on map back to row ids.
- **Time zone.** The profile's zone, or UTC with no profile.
- **Mode.** "mock" when any turn belongs to a mock, else the session's mode. Live mocks start inside check-in sessions, and the prompt's line about role-play depends on the mode. aff96a67 is saved as "checkin" and is extracted as "mock".
- **Turn ids.**
  - Live ids are `<session uuid>:t05`. The model sees `<first 8 hex of the uuid>:t05`, for example `aff96a67:t05`. That's the eval's shape (`maya-s03:t07`), so what the model reads matches what E1 measured.
  - The full id is mapped back and stored. A long id copied wrong would make `parse_extraction()` drop the memory without a trace.
- **Dates.** A date or time that isn't a real one is stored as empty.
- **Nothing to extract.** A session with no user turn is marked extracted with no model call. A session with no turns at all is left alone. When extraction keeps nothing, the session is marked extracted with no summary.
- **No schema change.** Every column exists already, and the RLS policies already cover insert and update for the owner of each row.

## What the owner sees

- **"What Wren knows" while a session is being saved.**
  - GET /knows gains `saving: true` when the user has a session that ended in the last 10 minutes, has a user turn, and isn't extracted yet.
  - The page then shows one plain line where the "doesn't save memories yet" line was. It reads the page again every 10 seconds, for up to 3 minutes.
  - When `saving` turns false, the line goes and the new items show.
  - If it's still saving after 3 minutes, the line says so and stops reading. A failed or rate-limited session is retried later, so the page doesn't wait on it.
  - Proposed copy, to be checked against wren-voice in the build: "Wren is still saving your last talk. This page updates when it's done." and, after 3 minutes, "Still saving your last talk. Check back in a few minutes."
- **The "doesn't save memories yet" line** (`COPY.notSavingYet`) is deleted. Its comment already says the extraction work deletes it.
- **Coming back quickly.** Tonight the owner was back on the talk page 30 seconds after leaving it. Extraction takes about 20-40 s (Flash about 10-20 s, plus embeddings and the summary call).
  - A session opened before the old one lands gets the plain opener.
  - Its retrieval sees the new memories from the turn after they land.
  - The open doesn't wait for the job. That would delay Wren's first word, and the turn-by-turn retrieval already covers it.

## Worked example: aff96a67 (2026-12-10, 41 turns)

What a good extraction keeps. The live check compares against this.

| Turn | What was said | Expected |
| --- | --- | --- |
| t12 | The job description, read aloud: process mapping, order to cash, procure to pay, ERP, AI agent automation | An episode: the user is preparing for a role in business process improvement and AI automation across ERP systems. No pipeline row: no company was named, and `parse_extraction()` drops a row without one |
| t17 | "Just finished my master's in information management from UAUC", computer engineering before that | Episode or story memories with these facts. "UAUC" is likely Nova-3 mishearing "UIUC". It's stored as said, and the owner can correct it on "What Wren knows" |
| t17, t21 | Built an AI-assisted chatbot end to end for a revenue cycle management company. The challenge was keeping answers grounded in the client's documentation | One or two story memories, importance 4-5: the signature story |
| t19 | Spoke with someone who held the role, and got excited | A minor story or episode, importance 2 |
| t25 | Wren's debrief: the background and chatbot story landed. The challenge answer drifted into vague process talk, so cite a metric or a specific fix | Two feedback memories, noticed by Wren in a debrief |
| t26 | "The questions could have been more centric" | An episode: the user felt the mock's questions were too generic |
| t16-t24, in role | "I'm Jordan", "our team", "the role could broaden to lead larger AI initiatives" | Nothing. It's role-play (the prompt's mock line covers it) |
| t28-t41 | Muting, "I'm not listening unless you type", "Are you still listening?" | Nothing. Wren's claims about itself aren't facts about the user. This is the weak spot: the prompt doesn't name talk about the app, so a vibe such as "not in the mood to type" could slip in. The live check looks for it. Changing the prompt is a separate, measured change |
| All | One sentence for the session | An episode, plus the summary: "The user practiced a mock interview for a process improvement and AI automation role and worked on making the chatbot story concrete." |

fd104e83 ("Do you have any information on me?") has a user turn. It gets one extraction call, which should keep nothing, and is marked extracted with no summary.

**What this doesn't fix: the mock interviewer and the job description.** The interviewer sees only the pipeline row or the profile's first target role (`mock.resolve_target`, `turn.build_interviewer_messages`). It never sees memories. Tonight's description named no company, so it makes no pipeline row, and extraction doesn't write the profile. The next mock will still be generic. That needs its own small design ("the mock knows the job you described"), together with the About-you question below.

## The session summary

The opener's same-day and pick-up leads read `sessions.summary`. The earlier design assumed it could be extraction's "one episode that sums up this session". It can't: the 60 cached extractions show that episode isn't reliably first, last or the one citing the most turns, and nothing in the output marks it.

So the job makes a second, small call:

- **Input:** the story, feedback and episode memories and the pipeline items extraction just kept. Never the transcript, and never vibe memories, which the opener must not use.
- **Output:** one sentence in the third person saying what the user worked on, in the shape the opener's tests already use: "The user practiced the consulting club story and worked on ending it on the result."
- **Model:** a new optional `GEMINI_SUMMARY_MODEL`, set to a Flash Lite model in `.env.example`. Empty means `GEMINI_FLASH_MODEL`, so Render needs no change to deploy. Extraction stays on Flash and keeps its 20 requests a day.
- **Prompt:** a new background prompt beside `extract.md`, written under the wren-voice rules for background prompts: no clinical labels, no feelings, no crisis content.
- **Failure:** one retry. If it still fails, or comes back empty or over 300 characters, the summary stays null and the session is still marked extracted. The opener then falls through to its other leads.

Why not add a summary field to extraction: it changes the measured prompt. Every cached extraction would be stale, and re-running 30 sessions takes two days of Flash's free quota.

## Boundaries

- **Crisis content.** The extraction prompt already leaves it out. This job is the first thing to write real memories, so it adds a check in code: a memory that cites a user turn the crisis check flags is dropped, and that session gets no summary.
  - The check is a public `mock.is_crisis(text)` that wraps `_CRISIS`.
  - Pipeline items are kept: they hold dates and stages, not words about how someone is.
  - The review's D02 (the pattern misses "hang myself" and similar) weakens this backstop. Its guarded pattern should land before the push, and through `is_crisis()` it then covers both the live path and this filter.
- **What the model sees.** The summary call sees only what extraction kept, so it can't repeat something extraction left out.
- **Deleted stays deleted.** A session is never extracted twice, so a memory the owner deletes can't come back. This answers the review's "after K15" note.
- **Shared devices.** D03 lands first (see "Review findings").
- **Logs.** One line per session: session id, turn count, how many memories and pipeline rows, how long each stage took, and the outcome. Never the user's words, memory text or the summary.

## Where it runs

- **The loop.** `main.py` gets a lifespan handler that starts one background task.
  - Every `Tuning.sweep_s` (60), or as soon as it's woken, it looks for `app.state.runtime`.
  - No runtime yet, or a runtime with no job (as in tests), means it does nothing.
  - An error in one sweep is logged, and the loop carries on.
- **The job.** A new module `voice/app/memory/session_end.py`, built in `build_runtime()` and held on `Runtime` as an optional `extraction` field.
- **Off the live path.**
  - Model and embedding calls run in worker threads, outside any lock or transaction.
  - The job has its own database connection, so it never holds the live path's shared one.
  - The scan for waiting sessions is one small query. It runs as the owner and reads ids only.
- **A restart mid-job is safe.** Nothing is written until the final transaction.
- **Render's free tier.** The service sleeps after about 15 idle minutes. A session ended by the page is extracted within a minute, well inside that. One that misses it is picked up by the database scan the next time the server wakes.
- **By hand.** `python -m app.tools.extract_sessions` runs one sweep against the configured database and prints counts. `--dry-run` lists what's waiting without calling a model.

## When it fails

- A failed session is tried once more about two minutes later. That fits inside Render's fifteen awake minutes.
- After a second failure it's set aside until the next restart and logged as an error. That user's later sessions then go ahead. A broken session can cost two Flash calls per restart, no more.
- A rate-limit answer isn't a failure. It pauses the whole job for fifteen minutes.
- While one of a user's sessions is waiting for its retry, their later sessions wait too.
- **Free-tier budget.** Flash allows 20 requests a day, shared by everything on the key. One session costs one Flash call. The summary runs on Flash Lite (500 a day). The first deploy spends 4 calls on the waiting sessions. The E1 gate makes none if it's all cache hits. Any cache miss draws from the same 20, so run it when the app is quiet.

## Review findings (code review 2026-12-09) and this step

- **Must land before this ships: D03** (high). After sign-out, "What Wren knows" shows the previous user's memories on a shared device. It's harmless today only because the page is empty. The fix is one verified line (`setPage({ state: "loading" })` in the hide cleanup). It's Task 1 of the plan.
- **Should land before the push: D02,** for the crisis filter above. It belongs to the review's crisis batch, which has its own decisions, so it isn't in this plan.
- **Make extraction better, don't block it:** batch 4 (D10 turns saved out of order, D12 turns never saved after a memory-off reconnect, D13 a typed turn lost on tab close, D21, D23, and K2's len-based ids). All of them lose or reorder turns before the transcript. The write guard (transcript length) keeps the job safe against late saves.
- **K1, the rolling summary inside a session,** stays out of scope. It reads `summarized_turns`, which this job doesn't touch.

## Tests and checks

- **Unit tests:**
  - Each row of the "when a session is over" table, with a fake clock, including the wake on `end`.
  - The id mapping both ways, including an id the model invents.
  - The mode rule.
  - `replaces` mapping, including a deleted target and two items replacing one row.
  - The crisis filter.
  - The summary's input (no vibe, no transcript) and its failure path.
  - The retry and rate-limit rules.
  - The sweep does nothing with no runtime.
  - `has_row` false is never queued.
- **Session tests:**
  - The socket count goes up and down across a reconnect.
  - `end` marks the conversation and wakes the job after the saves.
  - A hello for an extracted session starts a new one.
  - A resume clears `ended_at`.
- **Database tests** (`WREN_DB_TESTS=1`):
  - The scan finds only waiting sessions.
  - The write is all or nothing.
  - The guard refuses a session that grew or was already extracted.
  - Another user's rows can't be written under RLS.
  - A superseded pipeline row keeps its history on the "What Wren knows" read.
  - `saving` is true only for a recently ended, unextracted session.
- **Web tests:** the saving line and its end, the polling stop after 3 minutes, and D03's reset.
- **Parity:** a test pins that the job calls `extract()` with the unchanged prompt file and the eval-shaped ids, so what runs live is what E1 measured.
- **Live check, with the owner's go-ahead:**
  1. Dry-run the tool, then run it on the four saved sessions.
  2. Compare aff96a67's result with the worked example on "What Wren knows".
  3. On the phone, talk for a minute, tap "What Wren knows", and watch the saving line give way to the new items.
  4. Start another session and hear whether the opener uses the summary.
  5. Report extraction time per session.

  Spec boxes get ticked only for what this check shows.

## Evals

The extraction prompt, model, embeddings, retrieval and ranking don't change, and `extract.py`'s prompt isn't edited. What does change is what happens around the model call: the eval-shaped ids, the mode rule and the crisis filter. So, per the memory-evals skill:

- **Shared code.** The eval's atomic arm applies the same post-extraction step the live job uses (`session_end.keep()`: the crisis filter) to its cached extraction output. Eval ids already have the eval shape, and eval sessions carry their own mode, so the id mapping and the mode rule are identities there.
- **Baseline first.** `python -m evals.run --experiment E1 --variant atomic --change "baseline before session-end extraction"` on unchanged master. Eval code has changed since the last E1 row (8643971).
- **After.** The same command with `--change "atomic arm applies session_end.keep (crisis filter), as live extraction does"`.
- **Gate for merge:**
  - Recall@5 and stale-fact rate exactly equal to the baseline. Every extraction is cached, so any difference means the filter dropped a memory the eval needs.
  - Tokens per turn equal.
  - Zero new Flash calls (the run's cache report shows no misses).

  A miss means stop and look before spending quota.
- **Known gaps stay,** and step 2 (measuring the live configuration) is where they get numbers:
  - The eval embeds pipeline items as searchable memories. The live app keeps them in the pipeline table, so a pipeline fact with no date, or outside the seven-day window, never reaches a live turn.
  - The eval reads 5 memories per probe and the live turn injects 8 (D16).

## Deploy

- `web/` changes: D03, the saving line and the deleted line. Deploy with `npx vercel@64.5.0 deploy --prod` from `web/`.
- A push to master redeploys `voice/` on Render, and the job starts running there. Push first, then deploy web/. Ask before either.
- `GEMINI_SUMMARY_MODEL` on Render is optional.

## Not in this step

- **Filling "About you".** Extraction writes memories and pipeline rows, not the profile. The owner said "it doesn't get loaded into my profile". Facts like the master's degree land under Moments or Stories, not About you. About you stays what the owner writes. See the decisions below.
- **The mock knowing the job description** (see the worked example).
- **Memories that contradict older memories.** Only pipeline rows are superseded. A story told twice is stored twice until compaction exists, so spec feature 4's third box stays open for memories.
- **Compaction,** the `stories` table and `memories.last_used_at`.
- **The rolling summary** inside a session (`summarized_turns`, K1).
- **Using a fact in the session where it was said.**
- **Marking in-role lines for extraction.** Live transcripts know which of Wren's lines were the interviewer's. The eval transcripts don't, so using it would be an unmeasured change.
- **Leaving talk about the app out of the prompt** (the worked example's weak spot). It's a prompt change, so it needs a full E1 rerun: 30 Flash calls, two days of quota.
- **A gentler opener after a crisis mention.** It waits for step 5, which should mark such sessions in code. Until then, the opener after one can still lead with an interview.

## Who decided what

The owner decided:

- Extraction after live sessions is the next piece of work, and it fills `sessions.summary` (2026-11-06).
- Saved transcripts get extracted, so earlier sessions aren't lost (2026-11-06).
- The opener after a crisis mention stays a known gap until crisis handling moves into code (2026-11-06).
- Do the six steps; on 2026-12-10, "do all the steps concurrently". This revision and its plan come back for review before any build.
- Free tiers only, and no merge, push or deploy without a go-ahead.

These were the builder's calls (2026-11-16 unless dated):

- Five quiet minutes, and at once after `end` (at once: 2026-12-10).
- A sweep inside the voice server, not a separate worker or a scheduled job.
- The summary as a second call that reads extraction's output, on a Flash Lite model.
- The job's own database connection, with writes run as the user.
- The crisis filter in code.
- Eval-shaped turn ids (2026-12-10; replaces "short ids").
- "mock" as the mode when any turn belongs to a mock, and no in-role labels.
- Two tries per restart, and the rate-limit pause.
- The hand-run tool.
- The saving line on "What Wren knows" (2026-12-10).
- An E1 gate on cached output (2026-12-10; replaces "no eval run").

## Decisions for the owner

1. **Approve this design.** Nothing is built until you do. Recommended: yes.
2. **Leaving the talk page ends the session,** as today, so "What Wren knows" fills about a minute later. The alternative keeps the session open across a visit to that page: coming back continues the same talk, but the page shows nothing from it until it ends. Recommended: keep today's behavior.
3. **The opener after a quick return doesn't wait** for the last session to land. It stays plain, and retrieval catches up a turn later. Recommended: don't wait.
4. **"About you" stays yours.** Extraction doesn't fill the profile in this step. Recommended: do it next, together with the mock knowing the job you described, filling only empty fields from memories extraction kept.
5. **D03 ships in this branch, and D02 before the push.** Recommended: yes.

## Left to the builder

- How the job is split for testing beyond the names the plan fixes.
- The scan's SQL.
- The summary prompt's wording.
- How rate-limit answers are told apart from other errors in the Gemini client.
