# Session-end extraction design

Draft, 2026-11-16 · For [spec.md](../../spec.md) features 3 and 4, and the facts feature 6 waits on · Rules: [CLAUDE.md](../../../CLAUDE.md) and the wren-voice skill

## Why

Wren saves every live session's transcript and then does nothing with it. Extraction runs only inside the eval harness. So a real account has no memories, no pipeline rows and no session summaries, and three finished pieces of work have nothing to read:

- Retrieval searches an empty table on every turn.
- The opener only ever gives the first-session line or the plain check-in.
- The "What Wren knows" page is empty.

On 2026-11-16 the database held 2 sessions with 18 turns, 0 memories and 0 pipeline rows. Until this is fixed, "you could just prompt Claude" is a fair description of the live product. This step runs extraction after every live session and writes what it keeps.

## What happens after a session

1. The session is judged to be over (rules below).
2. A background job reads the transcript, the user's current pipeline and their time zone.
3. It calls `extract()` with the same prompt the evals measure, then embeds the memories it kept.
4. It writes one sentence that sums up the session, from what extraction kept.
5. In one transaction it saves the memories, the pipeline rows and the summary, and marks the session extracted.

From then on the next session's opener, every turn's retrieval and the "What Wren knows" page see it. Nothing changes in the session itself: a fact said today is first used in the next session.

## When a session is over

A sweep runs about once a minute inside the voice server.

| Case | When it's extracted |
| --- | --- |
| The user pressed stop (the page sends `end`) | On the next sweep |
| The page closed or the connection dropped, and nobody came back | After five quiet minutes |
| The phone locked and reconnected within five minutes | Not yet. The session resumes as it does today |
| The user came back after more than five minutes | The old session is extracted. A new one starts, and Wren opens it |
| Typed turns over POST /turn | Five minutes after the last one |
| The server restarted first (Render sleep, a redeploy) | On the first sweep after it starts again |
| Memory is off | Never. Nothing was saved |

How the sweep knows:

- **Conversations in memory.** `Conversation` gains two facts: how many sockets are attached, and whether the page ended it. A conversation is over when no socket is attached, no turn is running, and either the page ended it or it has been quiet for `Tuning.extract_after_s` (300). The sweep takes it out of the registry and queues it. A memory-off conversation leaves the registry after 30 quiet minutes, as `evict_idle()` was written to do but nothing ever called it. Nothing with a socket attached is ever removed.
- **Sessions only in the database.** After a restart the registry is empty. The sweep also asks the database for sessions that have turns, have `extracted_at` null, aren't in the registry, and went quiet more than five minutes ago. Quiet is counted from `ended_at`, or from 45 minutes after `started_at` (the session cap) when the server died before writing `ended_at`. This is also how the two saved sessions from 2026-11-06 get extracted.

## Not losing turns

A reconnect can race the job. Four rules keep every turn:

- `open_session()` no longer resumes a session that has `extracted_at` set. It starts a new one, and the page gets the new id with `resumed: false`.
- A session that is back in the registry is skipped, whether it was queued, waiting for a retry or found by the database scan.
- The final write checks, in its own transaction, that the session is still unextracted and its transcript has the length the job read. If not, it writes nothing and the session waits for a later sweep. The cost is one wasted extraction call.
- A resumed session gets `ended_at` cleared, so the database never calls a live session finished. This matters when two servers share one database, as a local dev server and Render do: each sees only its own registry.

Two servers can still both extract the same finished session. The write check makes the second one a no-op, at the cost of one call. A typed-only session that runs past 50 minutes on one server could be extracted early by the other. That's a dev-only case and is left as it is.

## What gets written

One transaction per session, run as that user (`as_user`), so row-level security applies to every write:

- **Memories:** through `insert_memories()`, with kind, text, entities, importance, source session, source turns and embedding.
- **Pipeline rows:** company, role, stage, date, time, notes and `source_session`. When an item replaces P2, the row P2 stood for gets `superseded_by` set to the new row. If the owner deleted or changed that row on the "What Wren knows" page in the meantime, the new row is simply added. If two items in one session replace the same row, the later one supersedes the earlier one.
- **The session:** `summary` and `extracted_at`.

