# Session-End Extraction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** After every live session, extract its memories, pipeline rows and a one-sentence summary into the database, so that "What Wren knows", the opener and retrieval use them.

**Architecture:** A background job in the voice server (`voice/app/memory/session_end.py`) runs:

- once a minute;
- at once when the page ends a session;
- and over sessions left from before a restart.

It calls the unchanged `extract()`, drops crisis-citing memories, embeds, makes one small summary call, and writes everything in one guarded transaction as the user. "What Wren knows" says when a session is still being saved. D03's one-line privacy fix lands first.

**Tech Stack:** Python 3.14, FastAPI (lifespan), psycopg 3, google-genai, pytest (with `WREN_DB_TESTS=1` for database tests); Next.js 16 and `node --test` in web/. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-11-16-session-end-extraction-design.md` (revised 2026-12-10). Read it first: this plan argues from it.

## Global Constraints

- Free tiers only. No new dependency and no new service.
- `voice/app/memory/prompts/extract.md` is unchanged. Its text (LF line endings) hashes to sha256 `33628bc10c476d979483ced746b8779d8c0a77d8bddf8a85c2c38a7db15bd6e1`. Changing it means a full E1 rerun.
- Extraction, embedding and the summary call never run on the live path or under a conversation's lock. No turn awaits the job.
- The job uses its own database connection (`store.connect(settings.database_url)`), never `PostgresMemory`'s shared one.
- Every write runs inside `store.as_user(conn, user_id)`. RLS stays on for every table. Only the waiting-session scan runs as the owner, and it reads ids only.
- Logs carry ids, counts, timings and outcomes. They never carry the user's words, memory text or the summary.
- Tuning values (new fields in `voice/app/voice/tuning.py`):
  - `extract_after_s = 300.0`
  - `sweep_s = 60.0`
  - `extract_retry_s = 120.0`
  - `rate_limit_pause_s = 900.0`
  - `memory_off_evict_s = 1800.0`
  - `knows_saving_window_s = 600.0`

  The 45-minute cap is the existing `session_cap_s = 2700.0`. `FAST` in `voice/tests/voice_fakes.py` sets small values for tests.
- `GEMINI_SUMMARY_MODEL` is optional. It's empty by default, and empty means `GEMINI_FLASH_MODEL`. `.env.example` sets `gemini-3.5-flash-lite`.
- User-facing copy (the saving lines) and the summary prompt follow the `wren-voice` skill. Trust-page copy stays plain.
- Run Python from `voice/` with `voice/.venv` active. Run web commands from `web/`.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- No merge, push or deploy without the owner's go-ahead. A push to master redeploys voice/ on Render.

## Review Focus

1. **The owner opens "What Wren knows" mid-talk and is back on the talk page 30 seconds later** (2026-12-10's exact path). The page shows the saving line, then the new items. The new session never resumes the old, extracted one, and no turn is lost. Tested in Task 7 (`test_a_hello_for_an_extracted_session_starts_a_new_one`) and Task 9 (`saving` while unextracted).
2. **A reconnect lands a late save after the job read the transcript.** The write guard refuses, nothing is written, and the session is extracted on a later sweep. Tested in Task 4 (`test_write_refuses_a_session_that_grew`) and Task 6 (`test_a_refused_write_requeues_without_counting_a_failure`).
3. **A crisis line inside an ordinary check-in** ("some days I want to die"). No memory cites it, and the session gets no summary. Pipeline items stay. Tested in Task 2 (`test_keep_drops_memories_citing_a_crisis_turn`) and Task 6 (`test_a_crisis_session_gets_no_summary`).
4. **Flash answers 429 on the first deploy, with 4 sessions waiting.** The job pauses 15 minutes. Nothing is marked extracted and no session is set aside. Tested in Task 6 (`test_a_rate_limit_pauses_the_job_without_a_failure`).
5. **The model cites a turn id that doesn't exist,** or a bare `t05`. That memory is dropped by `parse_extraction()`, and the others still save under full ids. Tested in Task 2 (`test_restore_ids_maps_back_and_the_parser_drops_unknown_ids`).

---

## File map

| File | What it does |
| --- | --- |
| `web/app/knows/what-wren-knows.tsx` | D03 reset (Task 1); the saving line and its re-reads (Task 9) |
| `voice/app/mock.py` | Public `is_crisis(text)` (Task 2) |
| `voice/app/memory/session_end.py` (new) | Pure helpers (Task 2), the job (Task 6), the sweep loop (Task 7) |
| `voice/app/memory/summary.py`, `voice/app/memory/prompts/summary.md` (new) | The summary call (Task 3) |
| `voice/app/memory/llm.py`, `voice/app/config.py`, `voice/.env.example` | Model override, rate-limit test, `GEMINI_SUMMARY_MODEL` (Task 3) |
| `voice/app/memory/store.py` | Scan, load, pipeline, write guard, reopen, `saving` (Tasks 4 and 9) |
| `voice/app/conversation.py`, `voice/app/voice/tuning.py` | Socket count, `ended`, `take_over()` (Task 5) |
| `voice/app/runtime.py`, `voice/app/main.py`, `voice/app/voice/session.py`, `voice/app/memory/live.py` | Wiring (Task 7) |
| `voice/app/tools/extract_sessions.py` (new) | Hand-run sweep (Task 8) |
| `voice/app/knows_routes.py`, `voice/app/memory/types.py`, `web/lib/knows-api.ts`, `web/lib/knows-view.ts` | The `saving` flag (Task 9) |
| `evals/experiments.py` | The atomic arm applies `keep()` (Task 10) |

---

### Task 0: E1 baseline on unchanged master

The memory-evals skill says to get a baseline before touching memory code. Eval code changed after the last E1 row (8643971).

- [ ] **Step 1:** From the repo root with `voice/.venv` active, run:

```
python -m evals.run --experiment E1 --variant atomic --change "baseline before session-end extraction (master da2dc93)"
```

Expected: one `E1,atomic` row appended to `evals/results.csv`. The run should report no extraction cache misses. If it reports misses, stop and tell the owner before spending Flash quota: 20 a day, shared with the live app.

- [ ] **Step 2: Commit** `evals/results.csv`: "Log the E1 atomic baseline before session-end extraction".

---

### Task 1: "What Wren knows" forgets the last user's page when hidden (D03)

**Files:**
- Modify: `web/app/knows/what-wren-knows.tsx:60` (the hide cleanup)
- Test: `web/tests/knows-hide.test.mjs` (new), ported from `logs/code-review-2026-12-09/repro/verify/D03-repro/` in the main checkout (`d03.test.cjs`, `fakedom.cjs`, `loader.cjs`, `fake-knows-api.cjs`, `stub-link.cjs`). Fix its paths to the repo.

- [ ] **Step 1: Write the failing test** `hiding the page drops what it showed`:
  1. Render `WhatWrenKnows` with user A's fake knows.
  2. Hide the page (run the layout-effect cleanup), then show it again with the API pending.
  3. Assert the first frame shows `COPY.loading` and none of A's memory texts.
- [ ] **Step 2:** `npm test` → the new test FAILS: A's memory text is present.
- [ ] **Step 3:** In the hide cleanup, also call `setPage({ state: "loading" })`.
- [ ] **Step 4:** `npm test` and `npm run lint` → all pass.
- [ ] **Step 5: Commit** "Drop the last user's memories when What Wren knows is hidden (D03)".

---

### Task 2: The pure helpers around `extract()`

**Files:**
- Modify: `voice/app/mock.py`: add `is_crisis(text: str) -> bool`. It applies `_APOSTROPHES`, then `_CRISIS.search`. `step_out_reason` calls it.
- Create: `voice/app/memory/session_end.py` (helpers only for now)
- Test: `voice/tests/test_session_end.py` (new)

**Interfaces (Produces):**

```python
LABEL_CHARS = 8

