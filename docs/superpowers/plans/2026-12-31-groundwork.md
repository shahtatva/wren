# Groundwork (Step 0) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every push runs every test, nothing on this machine touches the production database by accident, and the project's brief says the mock interview comes first.

**Architecture:** Supabase's own Postgres runs in Docker, built from `supabase/migrations/` plus a seed file, here and on GitHub. `voice/.env` points at it. Production's address moves to `voice/.env.production`, which three tools read only when given `--production`. Database tests and `evals.run` refuse any database that isn't on this machine.

**Tech Stack:** Supabase CLI 2.121.0 through npx, Docker Desktop, Postgres 17 with pgvector, Python 3.14 and pytest, GitHub Actions, Node 24.

**Spec:** [guided mock design](../specs/2026-12-31-guided-mock-design.md), "Step 0: groundwork". Approved by the owner on 2026-12-31. Step 1 gets its own plan.

## Global Constraints

- **Before anything is pushed, merged or deployed, ask the owner.** Pushing `master` redeploys the voice server.
- Work on branch `groundwork`, from `master` 7ecc7ea, in the main checkout. `voice/.env`, `voice/.venv`, `web/node_modules` and `evals/.cache` are git-ignored and exist only there.
- `web/.vercelignore` has an uncommitted change of the owner's. Leave it out of every commit.
- Never print, log or commit a connection string or key. The one exception is the local address, whose password is Supabase's public default: `postgresql://postgres:postgres@127.0.0.1:54322/postgres`.
- The repo is public. Keep the owner's personal details out of commits.
- No new dependency and no paid service.
- No change to migrations, extraction, retrieval, ranking, prompts or turn timing.
- The browser tests stay manual.

**The full check.** `test_session.py` waits in real time, so split it. This takes about 30 s instead of 100 s. Run it from `voice/` in Git Bash with `.venv` active:

```bash
T=$(mktemp -d)
python -m pytest --collect-only -q tests/test_session.py | tr -d '\r' | grep '::' > "$T/ids"
split -n r/4 "$T/ids" "$T/part."
for p in "$T"/part.*; do python -m pytest -q -p no:cacheprovider "@$(cygpath -m "$p")" & done
python -m pytest -q -p no:cacheprovider --ignore=tests/test_session.py &
wait
```

Before this plan, a clean clone with no `.env` files gave: voice 1,906 passed and 68 skipped (the database tests), evals 64, web 151, lint and build clean.

## Review Focus

1. **Someone forgets `--production`.** The tool runs on the local database, finds nothing, and looks finished. It must say which database it used. (Task 3)
2. **`--production` with no production file, or one without the address.** It must stop, never fall back to the local database. (Task 3)
3. **An address that is only partly local,** such as two hosts, a `hostaddr` elsewhere, or no host at all. It counts as remote. (Task 2)
4. **The override is set to `0`, blank or `yes`.** Only `1` turns the guard off. (Task 2)
5. **Docker isn't running.** All 68 database tests should fail at once with one line saying what to start, not time out one by one. (Task 2)

---

### Task 1: A local database that passes today's database tests

**Files:**
- Create: `supabase/config.toml`, `supabase/seed.sql`
- Modify: `.gitignore`
- Test: `voice/tests/test_store_db.py`

**Interfaces:**
- Produces: a database at the local address above, with all four migrations recorded, and the seed user `00000000-0000-4000-8000-000000000001`.

- [ ] **Step 1: Start the branch.** `git switch -c groundwork`, then commit the design doc and this plan.

- [ ] **Step 2: Write `supabase/config.toml`.** This CLI version has already parsed it without errors.

```toml
# The local database only: npx supabase@2.121.0 db start. Production's settings live in its dashboard.
project_id = "wren"

[db]
port = 54322
shadow_port = 54320
major_version = 17 # keep equal to production's

[db.seed]
enabled = true
sql_paths = ["./seed.sql"]

# On, because its migrations build auth.users, which every Wren table references.
[auth]
enabled = true
site_url = "http://localhost:3000"
```