Details:

- **Order.** One session at a time. One user's sessions go oldest first, because a "moved to Friday" has to land on the right row.
- **Pipeline shown to extraction.** All of the user's current rows (`superseded_by` null), in a stable order, so P1, P2 and so on map back to row ids.
- **Time zone.** The profile's zone, or UTC with no profile.
- **Mode.** "mock" when any turn belongs to a mock, else the session's mode. Live mocks start inside check-in sessions, and the prompt's line about role-play depends on the mode.
- **Turn ids.** Live ids are `<session uuid>:t05`. The model sees `t05`, and the full id is stored. A long id copied wrong would make `parse_extraction()` drop the memory without a trace.
- **Dates.** A date or time that isn't a real one is stored as empty.
- **Nothing to extract.** A session with no user turn is marked extracted with no model call. A session with no turns at all is left alone. When extraction keeps nothing, the session is marked extracted with no summary.
- **No schema change.** Every column exists already.

## The session summary

The opener's same-day and pick-up leads read `sessions.summary`. The earlier design assumed it could be extraction's "one episode that sums up this session". It can't: the 60 cached extractions show that episode isn't reliably first, last or the one citing the most turns, and nothing in the output marks it.

So the job makes a second, small call:

- **Input:** the story, feedback and episode memories and the pipeline items extraction just kept. Never the transcript, and never vibe memories, which the opener must not use.
- **Output:** one sentence in the third person saying what the user worked on, in the shape the opener's tests already use: "The user practiced the consulting club story and worked on ending it on the result."
- **Model:** a new optional `GEMINI_SUMMARY_MODEL`, set to a Flash Lite model in `.env.example`. Empty means `GEMINI_FLASH_MODEL`, so Render needs no change to deploy. Extraction stays on Flash and keeps its 20 requests a day.
- **Prompt:** a new background prompt beside `extract.md`, written under the wren-voice rules for background prompts: no clinical labels, no feelings, no crisis content.
- **Failure:** one retry. If it still fails, or comes back empty or far too long, the summary stays null and the session is still marked extracted. The opener then falls through to its other leads.

Why not add a summary field to extraction: it changes the measured prompt. Every cached extraction would be stale, and re-running 30 sessions takes two days of Flash's free quota.

## Boundaries

- **Crisis content.** The extraction prompt already leaves it out. This job is the first thing to write real memories, so it adds a check in code: a memory that cites a user turn the existing crisis check flags (`_CRISIS` in `mock.py`, given a public name) is dropped, and that session gets no summary. Pipeline items are kept: they hold dates and stages, not words about how someone is.
- **What the model sees.** The summary call sees only what extraction kept, so it can't repeat something extraction left out.
- **Deleted stays deleted.** A session is never extracted twice, so a memory the owner deletes can't come back.
- **Logs.** One line per session: session id, turn count, how many memories and pipeline rows, how long each stage took, and the outcome. Never the user's words, memory text or the summary.

## Where it runs

- **The loop.** `main.py` gets a lifespan handler that starts one background task. Every `Tuning.sweep_s` (60) it looks for `app.state.runtime`. No runtime yet, or a runtime with no job (as in tests), means it does nothing. An error in one sweep is logged and the loop carries on.
- **The job.** A new module under `voice/app/memory/`, built in `build_runtime()` and held on `Runtime` as an optional field.
- **Off the live path.** Model and embedding calls run in worker threads, outside any lock or transaction. The job has its own database connection, so it never holds the live path's shared one. The scan for waiting sessions is one small query. It runs as the owner and reads ids only.
- **A restart mid-job is safe.** Nothing is written until the final transaction.
- **By hand.** `python -m app.tools.extract_sessions` runs one sweep against the configured database and prints counts. `--dry-run` lists what's waiting without calling a model.

## When it fails