def session_mode(mode: str, transcript: list[dict]) -> str
    # "mock" if any record has an int "mock" (not bool), else mode

def extraction_session(session_id: UUID, mode: str, started_at: datetime,
                       transcript: list[dict]) -> tuple[Session, dict[str, str]]
    # Session(id=<first 8 hex>, mode=session_mode(...), turns with ids "<label>:tNN" for user/wren records)
    # plus {short id: full saved id}. Records without speaker user/wren are skipped.

def keep(extraction: Extraction, session: Session) -> tuple[Extraction, bool]
    # drop memories citing a user turn where mock.is_crisis(turn.text); pipeline kept.
    # bool: whether any user turn was a crisis turn

def restore_ids(extraction: Extraction, ids: dict[str, str]) -> Extraction
    # source_turns mapped short -> full; an id missing from ids is dropped,
    # and a memory or item left with no turns is dropped
```

- [ ] **Step 1: Write the failing tests:**
  - `test_session_mode_is_mock_when_any_turn_belongs_to_a_mock`: `[{"speaker":"user","text":"x","id":"a:t01","mock":1}]` gives "mock". `mock: True` doesn't.
  - `test_extraction_session_uses_eval_shaped_ids`: for `UUID("aff96a67-de52-4634-8046-6753f2e54a1c")` with records `...:t01`, `...:t02`:
    - turn ids are `"aff96a67:t01"` and `"aff96a67:t02"`;
    - `session.id == "aff96a67"`;
    - the map's values are the saved ids.
  - `test_keep_drops_memories_citing_a_crisis_turn`:
    - user turn t02 "some days I want to die", t04 about a chatbot story;
    - a memory citing t02 and t04 is dropped, and one citing t04 stays;
    - a pipeline item citing t02 stays;
    - the flag is `True`.
  - `test_keep_ignores_crisis_words_in_wrens_turns`: Wren's crisis reply mentioning "suicide" doesn't flag.
  - `test_restore_ids_maps_back_and_the_parser_drops_unknown_ids`:
    - `parse_extraction()` on an `ExtractionResult` citing `"aff96a67:t02"`, `"t02"` and `"aff96a67:t99"` keeps only the first;
    - `restore_ids` turns it into the full saved id.
  - `test_the_extraction_prompt_is_the_one_e1_measured`: `hashlib.sha256(extract.prompt_text().encode()).hexdigest() == "33628bc10c476d979483ced746b8779d8c0a77d8bddf8a85c2c38a7db15bd6e1"`.
  - In `voice/tests/test_mock.py`, `test_is_crisis_matches_what_step_out_reason_calls_crisis`: every phrase that `step_out_reason` returns "crisis" for passes `is_crisis`, and "I want to ace this panel" doesn't.
- [ ] **Step 2:** `pytest tests/test_session_end.py tests/test_mock.py -v` → the new tests FAIL (import errors).
- [ ] **Step 3:** Implement the interfaces above.
- [ ] **Step 4:** `pytest tests/test_session_end.py tests/test_mock.py -v` → PASS. Then `pytest` → all pass.
- [ ] **Step 5: Commit** "Map live sessions to the extraction input E1 measured, and drop crisis-citing memories".

---

### Task 3: The summary call

**Files:**
- Modify: `voice/app/memory/llm.py`:
  - `generate_json(prompt, schema, settings, *, model: str | None = None)`, where `model or settings.gemini_flash_model`;
  - `is_rate_limited(error: BaseException) -> bool`: True for a `google.genai.errors.APIError` with `code == 429`.
- Modify: `voice/app/config.py`: `Settings.gemini_summary_model: str = ""` (last field, with a default, so existing constructors still work). `load_settings()` reads the optional `GEMINI_SUMMARY_MODEL`.
- Modify: `voice/.env.example`: add `GEMINI_SUMMARY_MODEL=gemini-3.5-flash-lite`, commented: "The one-sentence session summary. Empty: GEMINI_FLASH_MODEL."
- Create: `voice/app/memory/prompts/summary.md` (load `wren-voice` first: a background prompt, third person, no feelings, no clinical labels, no crisis content). It's formatted with `{memories}` and `{pipeline}`, and asks for JSON `{"summary": "<one sentence>"}`.
- Create: `voice/app/memory/summary.py`
- Test: `voice/tests/test_summary.py` (new), `voice/tests/test_llm.py`, `voice/tests/test_config.py`

**Interfaces (Produces):**

```python
MAX_SUMMARY_CHARS = 300
SUMMARY_KINDS = ("story", "feedback", "episode")

