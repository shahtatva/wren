# Wren: voice mock interviews for job seekers

Wren is a voice-first mock interviewer for job seekers. It plays the interviewer out loud, then says what landed and what drifted, and it remembers every story, company and piece of feedback between sessions. **The mock interview is the main product.** Wren is also a portfolio piece that shows work with voice models and AI, so feedback, memory and speed get measured, not claimed.

Full concept: `docs/concept.md` · Spec: `docs/spec.md` · Current sprint: `docs/sprints/`

## Repo layout

- `web/`: Next.js (App Router, TypeScript, Tailwind), installable PWA. Deployed on Vercel.
- `voice/`: FastAPI. Holds the WebSocket voice loop and the `/turn` logic. **Not deployed on Vercel**, because Vercel functions can't hold long-lived audio connections. It runs on a free container host instead.
- `evals/`: Python eval harness. Results go in `evals/results.csv`.
- `supabase/`: SQL migrations, plus the local database's config and seed. Postgres with pgvector and full-text search.
- `docs/`: concept, spec, sprints, research, write-up, weekly log.

## Voice pipeline (cascade, not speech-to-speech)

Browser mic → WebSocket → Deepgram Nova-3 streaming speech-to-text → `/turn` → LLM → Deepgram Aura-2 streaming text-to-speech → browser playback.

- Conversation LLM: a fast model on Groq. Background work (extraction, compaction): Gemini Flash.
- Barge-in: when the user starts speaking, stop playback and cancel the reply in flight.
- A cascade is used on purpose, so the context window can be controlled every turn.

## Memory design (do not change without running evals)

- **Extract, don't chunk.** After each session, extract atomic memories (one claim each). Keep raw transcripts only for audit and evals.
- **Memory kinds:**
  - profile (SQL row)
  - pipeline (SQL table)
  - job (SQL table): the description and its planned questions. Only a mock reads it.
  - story bank (SQL table + embedding)
  - feedback patterns (embedded memory)
  - episodes (embedded memory)
  - vibe (recent window only; it decays)
- **Structured vs fuzzy:** dates, stages and companies go in tables. Stories, patterns and feelings get embedded.
- **Every memory row carries:** kind, text, entities, importance 1–5, timestamps, source session, embedding, tsvector, and `superseded_by`.
- **Rebuild the context from scratch every turn** from:
  - persona card and tone guidance
  - profile
  - next 7 days of pipeline
  - rolling summary plus the last 6 turns
  - the top ~8 retrieved memories
  - live signals: mode, time of day, days since the last session
- **Retrieval:**
  1. The latest user message, as said, is the search query. A fast model used to rewrite it into 2–3 questions first; E2 (2026-12-19) found that cost about 435 ms a turn and gained no recall.
  2. `hybrid_search()` runs vector and full-text search for it.
  3. Results are merged with reciprocal rank fusion, then boosted by recency and importance.
  4. Budget: under 300 ms.
- **Compaction (twice a week, active users):** merge near-duplicates, let newer facts supersede older ones, turn past interview dates into "how did it go?" prompts, and drop low-value entries.

## Rules

- Never put API keys in client code. The browser talks only to `voice/`.
- Never commit `.env` files. Keep the `.env.example` files current.
- Any change to extraction, chunking, retrieval, ranking or embeddings: run the `memory-evals` skill and log the result.
- Any prompt, persona card or user-facing copy: follow the `wren-voice` skill.
- Text mode must use the same pipeline as voice mode. Tests depend on it.
- Log time-to-first-audio on every voice turn. Don't slow down the live path.
- Row-level security stays on for every Supabase table.
- Tests, evals and local runs use the database on this machine, never production.
- Free tiers only. Ask before adding any paid service or new dependency with its own account.
- Show a plan before large changes (new architecture, schema changes, the voice loop).

## Wren's boundaries (product, not just copy)

18+ only. Wren discloses that it is an AI. No romance or therapy framing, and no diagnosing. Mood adjusts tone only. A crisis mention routes to real resources. Wren nudges the user toward real people: friends for mock interviews, referrals.

## Skills and when to use them

| Task | Skill |
| --- | --- |
| Spec, sprints, research synthesis, metrics | product-management |
| Schema, migrations, indexes, RLS, SQL functions | Supabase Agent Skills |
| UI and visual design | frontend-design |
| React/Next.js performance review | vercel-react-best-practices |
| Browser tests | webapp-testing |
| Deploying `web/` | Vercel plugin |
| Running and logging memory experiments | memory-evals (project skill) |
| Persona, prompts, copy | wren-voice (project skill) |

## Commands

Web (Next.js 16, run from `web/`):