Then add `[api]`, `[realtime]`, `[storage]`, `[studio]`, `[local_smtp]`, `[edge_runtime]` and `[analytics]`, each with `enabled = false`. Add `supabase/.branches/` to `.gitignore`, because the CLI writes there.

- [ ] **Step 3: Start it.** If `docker info` fails, ask the owner to open Docker Desktop. Then, from the repo root: `npx --yes supabase@2.121.0 db start`. The first start downloads the images. Expected: exit 0, with the four migrations applied.

- [ ] **Step 4: GATE. Run the existing database tests, unchanged, against it.** An exported address beats `voice/.env`.

```bash
cd voice && WREN_DB_TESTS=1 DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:54322/postgres \
  python -m pytest -q tests/test_store_db.py tests/test_compact_db.py
```

Expected: 68 passed. If any fail, find out why (superpowers:systematic-debugging) and tell the owner before going on. Don't edit a migration to make the local database pass: production already runs them.

- [ ] **Step 5: Write the failing seed test** in `test_store_db.py`

```python
SEED_USER = UUID("00000000-0000-4000-8000-000000000001")  # supabase/seed.sql, and WREN_DEV_USER_ID in .env.example


def test_the_seed_gives_a_ready_dev_user_and_is_safe_to_run_twice(db):
    from evals.schema import split_statements

    conn, _, _ = db
    conn.execute("delete from auth.users where id = %s", (SEED_USER,))  # rolled back, like everything here
    for _ in range(2):
        for statement in split_statements((REPO / "supabase" / "seed.sql").read_text(encoding="utf-8")):
            conn.execute(statement)
    assert user_exists(conn, SEED_USER) and age_confirmed(conn, SEED_USER)
    with as_user(conn, SEED_USER):
        assert load_profile(conn, SEED_USER).display_name == "Sam"
        assert [item.company for _, item in current_pipeline(conn, SEED_USER)] == ["Velloway"]
```

Run it with the Step 4 settings. Expected: FAIL, `seed.sql` not found.

- [ ] **Step 6: Write `supabase/seed.sql`.** Three inserts, each ending `on conflict do nothing`. The pipeline row needs a fixed id for that to work. The header comment says that `db start` (first time) and `db reset` run this file, and `db push` never does.

| Table | Values |
| --- | --- |
| `auth.users` | the seed id, aud and role `authenticated`, `dev@example.test` |
| `public.profiles` | `Sam`, "Two years in customer support, moving into sales", target role "Business development representative", `America/Chicago`, `age_confirmed_at = now()` |
| `public.pipeline` | id `00000000-0000-4000-8000-000000000002`, `Velloway`, "Business development representative", "recruiter screen", `current_date + 3`, `14:00` |

- [ ] **Step 7: Run the seed test, then `npx --yes supabase@2.121.0 db reset`, then Step 4 again.** Expected: PASS, exit 0, 69 passed.

- [ ] **Step 8: Commit** the config, seed, `.gitignore` and test: `Add a local database: Supabase's Postgres in Docker, with a made-up dev user`

---

### Task 2: Tests and evals refuse a database that isn't on this machine

**Files:**
- Modify: `voice/app/config.py`, `voice/tests/test_store_db.py` (the `db` fixture, the statement-timeout test, the docstring), `evals/run.py`
- Create: `voice/tests/conftest.py`
- Test: `voice/tests/test_config.py`, `evals/tests/test_run.py`

**Interfaces:**
- Produces, in `app.config`:
  - `class RemoteDatabase(RuntimeError)`
  - `load_database_url() -> str`: reads `ENV_FILE`, needs only `DATABASE_URL`, raises `MissingSetting`
  - `is_local_database(url: str) -> bool`
  - `require_local_database(url: str, what: str) -> None`
- Produces, in `voice/tests/conftest.py`: the session fixture `database_url -> str`

- [ ] **Step 1: Write the failing tests** in `test_config.py`