def summary_prompt(memories: list[ExtractedMemory], pipeline: list[PipelineItem]) -> str | None
    # None when no story/feedback/episode memory and no pipeline item
def summarize(memories: list[ExtractedMemory], pipeline: list[PipelineItem], settings: Settings) -> str | None
    # model = settings.gemini_summary_model or settings.gemini_flash_model; one retry;
    # None on two failures, an empty answer, or more than MAX_SUMMARY_CHARS
```

- [ ] **Step 1: Write the failing tests:**
  - `test_summary_prompt_never_sees_vibe_or_the_transcript`: a vibe text is absent, and a story text is present.
  - `test_summary_prompt_is_none_with_nothing_to_sum_up`.
  - `test_summarize_uses_the_summary_model_or_falls_back_to_flash` (monkeypatch `generate_json` and record `model`).
  - `test_summarize_retries_once_then_gives_none`.
  - `test_summarize_rejects_empty_and_overlong_answers`.
  - `test_is_rate_limited_only_for_429`.
  - `test_summary_model_is_optional`.
- [ ] **Step 2:** `pytest tests/test_summary.py tests/test_llm.py tests/test_config.py -v` → FAIL.
- [ ] **Step 3:** Implement. Write the prompt under wren-voice. Its example sentence follows the opener tests' shape: "The user practiced the consulting club story and worked on ending it on the result."
- [ ] **Step 4:** Run the same tests → PASS. Then `pytest` → all pass.
- [ ] **Step 5: Commit** "Write a one-sentence session summary from what extraction kept".

---

### Task 4: Store functions for the job

**Files:**
- Modify: `voice/app/memory/store.py`
- Test: `voice/tests/test_store_db.py` (runs with `WREN_DB_TESTS=1`)

**Interfaces (Produces):**

```python
@dataclass(frozen=True)
class WaitingSession:
    id: UUID
    user_id: UUID
    started_at: datetime