- Install: `npm install`
- Dev server: `npm run dev` (http://localhost:3000)
- Lint / build: `npm run lint`, `npm run build`
- Tests: `npm test`
- Browser end-to-end, with both servers running: install `web/e2e/requirements.txt` into `voice/.venv`, then run `python web/e2e/voice_e2e.py` from the repo root
- Full text and voice sessions (the voice one plays `evals/audio/sample.wav` as the fake mic), same setup: `python web/e2e/session_e2e.py [--mode text|voice|both|practice]`
  - `--mode practice` adds a made-up job on `/practice`, starts its interview, answers once, steps out, and deletes the job.
  - To check that Wren waits through thinking pauses, play the paused sample instead: `python web/e2e/session_e2e.py --mode voice --sample evals/audio/paused-checkin.wav --reference "I have a phone screen with Acme on Thursday and I want to practice my opener"`. Rebuild that file with `python -m app.tools.paused_sample` (from `voice/`).
- Next.js 16 differs from older versions. Check `web/node_modules/next/dist/docs/` before using a Next API (see `web/AGENTS.md`).

Voice server (FastAPI, run from `voice/`):

- One-time setup: `python -m venv .venv`, then activate it (`.venv\Scripts\activate` on Windows, `source .venv/bin/activate` elsewhere), then `pip install -r requirements-dev.txt`
- Run: `uvicorn app.main:app --reload` (health check: http://localhost:8000/health)
- Tests: `pytest`
- Database tests: `WREN_DB_TESTS=1 pytest`, with the local database running. They work in a transaction and roll it back, and refuse any database that isn't on this machine (`WREN_ALLOW_REMOTE_DB=1` overrides that).
- Talk to Wren locally:
  1. Start the local database (see Database below). `voice/.env.example` already has its address and `WREN_DEV_USER_ID`, the made-up user from `supabase/seed.sql`. That id is accepted only from this machine.
  2. Run this server and the web app, then open http://localhost:3000/talk. If the browser is signed in there, sign out once: that account exists only in production.
  3. The timing panel shows in dev, or with `?debug=1`.
- Latency bench, with the server running: `python -m app.tools.bench --barge-in`
- Time-to-first-audio report from `voice/logs/turns.jsonl`: `python -m app.tools.ttfa_report`. Add `--session <id> --production` to read one production session instead.
- Check that no key reached the browser, after `npm run build`: `python -m app.tools.leak_check`
- Audition Wren's voice: `python -m app.tools.voices`
- Production's database: `compact`, `extract_sessions` and `ttfa_report --session` use the local database unless given `--production`, which reads the address from `voice/.env.production` (git-ignored). Each one prints which database it used.
- Memory compaction: `python -m app.tools.compact --production` does a dry run. It asks Gemini what it would merge, writes nothing, and prints counts per user. `--show` also prints each proposed change with its memory text (refused where `CI` is set), and `--apply` writes the changes.
  - It runs twice a week (Monday and Thursday nights) as `.github/workflows/compaction.yml`, only for users with a session in the last seven days, using the repo secrets `DATABASE_URL` and `GEMINI_API_KEY`.
  - A scheduled run stays a dry run until the repo variable `COMPACTION_APPLY` is `1`.
  - The repo is public, so its logs are counts only.
- Hear Wren's replies to scripted turns, after any change to a prompt that makes Wren speak: `python -m app.tools.samples --group checkin --runs 3`. After a change to the opener, run `--group opener`. It uses the real chat model and Groq's free tier, and flags replies that are long, ask two questions, or read badly aloud.
  - After a change to the interviewer: `python -m app.tools.samples --scenario thin --scenario ramble-in-role --scenario complete --scenario complete-why --runs 6`, then `--scenario full-mock --runs 3`. The first two should get a follow-up and the other two should move on, each at least 5 times in 6. Read the replies too: a follow-up can count and still miss the point.
  - Groq's free tier allowed 100 calls a day per model on 2027-01-01, and everything that uses the same Groq account shares them. The four scenes take 24, and a whole mock about 10. Once they're gone, the fallback model answers: check the "Models" line before trusting a count.
- Read the questions Wren would plan for a real job post, saving nothing: `python -m app.tools.plan_questions post.txt --company Brightloom --role BDR --type recruiter_screen`

Evals (run from the repo root, with `voice/.venv` active):

- One-time: `pip install -r evals/requirements.txt`
- Check the eval set: `python -m evals.evalset` (add `--show-probes maya` to hand-check probes)
- Generate missing transcripts: `python -m evals.generate` (`--model` picks another Gemini model)
- Run an experiment: `python -m evals.run --experiment E1 --change "what changed and why"` (E1–E3; `--variant` runs a subset). Each run rebuilds the `evals` schema in the local database and loads the eval set into it, and refuses any other database. API outputs are cached in `evals/.cache/`.
- Tests: `pytest evals/tests` from the repo root, and `pytest` from `voice/`

Database (Supabase CLI via npx, from the repo root):

- Local database, with Docker Desktop open: `npx supabase@2.121.0 db start`. Stop it with `npx supabase@2.121.0 stop`, which keeps its data.
  - After a new migration arrives: `npx supabase@2.121.0 migration up`.
  - Start over: `npx supabase@2.121.0 db reset`. It deletes the local data, applies every migration, and makes the made-up user's interview upcoming again.
- New migration: `npx supabase@2.121.0 migration new <name>`
- Apply to production, in PowerShell. It reads the address from the file, so it's never typed. Try it with `--dry-run` first:

  ```powershell
  npx --yes --loglevel=warn supabase@2.121.0 db push --db-url (voice\.venv\Scripts\python -c "from dotenv import dotenv_values; print(dotenv_values('voice/.env.production')['DATABASE_URL'])")
  ```

  - Keep `--loglevel=warn`. Without it, npx prints the whole command, password included.
  - Never add `--include-seed`: that's the made-up user.

Env: copy `web/.env.example` to `web/.env.local` and `voice/.env.example` to `voice/.env`.