```python
@pytest.mark.parametrize(("url", "local"), [
    ("postgresql://postgres:postgres@127.0.0.1:54322/postgres", True),
    ("postgresql://p@localhost/postgres", True),
    ("postgresql://p@[::1]:54322/postgres", True),
    ("host=127.0.0.1 dbname=postgres", True),
    ("postgresql://u:p@db.example.com:5432/postgres", False),
    ("postgresql://u:p@127.0.0.1,db.example.com/postgres", False),
    ("postgresql://u:p@localhost/postgres?hostaddr=203.0.113.7", False),
    ("postgresql://u:p@localhost.example.com/postgres", False),
    ("postgresql:///postgres", False),  # no host: PGHOST could send it anywhere
    ("not a url", False),
    ("", False),
])
def test_only_an_address_wholly_on_this_machine_is_local(url, local):
    assert config.is_local_database(url) is local


def test_a_remote_database_is_refused_unless_the_override_is_1(monkeypatch):
    url = "postgresql://someone:hunter2@db.example.com/postgres"
    for value in (None, "", "0", "yes"):
        monkeypatch.delenv("WREN_ALLOW_REMOTE_DB", raising=False)
        if value is not None:
            monkeypatch.setenv("WREN_ALLOW_REMOTE_DB", value)
        with pytest.raises(config.RemoteDatabase, match="The database tests") as refused:
            config.require_local_database(url, "The database tests")
        assert "hunter2" not in str(refused.value) and "db.example.com" not in str(refused.value)
    monkeypatch.setenv("WREN_ALLOW_REMOTE_DB", "1")
    config.require_local_database(url, "The database tests")
```

And `test_the_database_url_loads_with_no_other_key_set`: with every other name in `NAMES` deleted, `load_database_url()` returns the address. With `DATABASE_URL` blank, it raises `MissingSetting`.

- [ ] **Step 2: Write the failing eval test** in `test_run.py`. The `harness` fixture's `load_settings` now returns `SimpleNamespace(database_url=<the local address>)`, and it deletes `WREN_ALLOW_REMOTE_DB`.

```python
def test_a_remote_database_runs_nothing(harness, monkeypatch, capsys):
    remote = SimpleNamespace(database_url="postgresql://someone:hunter2@db.example.com/postgres")
    monkeypatch.setattr(run, "load_settings", lambda: remote)
    monkeypatch.setitem(run.RUNNERS, "E1", lambda *args: pytest.fail("ran against a remote database"))
    assert run.main(["--experiment", "E1", "--change", "x"]) == 1
    out = capsys.readouterr().out
    assert harness == [] and "WREN_ALLOW_REMOTE_DB" in out and "hunter2" not in out
```

- [ ] **Step 3: Run both files.** Expected: the new tests FAIL.

- [ ] **Step 4: Implement the three functions.** Parse with `psycopg.conninfo.conninfo_to_dict`; an address it can't parse isn't local. An address is local when it names a host, and every entry in `host` and `hostaddr` (both can be comma-separated) is `localhost`, `127.0.0.1` or `::1`. The refusal says `{what} only run on a database on this machine`, how to start one, and that `WREN_ALLOW_REMOTE_DB=1` overrides it.

- [ ] **Step 5: Guard `evals.run`.** After the eval set is checked, load the settings once, call `require_local_database(settings.database_url, "Evals")`, print the message and return 1 if it refuses.

- [ ] **Step 6: Add the `database_url` fixture** (session scope, so one failure answers for all 68 tests). It calls `load_database_url()`, then the guard, then opens one connection. If nothing answers, it calls `pytest.fail` with `pytrace=False` and: "No database answered on this machine. Open Docker Desktop, then run `npx supabase@2.121.0 db start` from the repo root." The `db` fixture and the statement-timeout test take it in place of `load_settings()`, so the database tests need no API keys.

- [ ] **Step 7: Check all three outcomes** with `WREN_DB_TESTS=1` and the two database test files:

| `DATABASE_URL` | Expected |
| --- | --- |
| the local address | 69 passed |
| `postgresql://u:p@db.example.com/postgres` | 69 errors in seconds, all `RemoteDatabase` |
| `postgresql://postgres:postgres@127.0.0.1:1/postgres` | 69 errors in seconds, all naming Docker Desktop |