@dataclass(frozen=True)
class SavedSession:
    id: UUID
    user_id: UUID
    mode: str
    started_at: datetime
    transcript: list[dict]
    extracted: bool

@dataclass(frozen=True)
class ExtractionWrite:
    memories: list[ExtractedMemory]            # source_turns already full ids
    embeddings: list[list[float]]
    pipeline: list[tuple[PipelineItem, UUID | None]]   # (item, id of the row it replaces)
    summary: str | None

def waiting_sessions(conn, quiet_before: datetime, cap_s: float, *, schema="public") -> list[WaitingSession]
    # owner query: has a user turn, extracted_at is null, and
    # (ended_at < quiet_before) or (ended_at is null and started_at + cap_s < quiet_before); oldest started first
def load_saved_session(conn, session_id: UUID, *, schema="public") -> SavedSession | None
def current_pipeline(conn, user_id: UUID, *, schema="public") -> list[tuple[UUID, PipelineItem]]
    # superseded_by is null; order next_date nulls last, next_time nulls last, company, id
def user_timezone(conn, user_id: UUID, *, schema="public") -> str   # profile's zone, else "UTC"
def write_extraction(conn, user_id: UUID, session_id: UUID, turn_count: int,
                     write: ExtractionWrite, at: datetime, *, schema="public") -> bool
    # one transaction, called inside as_user: select ... for update; False (writes nothing) unless
    # extracted_at is null and jsonb_array_length(transcript) == turn_count. Inserts memories
    # (source_session = session_id), inserts pipeline rows (source_session), sets superseded_by on each
    # replaced row that is still current and the user's (a later item replacing the same row supersedes
    # the earlier new row), sets summary and extracted_at.
