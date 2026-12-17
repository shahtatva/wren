# Nightly Compaction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A nightly job that merges near-duplicate memories, supersedes contradicted facts, marks past interviews for a "how did it go?" follow-up and drops unused minor memories. It runs as a dry run until the owner switches it on, and E4 measures it.

**Architecture:** Pure logic lives in `voice/app/memory/compact.py` (grouping, the Gemini judgement, validation, the drop rule, orchestration with injected `judge`/`embed` callables). SQL lives in `store.py`. A CLI (`app.tools.compact`) runs it, and GitHub Actions runs the CLI nightly. Live replies start stamping `last_used_at`, and the opener consumes the follow-up marks. The eval harness gets E4 by calling the same `compact_user()` between eval days.

**Tech Stack:** Python 3.14, psycopg 3, pgvector, google-genai (Gemini Flash), pydantic, pytest, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-12-12-compaction-design.md`

## Global Constraints

- Every commit message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Never commit `web/.vercelignore` (the owner's uncommitted line) or any `.env`.
- Free tiers only. No new dependency. The workflow uses only `voice/requirements.txt`.
- Job output: no memory text, no user ids, no exception messages (type names only), except under `--show`, which is refused when `CI` is set.
- Constants: `SIMILARITY = 0.80` (until Task 8 calibrates it), `MAX_GROUP = 8`, `MAX_MERGED_CHARS = 300`, `DROP_MAX_IMPORTANCE = 2`, `DROP_AFTER = timedelta(days=30)`, `FOLLOWUP_WITHIN = timedelta(days=30)`.
- Writes run inside `store.as_user()` on the live database. Evals write as the owner in the `evals` schema.
- Nothing new runs before a reply's first audio. Usage stamps ride on the save that already runs after the reply.
- Prompts follow wren-voice's rules for background prompts. The opener change gets `python -m app.tools.samples --group opener --runs 3`.
- Test commands: `pytest` from `voice/`, `WREN_DB_TESTS=1 pytest tests/test_store_db.py tests/test_compact_db.py` from `voice/` (pipe through `sed -E 's/password=[^ ]+/password=***/g'`), and `pytest evals/tests` from the repo root, all with `voice/.venv` active.

## Review Focus

- The owner deletes or edits a memory on "What Wren knows" between the job's read and its write. Expect that action to be skipped and counted, and nothing recreated (Task 4, `test_apply_skips_an_action_whose_memory_changed_since_the_plan`).
- The model names an unknown label or a label from another group, uses one memory twice, or calls the older memory the new one. Expect each to be refused and counted, with the rest of the plan kept (Task 3).
- Gemini rate-limits or fails on one user. Expect nothing written for that user, the next user still processed, and exit code 1 (Task 5, `test_a_failing_user_is_skipped_and_the_run_exits_1`).
- A pydantic validation error that echoes the model's output, which contains memory text, ends up in the public Actions log. Expect only the type name printed (Task 5, `test_errors_print_their_type_never_their_message`).
- An interview with no time, or a user in a time zone far from UTC. Expect "passed" to be judged in the profile's zone, with no time meaning the end of the day, as the opener judges it (Task 4, `test_due_followups_counts_a_row_with_no_time_as_the_end_of_its_day`).

---

### Task 1: Record which memories a reply used

**Files:**
- Modify: `voice/app/memory/types.py` (add `Used`), `voice/app/voice/metrics.py` (`TurnTiming`), `voice/app/turn.py:684-699` (`_retrieve_memories`), `voice/app/memory/live.py` (`Memory.append`, `NoMemory.append`, `PostgresMemory.append`, `save_turns`), `voice/app/memory/store.py` (`mark_used`), `voice/app/routes.py:173`, `voice/app/voice/session.py:234-237,801-819`
- Test: `voice/tests/test_turn.py`, `voice/tests/test_memory_live.py`, `voice/tests/test_session.py`, `voice/tests/test_turn_http.py`, `voice/tests/test_store_db.py`

**Interfaces:**
- Produces: `types.Used(memories: tuple[str, ...] = (), asked: str | None = None)` (frozen dataclass). `TurnTiming.memory_ids: tuple[str, ...] = ()` and `TurnTiming.asked_about: str | None = None`, neither in `record()`. `Memory.append(session_id, user_id, turns, used: Used = Used())`. `save_turns(memory, session_id, user_id, records, retry_s, *, used: Used = Used())`. `store.mark_used(conn, user_id: UUID, memory_ids: Sequence[str], *, schema="public") -> None`.

- [ ] **Step 1: Failing tests.**
  - `test_turn.py::test_retrieved_memory_ids_are_kept_on_the_timing`: a fake retrieve returns hits with ids `"m1"`, `"m2"`. After `run_turn`, `timing.memory_ids == ("m1", "m2")`. Only the first `memories_k` count.
  - `test_memory_live.py::test_save_turns_passes_what_the_turn_used`: a recording fake memory gets `used == Used(("m1",), None)`.
  - `test_session.py::test_a_saved_voice_turn_carries_its_memory_ids` and `test_turn_http.py::test_a_saved_text_turn_carries_its_memory_ids`: with retrieval hits, the fake memory's `append` receives those ids.
  - `test_store_db.py::test_mark_used_stamps_only_the_users_own_current_memories`: as user a, `mark_used(conn, a, [a_mem, b_mem])` sets `last_used_at` on a_mem only (b's row is invisible under RLS). An empty list runs no query.
  - `test_store_db.py::test_postgres_append_saves_turns_and_stamps_used_memories`.
- [ ] **Step 2: Run them.** `pytest tests/test_turn.py tests/test_memory_live.py tests/test_session.py tests/test_turn_http.py -q` should FAIL (no `Used`, no `memory_ids`).
- [ ] **Step 3: Implement.**
  - `_retrieve_memories` sets `timing.memory_ids`.
  - `PostgresMemory.append` calls `append_turns`, then `mark_used` inside the same `as_user` block. `mark_used` runs `update memories set last_used_at = now() where user_id = %s and id = any(%s::uuid[])`. Ids that aren't valid UUIDs are skipped, not raised.
  - `session._persist(records, used=Used())`. `_save_turn` passes `Used(reply.timing.memory_ids, reply.timing.asked_about)`, and `routes.py` passes the same from its `timing`.
  - Update every fake `append` in `voice/tests/voice_fakes.py` and in the tests to accept `used`.
- [ ] **Step 4: Run** `pytest -q` from `voice/` (all pass), then the DB tests (pass).
- [ ] **Step 5: Commit** "Record which memories each reply used, so compaction can tell unused ones".

### Task 2: "How did it go?" follow-ups in the opener

**Files:**
- Create: `supabase/migrations/<timestamp>_pipeline_followup.sql` (via `npx supabase@2.121.0 migration new pipeline_followup`)
- Modify: `voice/app/memory/types.py` (`PipelineEntry`), `voice/app/conversation.py` (`Background`), `voice/app/memory/store.py` (`pipeline_between`, `mark_asked`), `voice/app/memory/live.py` (`load_background`, `PostgresMemory.append`), `voice/app/opener.py` (`choose_lead`, docstring), `voice/app/turn.py:650-653` (set `timing.asked_about`), `voice/app/tools/samples.py` (one scenario), `voice/tests/test_store_db.py` fixture
- Test: `voice/tests/test_opener.py`, `voice/tests/test_turn.py`, `voice/tests/test_store_db.py`

**Interfaces:**
- Consumes: `Used`, `TurnTiming.asked_about` (Task 1).
- Produces: column `pipeline.followup text check (followup in ('due','asked'))`. `PipelineEntry.id: str | None = None` and `PipelineEntry.followup: str | None = None`, appended after `notes` so positional construction keeps working. `Background.followups: tuple[PipelineEntry, ...] = ()` (current rows marked `due`, any date). `store.pipeline_between(conn, user_id, start, end, *, due=False, schema="public")`, where `due=True` also returns `followup = 'due'` rows outside the window. `store.mark_asked(conn, user_id: UUID, pipeline_id: str | None, *, schema="public") -> None`.

- [ ] **Step 1: Use the `supabase:supabase` skill.** Create the migration. Its body is one `alter table public.pipeline add column followup text check (followup in ('due', 'asked'));` with a comment that says who sets each value. RLS and grants stay unchanged.
- [ ] **Step 2: DB fixture.** When the schema is already there, the `db` fixture applies, inside its rolled-back transaction, every migration file whose version isn't in `supabase_migrations.schema_migrations`. That lets tests run before the migration is pushed.
- [ ] **Step 3: Failing tests.**
  - `test_opener.py::test_a_due_follow_up_beyond_the_window_is_asked_about`: an event 12 days back, marked due, with `recent=()`, gives `how_did_it_go` with that event.
  - `test_opener.py::test_the_latest_of_a_due_follow_up_and_an_event_since_the_last_session_wins`.
  - `test_opener.py::test_a_due_follow_up_still_ahead_is_not_asked_about`.
  - `test_turn.py::test_an_opening_that_asks_how_it_went_marks_that_row_asked`: `timing.asked_about == entry.id`. Any other lead leaves it `None`.
  - `test_store_db.py::test_background_carries_due_follow_ups_outside_the_window` (one 20 days back).
  - `test_store_db.py::test_mark_asked_sets_asked_on_the_users_own_row_only`.
- [ ] **Step 4: Run them.** They should FAIL.
- [ ] **Step 5: Implement.**
  - `pipeline_between` also selects `id::text, followup`.
  - `load_background` calls it with `due=True` and splits the rows: `pipeline` is dated today and after within the window, `recent` is dated today and before within the window, and `followups` is every row with `followup == 'due'`.
  - `choose_lead` adds `(at, entry)` for each follow-up with `at <= now_local` to the `happened` candidates, dedupes by `id`, and takes the latest.
  - `turn._wren` sets `timing.asked_about` when the opening's lead is `how_did_it_go` and its event has an id.
  - `PostgresMemory.append` calls `mark_asked(conn, user_id, used.asked)`.
- [ ] **Step 6: Samples.** Add a `Scenario("follow-up", "opener", opener_scene(recent=(), followups=(<Velloway twelve days back, followup="due">,)), (None,))`. Run `python -m app.tools.samples --group opener --runs 3`. The follow-up opener must ask about Velloway in one question, and the samples tool must flag 0. Record the result for the design doc's Results.
- [ ] **Step 7: Run** `pytest -q` and the DB tests. All should pass.
- [ ] **Step 8: Commit** "Let the opener ask how a past interview went once compaction marks it".

### Task 3: Compaction logic and prompt

**Files:**
- Create: `voice/app/memory/compact.py`, `voice/app/memory/prompts/compact.md`, `voice/tests/test_compact.py`
- Modify: `voice/app/memory/types.py` (add `MemoryRow`)

**Interfaces:**
- Produces, in `types.py`: `MemoryRow(id: str, kind: str, text: str, entities: tuple[str, ...], importance: int, source_turns: tuple[str, ...], source_session: str | None, said_at: datetime, created_at: datetime, last_used_at: datetime | None)`, frozen.
- Produces, in `compact.py`:
  - The constants listed in Global Constraints. `KINDS = MEMORY_KINDS`.
  - `Merge(members: tuple[MemoryRow, ...], text: str)`, with properties `kind`, `importance` (max), `entities` (union in first-seen order, deduplicated without regard to case), `source_turns` (union, ordered), `source_session` and `said_at` (the newest member's), `last_used_at` (the latest non-null, or None).
  - `Supersede(old: MemoryRow, new: MemoryRow)`.
  - `Plan(merges: tuple[Merge, ...], supersedes: tuple[Supersede, ...], drops: tuple[MemoryRow, ...], groups: int, too_big: int, refused: int)`.
  - `group_pairs(pairs: Iterable[tuple[str, str]], max_size: int = MAX_GROUP) -> tuple[list[list[str]], int]`: union-find. Groups are sorted by their smallest id, with members sorted. Returns the groups and the count of oversized ones.
  - `judge_prompt(groups: list[list[MemoryRow]]) -> tuple[str, dict[str, MemoryRow]]`: labels `M1…` across the whole prompt and groups `G1…`. Each line reads `[M3] episode · said 2026-10-08 · importance 4 · <text>`. No ids or entities.
  - pydantic `Judgement` → `groups: list[GroupJudgement]`. Each `GroupJudgement` has `group: str`, `merges: list[MergeJudgement(members: list[str], text: str)]` and `supersedes: list[SupersedeJudgement(old: str, new: str)]`.
  - `plan_actions(groups: list[list[MemoryRow]], labels: dict[str, MemoryRow], judgement: Judgement) -> tuple[list[Merge], list[Supersede], int]`.
  - `droppable(memory: MemoryRow, now: datetime, tracked_since: datetime | None) -> bool`.
  - `judge(prompt: str, settings: Settings) -> Judgement`: `generate_json` on `settings.gemini_compact_model or settings.gemini_flash_model`. `Settings.gemini_compact_model: str = ""` is added in Task 5. Until then, read it with `getattr(settings, "gemini_compact_model", "")`. In Task 5, replace that with plain attribute access.

- [ ] **Step 1: Use the `wren-voice` skill. Write `compact.md`.**
  - The model reads groups of the user's memories, each line dated, and returns merges and supersedes per group.
  - Merge only memories that say the same thing, or the same thing with added detail. The merged text keeps every name, number and outcome, adds nothing new, is written in the third person ("The user ..."), and makes one claim of at most 300 characters.
  - Supersede when a later memory corrects, updates or contradicts an earlier one ("moved to Friday", "the result was actually 15 percent").
  - Feelings stay in the user's words, tied to the situation, with no clinical labels.
  - When unsure, do nothing. The output is shown on "What Wren knows".
- [ ] **Step 2: Failing tests in `test_compact.py`.**
  - `test_pairs_join_into_groups_and_oversized_groups_are_counted_not_returned`: pairs a-b, b-c and d-e with `max_size=2` give `[["d","e"]]` and 1.
  - `test_the_prompt_labels_every_memory_and_shows_no_ids`.
  - `test_plan_refuses_unknown_and_cross_group_labels`.
  - `test_plan_uses_each_memory_once_first_action_wins`.
  - `test_a_supersede_needs_the_new_memory_said_strictly_later`: the same session or older is refused and counted.
  - `test_a_merge_needs_two_members_and_a_text_of_at_most_300_characters`.
  - `test_a_merge_takes_the_highest_importance_union_of_entities_and_turns_and_the_newest_session`.
  - `test_droppable_needs_low_importance_no_use_thirty_days_and_tracked_creation`, with a case for each condition failing, `tracked_since=None` meaning all tracked, and exactly 30 days counting as droppable.
- [ ] **Step 3: Run** `pytest tests/test_compact.py -q`. It should FAIL with an ImportError.
- [ ] **Step 4: Implement** `compact.py` up to the interfaces above.
- [ ] **Step 5: Run.** It should PASS.
- [ ] **Step 6: Commit** "Add compaction's grouping, Gemini judgement and the checks on what it proposes".

### Task 4: Compaction SQL and one user's run

**Files:**
- Modify: `voice/app/memory/store.py`, `voice/app/memory/compact.py`
- Create: `voice/tests/test_compact_db.py` (the same `db` fixture pattern as `test_store_db.py`, imported or shared through a `conftest.py`)
- Test: `voice/tests/test_compact.py` (orchestration with fakes)

**Interfaces:**
- Consumes: `MemoryRow`, `Plan`, `Merge`, `Supersede`, `group_pairs`, `judge_prompt`, `plan_actions` and `droppable` from Task 3.
- Produces in `store.py`:
  - `compaction_users(conn, *, schema="public") -> list[UUID]`: users with a current memory, ordered by id.
  - `compaction_memories(conn, user_id, kinds: Sequence[str], *, schema="public") -> list[MemoryRow]`: current rows, with `said_at = coalesce(session.started_at, created_at)`.
  - `similar_pairs(conn, user_id, threshold: float, kinds: Sequence[str], *, schema="public") -> list[tuple[str, str]]`: same kind, both current, `1 - (a.embedding <=> b.embedding) >= threshold`, `a.id < b.id`.
  - `apply_compaction(conn, user_id, plan: Plan, merged_embeddings: Sequence[list[float]], followups: Sequence[str], *, schema="public", pipeline: bool = True) -> ApplyCounts`, where `ApplyCounts(merges: int, supersedes: int, drops: int, followups: int, skipped: int)`. It's one `conn.transaction()`. Each action locks its rows (`for update`) and is skipped unless every row still exists, is current, and has the text it was planned with. A merge inserts one row (kind, text, entities, importance, source_session, source_turns, embedding, `last_used_at`), then supersedes its members. A drop deletes only a row still unused and current. Follow-ups set `followup = 'due'` only where it's still null and the row is current.
  - `due_followups(conn, user_id, now: datetime, within: timedelta, *, schema="public") -> list[str]`: per the spec's step 5. The event time is `next_date + coalesce(next_time, '24:00')` in the profile's zone (UTC with no profile), with `now - within <= event < now`.
- Produces in `compact.py`:
  - `UserReport(groups=0, too_big=0, merges=0, merged=0, supersedes=0, drops=0, followups=0, refused=0, skipped=0)`, a dataclass.
  - `compact_user(conn, user_id, *, now, judge: Callable[[str], Judgement], embed: Callable[[list[str]], list[list[float]]], apply: bool, drops: bool = True, followups: bool = True, tracked_since: datetime | None, similarity: float = SIMILARITY, schema="public", writing: Callable[[], ContextManager] | None = None) -> tuple[UserReport, Plan]`. `writing` wraps the apply step. Live passes `lambda: store.as_user(conn, user_id)`, and evals pass None, which means no wrapper. The judge isn't called when there are no groups. Embeddings are computed before `writing` is entered. `merged` counts the memories merged away.

- [ ] **Step 1: Failing DB tests in `test_compact_db.py`.**
  - `test_similar_pairs_finds_close_pairs_of_one_kind_only`: same vector, same kind gives a pair. Same vector, other kind gives none. A superseded row gives none.
  - `test_apply_merges_supersedes_and_drops_in_one_transaction`.
  - `test_apply_skips_an_action_whose_memory_changed_since_the_plan`: delete one member after planning and edit another's text. Both actions are skipped, and `skipped == 2`.
  - `test_apply_as_another_user_changes_nothing` (RLS through `as_user`).
  - `test_a_merged_memory_keeps_the_latest_last_used_at_and_the_newest_session`.
  - `test_due_followups_marks_a_past_current_row_within_thirty_days_once`.
  - `test_due_followups_skips_a_row_a_later_memory_names`.
  - `test_due_followups_counts_a_row_with_no_time_as_the_end_of_its_day`, with the profile in `Pacific/Auckland`.
  - `test_compact_user_end_to_end_with_a_fake_judge`.
- [ ] **Step 2: Orchestration unit test** in `test_compact.py`: `test_compact_user_calls_no_model_without_groups_and_writes_nothing_in_a_dry_run` (fake store functions monkeypatched).
- [ ] **Step 3: Run** them. They should FAIL.
- [ ] **Step 4: Implement** the store functions and `compact_user`. Read with the owner's connection, then write inside `writing()`.
- [ ] **Step 5: Run** `pytest -q` and `WREN_DB_TESTS=1 pytest tests/test_compact_db.py tests/test_store_db.py -q`. They should PASS.
- [ ] **Step 6: Commit** "Run one user's compaction: find similar memories, apply what checks out, mark follow-ups".
- [ ] **Step 7: Review checkpoint.** A fresh reviewer reads Tasks 1–4 (the owner's cadence: every four tasks). Fix what it finds before Task 5.

### Task 5: The compact tool and its settings

**Files:**
- Create: `voice/app/tools/compact.py`
- Modify: `voice/app/config.py` (`Settings.gemini_compact_model`, `load_settings`, new `load_job_settings`), `voice/.env.example`, `voice/app/voice/tuning.py` (`usage_tracked_since`), `voice/app/memory/compact.py` (drop the `getattr`)
- Test: `voice/tests/test_tools.py`, `voice/tests/test_config.py`

**Interfaces:**
- Consumes: `compact_user`, `UserReport`, `judge` and the store functions (Tasks 3–4).
- Produces: `load_job_settings() -> Settings`, which requires only `GEMINI_API_KEY`, `GEMINI_FLASH_MODEL`, `GEMINI_EMBED_MODEL` and `DATABASE_URL`. `Tuning.usage_tracked_since: datetime | None = USAGE_TRACKING_SHIPPED`, with the constant set to the day this branch is pushed. `app.tools.compact.main(argv: list[str] | None = None, run: Callable[[bool, bool], list[tuple[UserReport, Plan] | Exception]] | None = None) -> int`.

- [ ] **Step 1: Failing tests.**
  - `test_tools.py::test_compact_is_a_dry_run_by_default_and_prints_counts_only`: the output contains `user 1:` and the counts, and no memory text or uuid.
  - `test_tools.py::test_compact_show_prints_proposed_text_and_is_refused_under_ci`: with `CI=true` it returns 2 and prints why.
  - `test_tools.py::test_a_failing_user_is_skipped_and_the_run_exits_1`.
  - `test_tools.py::test_errors_print_their_type_never_their_message`: a `ValueError("The user cried about Sprout")` prints `ValueError` only.
  - `test_config.py::test_job_settings_need_only_the_gemini_and_database_keys`.
  - `test_config.py::test_compact_model_is_read_and_defaults_to_empty`.
- [ ] **Step 2: Run** them. They should FAIL.
- [ ] **Step 3: Implement.**
  - The default `run` connects with `store.connect(settings.database_url)`, lists `compaction_users`, and calls `compact_user` for each user with `writing=lambda: as_user(conn, uid)`, `judge=lambda p: judge(p, settings)`, `embed=lambda t: embed_texts(t, "document", settings)`, `now=datetime.now(UTC)` and `tracked_since=Tuning().usage_tracked_since`.
  - A failing user is caught, rolled back, and recorded as its exception.
  - Each user prints one line: `user N: G groups (T too big), M merges (K memories), S supersedes, D drops, F follow-ups, R refused, X skipped`. A failed user prints `user N: failed (TypeName)`. The run ends with `dry run: nothing written` or `applied`.
  - `.env.example` gets `GEMINI_COMPACT_MODEL=` with a comment: empty means Flash, one call per user per night, and it comes from the same 20 a day as extraction.
- [ ] **Step 4: Run** `pytest -q`. It should PASS.
- [ ] **Step 5: Local dry run** against the real database: `python -m app.tools.compact`, then `--show`. Read the output with the owner's data in mind, and report counts only in chat.
- [ ] **Step 6: Commit** "Add python -m app.tools.compact: a dry run by default, --apply to write".

### Task 6: Nightly GitHub Actions run, and the docs

**Files:**
- Create: `.github/workflows/compaction.yml`, `voice/tests/test_workflow.py`
- Modify: `CLAUDE.md` (Commands: the compact tool and the workflow), design doc (no changes expected)

**Interfaces:**
- Consumes: the CLI (Task 5).

- [ ] **Step 1: Failing test** `test_workflow.py`.
  - The model ids in the workflow's `env` equal `GEMINI_FLASH_MODEL` and `GEMINI_EMBED_MODEL` in `voice/.env.example`.
  - The cron is `17 8 * * *`.
  - `--show` never appears.
  - Apply needs `vars.COMPACTION_APPLY == '1'` on a schedule, or the `apply` input on a manual run.
  - `permissions: contents: read`.
  - Parse with plain text and regex. There's no PyYAML in the requirements.
- [ ] **Step 2: Write the workflow.**
  - Triggers: `schedule` and `workflow_dispatch` (boolean input `apply`, default false). `concurrency: compaction`, `timeout-minutes: 15`, `runs-on: ubuntu-24.04`.
  - Steps: `actions/checkout@v4`, then `actions/setup-python@v5` with `python-version: "3.14.6"` (the Dockerfile's) and `cache: pip`, then `pip install -r voice/requirements.txt`.
  - The run step, in `voice/`, sets `APPLY: ${{ (github.event_name == 'workflow_dispatch' && inputs.apply) || (github.event_name == 'schedule' && vars.COMPACTION_APPLY == '1') }}`, then runs `python -m app.tools.compact` and adds `--apply` when `$APPLY` is `true`.
  - Env: the secrets `DATABASE_URL` and `GEMINI_API_KEY`, and the plain model ids.
- [ ] **Step 3: Run** `pytest tests/test_workflow.py -q`. It should PASS.
- [ ] **Step 4: CLAUDE.md.**
  - Under the voice server commands: `python -m app.tools.compact` (dry run), `--show` and `--apply`.
  - The nightly workflow, with its two secrets and the `COMPACTION_APPLY` variable.
- [ ] **Step 5: Commit** "Run compaction nightly on GitHub Actions, as a dry run until COMPACTION_APPLY=1".

### Task 7: E4 in the eval harness

**Files:**
- Modify: `evals/experiments.py`, `evals/ingest.py`, `evals/run.py` (only if it needs to know about E4's change suffix)
- Test: `evals/tests/test_experiments.py`, `evals/tests/test_ingest.py`

**Interfaces:**
- Consumes: `compact_user`, `Judgement` and `judge_prompt` (Tasks 3–4).
- Produces:
  - `Config.compaction: str = "none"`, and `EXPERIMENTS["E4"] = ("compaction", ("none", "merge", "nightly"))`.
  - `user_id_for(storage, persona_id, compaction="none")`. With `"none"`, the id is unchanged, so E1–E3 ids stay stable.
  - `ingest(..., compaction="none", after_day: Callable[[UUID, datetime], None] | None = None)`. `after_day` is called after a persona's last session on each date, with `night = that date + 1 day at 08:00 UTC`.
  - `Services.compact_judge: Callable[[str], Judgement]`, cached in `evals/.cache/compact/` keyed by model, prompt text and the prompt.
  - E4 rows' `change` is the given text plus ` (memories after: N)`, where N is the persona-summed current memory count of that arm.

- [ ] **Step 1: Failing tests.**
  - `test_ingest.py::test_after_day_runs_once_per_eval_date_per_persona_after_its_last_session`.
  - `test_ingest.py::test_compaction_arms_get_their_own_user_ids_and_none_keeps_the_old_ones`.
  - `test_experiments.py::test_e4_runs_three_arms_and_only_nightly_drops_after_a_month`: with a fake judge and the fake services pattern already in the file, `merge` calls `compact_user` with `drops=False`. `nightly` makes one extra call with `drops=True` at `last session + 31 days`. Follow-ups are always False.
  - `test_experiments.py::test_e4_change_text_carries_the_memory_count`.
- [ ] **Step 2: Run** `pytest evals/tests -q`. It should FAIL.
- [ ] **Step 3: Implement.** In `run_experiment`, ingest once per distinct `(storage, compaction)`. For `merge` and `nightly`, pass an `after_day` that calls `compact_user(conn, uid, now=night, judge=services.compact_judge, embed=services.embed_documents, apply=True, drops=False, followups=False, tracked_since=None, schema=schema)`. Probes search the arm's own user id.
- [ ] **Step 4: Run** `pytest evals/tests -q`. It should PASS.
- [ ] **Step 5: Commit** "Add E4 to the eval harness: none, merge, and nightly with drops a month on".

### Task 8: Calibrate, measure, record

**Files:**
- Modify: `voice/app/memory/compact.py` (`SIMILARITY`, if calibration moves it), `evals/results.csv` (harness rows only), `docs/superpowers/specs/2026-12-12-compaction-design.md` (Results), `docs/spec.md` (move E4 out of the deferred list, if it ran)

- [ ] **Step 1: Calibrate.**
  - Run `python -m evals.run --experiment E1 --variant atomic --change "baseline before E4: compaction branch"`. That reuses the cached extractions and fills the `evals` schema.
  - In a scratch script (in the scratchpad, not the repo), print the cosine similarities between the atomic memories that cite each superseding fact pair from the eval set (for example maya-f01/f02 and maya-f09/f10), and the 95th percentile of similarity between unrelated memories of one kind.
  - Set `SIMILARITY` just below the lowest true pair, unless that's under the unrelated 95th percentile. In that case, say so and keep 0.80.
  - Record the numbers in the design doc.
- [ ] **Step 2: Commit** the threshold. The memory-evals skill wants the measured code committed first.
- [ ] **Step 3: Run E4.** `python -m evals.run --experiment E4 --change "compaction: nightly merge and supersede after each eval day; nightly adds drops a month on"`.
  - Before the run, tell the owner that it spends up to about 33 Flash calls, shared with live extraction's 20 a day, so it may finish the next day from the cache.
  - A run cut short by a rate limit isn't logged.
- [ ] **Step 4: Report** in the memory-evals table format (baseline: E1 atomic at this commit). Give the verdict per arm. Write Results in the design doc: the threshold numbers, the E4 rows, the opener samples from Task 2 and the local dry-run counts from Task 5.
- [ ] **Step 5: Full check.** Run `pytest` (voice), the DB tests and `pytest evals/tests`. All should be green.
- [ ] **Step 6: Commit** "Log E4 and record compaction's results".
- [ ] **Step 7: Final whole-branch review** by a fresh reviewer, then superpowers:finishing-a-development-branch. Don't merge, push, push the migration or add GitHub secrets without the owner's go-ahead.