- [ ] **Step 8: Run the full check and `pytest evals/tests`, then commit:** `Refuse to run database tests or evals on a database that isn't on this machine`

---

### Task 3: Production only when asked

**Files:**
- Modify: `voice/app/config.py`, `voice/app/tools/compact.py`, `voice/app/tools/extract_sessions.py`, `voice/app/tools/ttfa_report.py`, `voice/.env.example`, `CLAUDE.md` (Commands)
- Owner's files, never committed: `voice/.env`, `voice/.env.production`
- Test: `voice/tests/test_config.py`, `voice/tests/test_tools.py`, `voice/tests/test_workflow.py`

**Interfaces:**
- Consumes: `load_database_url`, `is_local_database` (Task 2)
- Produces, in `app.config`:
  - `PRODUCTION_ENV_FILE: Path` (`voice/.env.production`)
  - `use_production_database() -> None`: puts that file's `DATABASE_URL`, and nothing else from it, into the environment, over any value already there
  - `describe_database(url: str) -> str`: `"database: this machine"` or `"database: remote"`

- [ ] **Step 1: Write the failing config tests.** Point `ENV_FILE` and `PRODUCTION_ENV_FILE` at files in `tmp_path`.
  - `test_production_is_read_only_when_asked`: `load_database_url()` gives the local address before `use_production_database()` and the production one after it. Another key in the production file isn't loaded.
  - `test_a_missing_production_address_never_falls_back`: with no file, and with a file that lacks `DATABASE_URL`, `use_production_database()` raises `MissingSetting` naming `.env.production`, and `DATABASE_URL` is unchanged.
  - `test_the_example_env_is_ready_for_local_use`: in `.env.example`, `is_local_database(DATABASE_URL)` is true, and `WREN_DEV_USER_ID` appears in `supabase/seed.sql`.

- [ ] **Step 2: Write the failing tool tests.**
  - For each of the three tools: `--production` calls `use_production_database` once, before the work starts. Without the flag it's never called.
  - `compact.run_all` and `ttfa_report.load_session` print the `describe_database` line. So does `extract_sessions.main` when it builds its own job.
  - `ttfa_report --production` without `--session` exits with a usage error, because the log file isn't a database.
  - In `test_workflow.py`: `compaction.yml` doesn't contain `--production`, since it passes its address in the environment.

- [ ] **Step 3: Run them.** Expected: FAIL. Implement. `ttfa_report.load_session` uses `load_database_url()` in place of its own copy, and still exits with a message when the address is missing. Run them again. Expected: PASS.

- [ ] **Step 4: Update `.env.example`.**
  - `DATABASE_URL` holds the local address. Its comment says production's goes in `voice/.env.production` (one line, git-ignored) and keeps the pooler and `sslmode=require` advice for it.
  - `WREN_DEV_USER_ID` holds the seed id. Its comment still says to leave it unset on any deployed server.
  - The `WREN_EXTRACT_SESSIONS` comments here, in `config.py` and in `test_config.py` say a local server shares production. That stops being true. The reason to leave it off locally is that extraction spends Flash's 20 calls a day, which the live app shares.

- [ ] **Step 5: Switch this machine over.** `voice/.env.production` doesn't exist yet; if it does, stop and look. With a script that prints key names only, move the `DATABASE_URL` line from `voice/.env` into it, then put the local address and `WREN_DEV_USER_ID=<seed id>` in `voice/.env`. Every other line stays as it is. Check that `git status --short` lists neither file.

- [ ] **Step 6: Try both from `voice/`.** Neither calls a model or writes anything.
  - `python -m app.tools.extract_sessions --dry-run` prints `database: this machine` and `0 waiting`.
  - `python -m app.tools.extract_sessions --dry-run --production` prints `database: remote` and a count. Also confirm that production's `show server_version` starts with 17. Production was paused on 2026-12-31. If it still is, record both as not checked and tell the owner.