def reopen_session(conn, session_id: UUID, *, schema="public") -> None   # ended_at = null
def load_transcript(...)   # unchanged signature; now returns None for an extracted session
```

- [ ] **Step 1: Write the failing DB tests:**
  - `test_waiting_sessions_finds_only_quiet_unextracted_sessions_with_a_user_turn`. Use five sessions:
    - one ended 6 min ago (found);
    - one ended 1 min ago;
    - one extracted;
    - one with only a Wren turn;
    - one with no `ended_at` that started 50 min ago (found).
  - `test_write_extraction_saves_everything_as_the_user`: memories with full `source_turns` and `source_session`; a pipeline row replacing P1 sets P1's `superseded_by`; `summary` and `extracted_at` are set; `load_knows` shows the history.
  - `test_write_refuses_a_session_that_grew`: `turn_count` one short gives False, with no rows written and `extracted_at` still null.
  - `test_write_refuses_an_extracted_session`.
  - `test_two_items_replacing_one_row_chain_their_supersession`.
  - `test_a_replaced_row_the_owner_deleted_just_adds_the_new_row`.
  - `test_rls_refuses_writing_another_users_session` (`as_user` with user B on A's session gives False, or no rows changed).
  - `test_an_extracted_session_is_not_loaded_for_resume` (`load_transcript` gives None).
  - `test_reopen_clears_ended_at`.
- [ ] **Step 2:** `WREN_DB_TESTS=1 pytest tests/test_store_db.py -v 2>&1 | sed -E 's/password=[^ ]+/password=***/g'` → the new tests FAIL.
- [ ] **Step 3:** Implement the functions above.
- [ ] **Step 4:** Same command → PASS. Then `WREN_DB_TESTS=1 pytest` → all pass.
- [ ] **Step 5: Commit** "Store functions for session-end extraction, with a guarded all-or-nothing write".

---

### Task 5: Conversations know when they're over

**Files:**
- Modify: `voice/app/conversation.py`, `voice/app/voice/tuning.py` (the six fields in Global Constraints), `voice/tests/voice_fakes.py` (`FAST`: `extract_after_s=0.2`, `sweep_s=0.05`, `extract_retry_s=0.1`, `rate_limit_pause_s=0.3`)
- Test: `voice/tests/test_conversation.py`

**Interfaces (Produces):**

```python
# Conversation gains:
sockets: int = 0          # attached voice sockets
ended: bool = False       # the page sent "end"

# ConversationRegistry gains:
def take_over(self, now: float, after_s: float, off_after_s: float) -> list[Conversation]
    # removes and returns conversations that are over: sockets == 0, lock not locked, has_row,
    # and (ended or now - last_active >= after_s). Removes without returning those with
    # has_row False and now - last_active >= off_after_s. Leaves everything else.
```

`evict_idle` is deleted, together with its test. `take_over` replaces it.

- [ ] **Step 1: Write the failing tests:**
  - `test_an_ended_conversation_with_no_socket_is_over_at_once`.
  - `test_a_quiet_conversation_is_over_after_extract_after_s`.
  - `test_a_conversation_with_a_socket_is_never_taken`.
  - `test_a_conversation_mid_turn_is_never_taken` (hold `convo.lock`).
  - `test_a_memory_off_conversation_is_dropped_after_off_after_s_and_never_returned`.
  - `test_taken_conversations_leave_the_registry`.
- [ ] **Step 2:** `pytest tests/test_conversation.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/test_conversation.py -v` → PASS. Then `pytest` → all pass.
- [ ] **Step 5: Commit** "Let the registry say which conversations are over".

---

### Task 6: The extraction job

**Files:**
- Modify: `voice/app/memory/session_end.py`
- Test: `voice/tests/test_session_end.py`

**Interfaces:**
- Consumes: Task 2 helpers, `summary.summarize`, `llm.is_rate_limited`, Task 4 store functions, `extract.extract`, `embed.embed_texts`.
- Produces:

```python
class JobStore(Protocol):            # the database, so tests use a fake
    def waiting(self, quiet_before: datetime) -> list[WaitingSession]: ...
    def load(self, session_id: UUID) -> SavedSession | None: ...
    def pipeline(self, user_id: UUID) -> list[tuple[UUID, PipelineItem]]: ...
    def timezone(self, user_id: UUID) -> str: ...
    def write(self, saved: SavedSession, write: ExtractionWrite, at: datetime) -> bool: ...

class Models(Protocol):              # the model calls, so tests use a fake
    def extract(self, session: Session, pipeline: list[PipelineItem], timezone: str) -> Extraction: ...
    def embed(self, texts: list[str]) -> list[list[float]]: ...
    def summarize(self, memories: list[ExtractedMemory], pipeline: list[PipelineItem]) -> str | None: ...