- A failed session is tried once more about two minutes later. That fits inside Render's fifteen awake minutes.
- After a second failure it's set aside until the next restart and logged as an error. That user's later sessions then go ahead. A broken session can cost two Flash calls per restart, no more.
- A rate-limit answer isn't a failure. It pauses the whole job for fifteen minutes.
- While one of a user's sessions is waiting for its retry, their later sessions wait too.

## Tests and checks

- **Unit tests:** each row of the "when a session is over" table, with a fake clock. The id mapping both ways. The mode rule. `replaces` mapping, including a deleted target and two items replacing one row. The crisis filter. The summary's input (no vibe, no transcript) and its failure path. The retry and rate-limit rules. The sweep does nothing with no runtime.
- **Session tests:** the socket count goes up and down across a reconnect. `end` marks the conversation. A hello for an extracted session starts a new one. A resume clears `ended_at`.
- **Database tests** (`WREN_DB_TESTS=1`): the scan finds only waiting sessions. The write is all or nothing. The guard refuses a session that grew or was already extracted. Another user's rows can't be written under RLS. A superseded pipeline row keeps its history on the "What Wren knows" read.
- **Parity:** a test pins that the job calls `extract()` with the unchanged prompt file, so what runs live is what E1 measured.
- **Live check, with the owner's go-ahead:** dry-run the tool, then run it on the two saved sessions. Read the result on the "What Wren knows" page. Start a session and hear whether the opener uses it. Report extraction time per session. Spec boxes get ticked only for what this check shows.

## Evals

No eval run. The extraction prompt, embeddings, retrieval and ranking don't change, and `extract.py` isn't edited. Two known differences from the eval's atomic arm stay, and step 2 (measuring the live configuration) is where they get numbers:

- The eval embeds pipeline items as searchable memories. The live app keeps them in the pipeline table, so a pipeline fact with no date, or outside the seven-day window, never reaches a live turn.
- The eval has no crisis filter.

## Deploy

No change to `web/`. A push to master redeploys `voice/` on Render, and the job starts running there. Ask before pushing. `GEMINI_SUMMARY_MODEL` on Render is optional.

## Not in this step

- **Memories that contradict older memories.** Only pipeline rows are superseded. A story told twice is stored twice until compaction exists, so spec feature 4's third box stays open for memories.
- **Compaction,** the `stories` table and `memories.last_used_at`.
- **The rolling summary** inside a session (`summarized_turns`).
- **Using a fact in the session where it was said.**
- **Marking in-role lines for extraction.** Live transcripts know which of Wren's lines were the interviewer's. The eval transcripts don't, so using it would be an unmeasured change.
- **A gentler opener after a crisis mention.** It waits for step 5, which should mark such sessions in code. Until then the opener after one can still lead with an interview.
- **A first session that was opened and closed before Wren spoke.** `previous_session()` counts it, so the next session skips the first-session line that says Wren is an AI. It's a small separate fix, and it should go in soon.

## Who decided what

The owner decided:

- Extraction after live sessions is the next piece of work, and it fills `sessions.summary` (2026-11-06).
- Saved transcripts get extracted, so earlier sessions aren't lost (2026-11-06).
- The opener after a crisis mention stays a known gap until crisis handling moves into code (2026-11-06).
- Free tiers only, and no merge, push or deploy without a go-ahead.

These were the builder's calls:

- Five quiet minutes, and at once after stop.
- A sweep inside the voice server, not a separate worker or a scheduled job.
- The summary as a second call that reads extraction's output, on a Flash Lite model.
- The job's own database connection, with writes run as the user.
- The crisis filter in code.
- Short turn ids for the model.
- "mock" as the mode when any turn belongs to a mock, and no in-role labels.
- Two tries per restart, and the rate-limit pause.
- The hand-run tool.
- No eval run.

## Left to the builder

- Module, class and function names, and how the job is split for testing. A pure "what's over" function of the registry and the clock is easiest to test.
- The scan's SQL and the new `store.py` functions.
- The summary prompt's wording and its length limit.
- Where the public crisis check lives.
- How rate-limit answers are told apart from other errors in the Gemini client.