- [ ] **Step 7: Update CLAUDE.md's Commands.**
  - **Local database:** start it with `npx supabase@2.121.0 db start` (Docker Desktop open). After pulling a new migration, run `migration up`. `db reset` rebuilds it and refreshes the seed interview's date.
  - **Database tests:** they use the local database and refuse any other.
  - **Talk to Wren locally:** the dev user is the seed user. If the browser is signed in on localhost, sign out once, because that account exists only in production.
  - **Production:** `compact`, `extract_sessions` and `ttfa_report --session` take `--production`. `db push --db-url` takes the address from `voice/.env.production`, and never with `--include-seed`.
  - **Evals:** each run rebuilds the `evals` schema in the local database.

- [ ] **Step 8: Run the full check and the database tests, then commit:** `Keep production's database address in its own file, read only with --production`

---

### Task 4: Every test on every push

**Files:**
- Create: `.github/workflows/tests.yml`
- Test: `voice/tests/test_workflow.py`

**Interfaces:**
- Consumes: the local database (Task 1), and database tests that need only `DATABASE_URL` (Task 2)
- Produces: four checks on every commit, `voice`, `voice-db`, `evals` and `web`

- [ ] **Step 1: Write the failing tests** (`TESTS` is the new file's path)

```python
def test_every_push_and_pull_request_runs_all_four_jobs_with_no_secrets():
    text = TESTS.read_text(encoding="utf-8")
    assert re.search(r"^on:\n  push:\n  pull_request:\n\n", text, re.MULTILINE)  # no branch or path filter
    assert re.search(r"permissions:\s*\n\s*contents:\s*read", text)
    assert "secrets." not in text
    assert re.findall(r"^  ([a-z-]+):$", text.split("\njobs:\n")[1], re.MULTILINE) == ["voice", "voice-db", "evals", "web"]


def test_the_database_job_uses_a_local_database_and_the_documented_cli():
    text, cli = TESTS.read_text(encoding="utf-8"), re.compile(r"supabase@(\d+\.\d+\.\d+)")
    assert "DATABASE_URL: postgresql://postgres:postgres@127.0.0.1:54322/postgres" in text
    assert set(cli.findall(text)) == set(cli.findall((REPO / "CLAUDE.md").read_text(encoding="utf-8")))
```

- [ ] **Step 2: Run them.** Expected: FAIL, no such file.

- [ ] **Step 3: Write `tests.yml`**

```yaml
# Every test, on every push and pull request. Render deploys voice/ from master once these pass (Auto-Deploy: After
# CI Checks Pass), and never deploys a commit that has no checks, so nothing here is filtered by path.
# No real keys: the database is built here from supabase/, and the tests fake every other service.

name: Tests

on:
  push:
  pull_request:

permissions:
  contents: read

concurrency:
  group: tests-${{ github.ref }}
  cancel-in-progress: ${{ github.ref != 'refs/heads/master' }}

jobs:
  voice:
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-python@v6
        with: { python-version: "3.14", cache: pip, cache-dependency-path: voice/requirements*.txt }
      - run: pip install -r voice/requirements-dev.txt
      - run: pytest -q
        working-directory: voice

  voice-db:
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-node@v6
        with: { node-version: "24" }
      - uses: actions/setup-python@v6
        with: { python-version: "3.14", cache: pip, cache-dependency-path: voice/requirements*.txt }
      - run: pip install -r voice/requirements-dev.txt
      - run: npx --yes supabase@2.121.0 db start
      - run: pytest -q tests/test_store_db.py tests/test_compact_db.py
        working-directory: voice
        env:
          WREN_DB_TESTS: "1"
          DATABASE_URL: postgresql://postgres:postgres@127.0.0.1:54322/postgres

  evals:
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-python@v6
        with:
          python-version: "3.14"
          cache: pip
          cache-dependency-path: |
            voice/requirements*.txt
            evals/requirements.txt
      - run: pip install -r evals/requirements.txt
      - run: pytest -q evals/tests

  web:
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    defaults:
      run:
        working-directory: web
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-node@v6
        with: { node-version: "24", cache: npm, cache-dependency-path: web/package-lock.json }
      - run: npm ci
      - run: npm run lint
      - run: npm test
      - run: npm run build
```

- [ ] **Step 4: Run the tests.** Expected: PASS. GitHub itself is checked in Task 7, because it needs a push.

- [ ] **Step 5: Commit:** `Run every test on every push: voice, its database tests, evals and web`

**Review checkpoint 1.** A fresh reviewer reads Tasks 1 to 4. Fix what's Important before Task 5.

---

### Task 5: The code reports the new speed target

The spec's 1.0 s target is written into four places. With the 1.5 s wait, nearly every spoken check-in now logs a warning.

**Files:**
- Modify: `voice/app/tools/ttfa_report.py`, `voice/app/tools/bench.py` (`report`), `voice/app/voice/metrics.py` (`TTFA_WARN_MS`, `log_turn`), `web/e2e/session_e2e.py:580`
- Test: `voice/tests/test_tools.py`, `voice/tests/test_metrics.py`

**Interfaces:**
- Produces: `ttfa_report.ready_share(records: list[dict]) -> int | None`, the percentage of turns with a `gate_wait_ms` whose value is above 0. `None` when no turn has one. Each `summarize` row gains `ready_pct`.

- [ ] **Step 1: Write the failing tests**

```python
def test_ready_share_counts_replies_that_were_ready_when_the_wait_ended():
    assert ready_share([{"gate_wait_ms": 900}, {"gate_wait_ms": 1}, {"gate_wait_ms": 0}, {"gate_wait_ms": None}, {}]) == 67
    assert ready_share([{"gate_wait_ms": None}, {}]) is None
```

In `test_summary_reports_how_long_ready_replies_waited_at_the_gate`, add: mock `ready_pct == 67`, check-in `ready_pct is None`. Replace `test_log_line_warns_over_1500ms` with `test_log_line_warns_when_the_reply_was_late`: `gate_wait_ms=0` logs a WARNING, `gate_wait_ms=300` and `None` log INFO, and the field checks on the message stay.

- [ ] **Step 2: Run them.** Expected: FAIL. Implement, with these outputs:
  - `ttfa_report` prints a `ready` column, and its last line is `Target (docs/spec.md): the reply is ready when Wren's wait ends (gate wait above 0) in 90% of spoken turns. Stage columns are medians.`
  - `bench` prints TTFA p50 and p95 with no target, then the ready share with `(target: 90%)`.
  - `session_e2e` notes `The reply wasn't ready when Wren's wait ended.` when `gate_wait_ms` is 0.
  - `TTFA_WARN_MS` is deleted. `ttfa_ms` is still recorded on every voice turn.

- [ ] **Step 3: Run the full check, then commit:** `Measure speed as the spec now does: was the reply ready when Wren's wait ended`

---

### Task 6: The brief

**Files:**
- Modify: `CLAUDE.md`, `docs/spec.md`, `docs/concept.md` (top only), `.claude/skills/memory-evals/SKILL.md` (one sentence)

- [ ] **Step 1: CLAUDE.md.** The title becomes `# Wren: voice mock interviews for job seekers`. The opening paragraph becomes:

> Wren is a voice-first mock interviewer for job seekers. It plays the interviewer out loud, then says what landed and what drifted, and it remembers every story, company and piece of feedback between sessions. **The mock interview is the main product.** Wren is also a portfolio piece that shows work with voice models and AI, so feedback, memory and speed get measured, not claimed.

In Repo layout, `supabase/` also holds the local database's config and seed. Under Rules, add: "Tests, evals and local runs use the database on this machine, never production." Every other rule, the memory design and the boundaries stay word for word.

- [ ] **Step 2: docs/spec.md.** Change the parts below. Features 3 to 8 and their checkboxes stay.
  - **Status line:** revised 2026-12-31, linking the guided mock design.
  - **Problem:** job seekers practice alone. Their answers run long on context and short on impact, and nobody tells them. Tools that could tell them forget the last session.
  - **Users:** people preparing for real interviews, starting with the builder. Hiring teams are the audience for the write-up, not users.
  - **Goals:** 1. Practice happens (whole mocks each week). 2. Feedback people can trust. 3. Feels live. 4. Remembers. 5. E1–E3 rerun from one command.
  - **Non-goals:** remove the compaction line, because it shipped. Add "On hold: new companion features, more memory experiments, more turn-timing tuning."
  - **Feature 1:** the first criterion becomes "The reply is ready when Wren's wait ends in 90% of spoken turns. Time to first audio is logged every turn."
  - **Feature 2:** retitle it "Mock interviews, with check-ins around them".
  - **Success metrics:** replace the whole table with this one.

| Metric | Definition | Target |
| --- | --- | --- |
| **Whole mocks** | Mocks that reach the debrief, each week | 3 |
| **Words per answer** | Median length of the user's answers in a mock | Set after the first five mocks |
| **Feedback accuracy** | Planted mistakes that Wren names | Set in step 2 |
| Reply ready | Spoken turns with `gate_wait_ms` above 0 | 90% |
| Recall@5 | Probes with a correct memory in the top 5 | ≥ 0.85 (stretch 0.90) |
| Stale-fact rate | Probes answered with a superseded fact | ≤ 5% |

- [ ] **Step 3: docs/concept.md.** Under the title, add a note: "Updated 2026-12-31. Wren now leads with the mock interview, for job seekers. The [spec](spec.md) is current. Everything from 'The pitch' down is the original October plan, kept as a record."

- [ ] **Step 4: memory-evals SKILL.md.** "Wren's memory system is the point of the project, and `evals/results.csv` is the evidence that it works." becomes "Wren's memory is what makes one mock build on the last, and `evals/results.csv` is the evidence that it works."

- [ ] **Step 5: Check for leftovers.** `grep -rnE "matter more than features|point of the project|p50 ≤ 1\.0|1000 / 1500|<= 1000 ms|p95 target" --include=*.md --include=*.py CLAUDE.md docs/spec.md .claude/skills voice/app web/e2e` finds nothing. Run `test_workflow.py`, which reads CLAUDE.md. Commit: `Put the mock interview first in the brief, with metrics that say if it helps`

---

### Task 7: Prove it

**Files:**
- Modify: `evals/results.csv` (rows added by the run)

- [ ] **Step 1: Run everything at once:** the full check, the database tests, `pytest evals/tests`, and in `web/`, lint, tests and build. Expected: no failures, and no skips in the two database files.

- [ ] **Step 2: Log the evals' new setup.** A dirty tree marks the rows `-dirty`, so stash only the owner's file (`git stash push web/.vercelignore`), and pop it straight after the run, even if the run fails.

```bash
python -m evals.run --experiment E2 --change "setup: first run on the local Docker database, not the hosted project; no memory code changed"
```

The last E2 run (2026-12-19) cached its model outputs, and the memory code hasn't changed since. So everything but latency should match it:

| Variant | Recall@5 | Tokens | Stale |
| --- | --- | --- | --- |
| raw | 1 | 134.5 | 0 |
| rewrite | 0.967 | 132.6 | 0.111 |
| hyde | 0.967 | 131.9 | 0 |

If a number differs, report it and find out why. Don't rerun until it matches. Commit the rows.

- [ ] **Step 3: Talk to Wren on the local database.** Start the voice server and the web app, then run `python web/e2e/session_e2e.py --mode text` from the repo root. Expected: its checks pass with memory on, as the seed user. Stop only the servers you started.

- [ ] **Step 4: Review checkpoint 2.** A fresh reviewer reads the whole branch.

- [ ] **Step 5: Ask the owner before pushing `groundwork`.** The push doesn't deploy anything. It does publish the branch, with the 7 `master` commits that aren't pushed yet. Then `gh run watch`. Expected: four green jobs.

- [ ] **Step 6: Hand over** with superpowers:finishing-a-development-branch. The owner's steps, in order:
  1. Restore the Supabase project, if it's still paused.
  2. In Render, set Auto-Deploy to "After CI Checks Pass".
  3. Say whether to merge and push `master`. That deploys this branch and the end-of-turn fix.
  4. Sign out once on localhost.