@dataclass(frozen=True)
class SweepCounts:
    extracted: int
    refused: int
    failed: int
    set_aside: int
    paused: bool

class ExtractionJob:
    def __init__(self, store: JobStore, models: Models, tuning: Tuning,
                 clock: Callable[[], float] = time.monotonic,
                 utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc)): ...
    def queue(self, session_id: str, user_id: UUID) -> None
    def wake(self) -> None                    # sets an asyncio.Event the loop waits on
    async def run_once(self, registry: ConversationRegistry) -> SweepCounts
        # 1. queue registry.take_over(...); 2. add store.waiting(...) not in the registry or set aside;
        # 3. unless paused, per user oldest first, extract each (store/model calls in asyncio.to_thread);
        # skip a session now back in the registry; skip a user's later sessions while one awaits a retry
    def build(settings: Settings, tuning: Tuning) -> "ExtractionJob"   # classmethod: real store (own connection) and models
```

The per-session steps (in a worker thread):

1. Load the session. If it's already extracted, stop. If it has no turns, stop.
2. If it has no user turn, write an empty `ExtractionWrite` (this marks it extracted).
3. Build `extraction_session`.
4. Call `extract` with the user's current pipeline items and time zone.
5. Apply `keep`, then `restore_ids`.
6. Embed the memory texts (no call when there are none).
7. Call `summarize`, unless crisis was seen or nothing was kept.
8. Map each item's `replaces` (P-ref) to the row id via `pipeline_ref`.
9. Write.
10. Log one line: id, turns, memories, rows, ms per stage, outcome.

- [ ] **Step 1: Write the failing tests** (fake store and models; `FAST` tuning; a fake clock):
  - `test_a_finished_session_is_extracted_written_and_summarized`: the full ids are written, and the summary is passed through.
  - `test_the_job_calls_extract_with_eval_shaped_ids_and_the_mock_mode` (the parity test from the design).
  - `test_a_session_with_no_user_turn_is_marked_without_a_model_call`.
  - `test_a_crisis_session_gets_no_summary`.
  - `test_replaces_maps_to_the_row_id_shown_as_that_p_ref`.
  - `test_a_failure_retries_once_after_extract_retry_s_then_sets_aside`.
  - `test_a_rate_limit_pauses_the_job_without_a_failure` (the fake `extract` raises an error that `is_rate_limited` accepts; then `paused=True`, `extracted=0`, `failed=0`, and nothing runs until `rate_limit_pause_s` passes).
  - `test_a_refused_write_requeues_without_counting_a_failure`.
  - `test_a_users_later_session_waits_while_an_earlier_one_awaits_its_retry`.
  - `test_a_session_back_in_the_registry_is_skipped`.
  - `test_database_sessions_already_in_the_registry_are_not_double_queued`.
  - `test_logs_never_carry_words` (caplog: no transcript, memory or summary text).
- [ ] **Step 2:** `pytest tests/test_session_end.py -v` → the new tests FAIL.
- [ ] **Step 3:** Implement. `ExtractionJob.build` wires:
  - `store.connect(settings.database_url)` plus `as_user` for `load`, `pipeline`, `timezone` and `write`, with the owner for `waiting`;
  - `extract.extract`;
  - `embed_texts(..., "document", settings)`;
  - `summary.summarize`.
- [ ] **Step 4:** `pytest tests/test_session_end.py -v` → PASS. Then `pytest` → all pass.
- [ ] **Step 5: Commit** "Extract finished sessions in the background, with retries and a rate-limit pause".

---

### Task 7: Wire the job into the server

**Files:**
- Modify: `voice/app/runtime.py`: `Runtime.extraction: ExtractionJob | None = None`; `build_runtime()` sets `ExtractionJob.build(settings, tuning)`.
- Modify: `voice/app/main.py`: a `lifespan` that starts `session_end.sweep_forever(app)` and cancels it on shutdown.
- Modify: `voice/app/memory/session_end.py`: `async def sweep_forever(app) -> None`. It loops: wait for `job.wake` or `tuning.sweep_s`, read `getattr(app.state, "runtime", None)`, and if the runtime has an extraction job, `await job.run_once(runtime.registry)`. It logs and survives any exception.
- Modify: `voice/app/voice/session.py`:
  - `_start`: `convo.sockets += 1`; on a registry hit, call `memory.reopen(...)`.
  - The `End` branch sets `convo.ended = True`.
  - `_shutdown`: `convo.sockets -= 1` after the saves finish, then `self.rt.extraction.wake()` if there is a job.
- Modify: `voice/app/memory/live.py`: `Memory.reopen(session_id, user_id) -> None` (a no-op for `NoMemory`; `PostgresMemory` runs `store.reopen_session` as the user). `open_session` already gets None from `load_transcript` for an extracted session, so it starts a new one.
- Test: `voice/tests/test_session.py`, `voice/tests/test_memory_live.py`, `voice/tests/test_health.py`

- [ ] **Step 1: Write the failing tests:**
  - `test_sockets_count_up_and_down_across_a_reconnect`.
  - `test_end_marks_the_conversation_and_wakes_the_job_after_the_saves` (a recording fake job: `wake` is called after the last `append`).
  - `test_a_hello_for_an_extracted_session_starts_a_new_one` (a memory fake whose `open_session` ignores an extracted resume id gives `resumed: false` and a new id).
  - `test_a_resume_reopens_the_session` (`reopen` is called on a registry hit).
  - `test_the_app_starts_and_stops_with_no_runtime` (lifespan with `TestClient`; `/health` 200; no error logged).
  - `test_the_sweep_survives_an_error` (a job whose `run_once` raises once is called again).
- [ ] **Step 2:** `pytest tests/test_session.py tests/test_memory_live.py tests/test_health.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest` → all pass. Then `WREN_DB_TESTS=1 pytest` → all pass.
- [ ] **Step 5: Commit** "Run session-end extraction in the voice server, at once when the page ends a session".

---

### Task 8: Run a sweep by hand

**Files:**
- Create: `voice/app/tools/extract_sessions.py`. `python -m app.tools.extract_sessions [--dry-run]` runs one `run_once` against the configured database with an empty registry and prints `SweepCounts`. `--dry-run` prints each waiting session's id, start time and turn count, and calls no model.
- Test: `voice/tests/test_tools.py`

- [ ] **Step 1: Write the failing tests:**
  - `test_dry_run_lists_waiting_sessions_without_model_calls` (fake store and models via an injectable `main(argv, job=...)`);
  - `test_a_run_prints_the_counts`.
- [ ] **Step 2:** `pytest tests/test_tools.py -v` → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest tests/test_tools.py -v` → PASS.
- [ ] **Step 5: Commit** "Add a hand-run extraction sweep with a dry run".

---

### Task 9: "What Wren knows" says when a session is still saving

**Files:**
- Modify: `voice/app/memory/types.py`: `Knows.saving: bool = False`.
- Modify: `voice/app/memory/store.py`: `load_knows` sets `saving` when the user has a session with a user turn, `extracted_at` null and `ended_at` within `knows_saving_window_s` (passed in as `saving_window_s: float`).
- Modify: `voice/app/memory/live.py` (pass `tuning.knows_saving_window_s`) and `voice/app/knows_routes.py` (`_knows` adds `"saving"`).
- Modify: `web/lib/knows-api.ts`: `Knows.saving: boolean`.
- Modify: `web/lib/knows-view.ts`:
  - delete `notSavingYet` and its comment;
  - add `saving` and `stillSaving` (wording via wren-voice; the design proposes the text);
  - add `SAVING_POLL_MS = 10_000` and `SAVING_POLL_LIMIT_MS = 180_000`;
  - add a pure `savingLine(saving: boolean, elapsedMs: number): string | null`.
- Modify: `web/app/knows/what-wren-knows.tsx`: show `savingLine(...)` where `notSavingYet` was. While `saving`, re-read every `SAVING_POLL_MS` until it's false or `SAVING_POLL_LIMIT_MS` has passed. Stop on hide (keep Task 1's reset).
- Test: `voice/tests/test_store_db.py`, `voice/tests/test_knows_routes.py`, `web/tests/knows-view.test.ts`, `web/tests/knows-api.test.ts`

- [ ] **Step 1: Write the failing tests:**
  - DB `test_knows_is_saving_only_for_a_recently_ended_unextracted_session`:
    - ended 1 min ago and unextracted gives True;
    - extracted gives False;
    - ended 11 min ago gives False;
    - still open (`ended_at` null) gives False;
    - another user's session gives False.
  - Route `test_knows_answers_saving`.
  - Web `savingLine is the saving copy while saving, the still-saving copy after the limit, and null when done`.
  - Web `knows-api parses saving and defaults it to false when absent`.
- [ ] **Step 2:** Run `pytest tests/test_knows_routes.py -v`, `WREN_DB_TESTS=1 pytest tests/test_store_db.py -v` and `npm test` → FAIL.
- [ ] **Step 3:** Implement. Load `wren-voice` before writing the two lines: plain trust-page copy, says what is happening and what to do.
- [ ] **Step 4:** Run `pytest`, `WREN_DB_TESTS=1 pytest`, `npm test` and `npm run lint` → all pass.
- [ ] **Step 5: Commit** "Say on What Wren knows when the last talk is still being saved".

---

### Task 10: The E1 gate

**Files:**
- Modify: `evals/experiments.py`: in `live_services().extract`, return `session_end.keep(_extraction_from_json(cached_json(...)), session)[0]`. The cache stays keyed on the raw `extract()` call.
- Test: `evals/tests/test_experiments.py`

- [ ] **Step 1: Write the failing test** `test_the_atomic_arm_applies_the_live_crisis_filter_after_the_cache`:
  1. Monkeypatch `cached_json` to return a raw extraction with a memory citing a crisis user turn.
  2. Assert that the memory is gone.
  3. Assert that `cached_json` got the unchanged key inputs.
- [ ] **Step 2:** `pytest evals/tests -v` (repo root) → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `pytest evals/tests` → all pass. Commit the code ("Apply the live crisis filter in E1's atomic arm"), so the eval row has a clean commit.
- [ ] **Step 5:** Run:

```
python -m evals.run --experiment E1 --variant atomic --change "atomic arm applies session_end.keep (crisis filter), as live extraction does"
```

**Gate:**
- Recall@5 and stale-fact rate equal Task 0's row exactly.
- Tokens per turn are equal.
- No extraction cache misses.

Any difference: stop and report to the owner with the memory-evals table. Don't merge.
- [ ] **Step 6:** Report the memory-evals comparison table, then commit `evals/results.csv`: "Log E1 atomic with the live crisis filter: unchanged".

---

### Task 11: Whole-branch checks, then the live check with the owner

- [ ] **Step 1:** Run `pytest` and `WREN_DB_TESTS=1 pytest` (voice/), `pytest evals/tests` (root), and `npm test`, `npm run lint` and `npm run build` (web/). Then run `python -m app.tools.leak_check` after the build. Expected: all green. A build stopped by SecurityFatalError is reported, not hidden.
- [ ] **Step 2:** Ask a fresh reviewer to check the whole branch (the owner's review cadence), and fix what they confirm.
- [ ] **Step 3:** With the owner's go-ahead only:
  1. Run `python -m app.tools.extract_sessions --dry-run`. Expect the four waiting sessions (fd104e83 once it's 45 minutes past its start).
  2. Run `python -m app.tools.extract_sessions`.
  3. Compare aff96a67 on "What Wren knows" with the design's worked example. Note any junk memories about the app.
  4. Record each session's extraction time from the log line.
- [ ] **Step 4:** With the owner's go-ahead: merge, push (Render deploys voice/), then `npx vercel@64.5.0 deploy --prod` from web/. Then the phone check:
  1. Talk for a minute and tap "What Wren knows".
  2. The saving line shows, then gives way to the new items within about a minute.
  3. Go back and start a talk. Within the same day the opener should pick up from the summary.
- [ ] **Step 5:** Add build notes at the top of the design doc: the results, the gate row, the live timings and the worked-example comparison. Tick spec feature 4's first two boxes and feature 5's boxes only for what the live check showed. Commit "Note session-end extraction's live check".
