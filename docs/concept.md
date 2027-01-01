# Job-Hunt Companion — Concept & Build Plan

> **Updated 2026-12-31.** Wren now leads with the mock interview, for job seekers. The [spec](spec.md) is current. Everything from "The pitch" down is the original October plan, kept as a record.

## The pitch

Build a voice-first job-hunt companion that remembers your whole search, then publish what you measured about its memory system. Working name: **Wren** (swap freely).

Wren is a small character you talk to every day of a job search. It rehearses interviews with you out loud, remembers every story, company and piece of feedback, and notices how you're holding up. It sits in the gap Tolan names: not a sex bot, not a productivity assistant, but something that sees and hears you while you do something hard.

Why this is the right thing to send Tolan:

- **Their careers page asks for exactly this.** They don't hire to a job description; the best thing to send is a link to something you made or wrote ([careers](https://www.tolans.com/careers)).
- **It proves you understand their hard problem.** Tolan's edge is memory and per-turn context, not the model ([OpenAI case study](https://openai.com/index/tolan/)). Wren rebuilds that architecture in a new domain and measures it.
- **It mixes practical and emotional, Tolan's sweet spot.** Their morning "intentions" feature grew from users sharing logistics and feelings in one breath ([interview](https://creativeconvictionpress.substack.com/p/why-a-little-alien-is-a-good-friend)). A job search is exactly that mix.
- **You are user zero.** You have run a dozen-plus interview preps this fall, so the data and the pain are real.

## Character and core loop

Wren is a coach-friend with a story, not a generic assistant. Borrow Tolan's trick: a character with a backstory makes mistakes charming instead of frustrating.

**Character seed (draft).** Wren is a small, curious bird who collects stories. It is endlessly interested in yours, a little nervous on interview days alongside you, and honest when an answer rambles. It can play other roles (a tough hiring manager, a friendly recruiter) and step back out as itself.

**The daily loop:**

1. **Morning check-in (proactive).** Wren opens with one thought for the day, built from memory: "Sprout screen is Thursday. Want to run your 'why sales' story once tonight?"
2. **Rehearsal (voice).** A mock interview tailored to a company in your pipeline. Wren switches into an interviewer persona, then back.
3. **Debrief.** Wren says what landed and what drifted, and asks how you feel about it.
4. **Memory update (background).** New stories, feedback, dates and mood are extracted and stored after the call.
5. **"What Wren knows" page.** Every memory is visible, editable and deletable. This is the trust feature and the best demo screen.

**Healthy by design:**

- Wren pushes outward: "Ask a friend to run this one with you" or "Who could refer you here?"
- Clear AI disclosure, 18+ only, no romance or therapy framing. This keeps it clear of the companion-bot laws now in 12 states ([Tech Policy Press](https://techpolicy.press/what-12-state-companion-bot-laws-demand-of-ai-providers)).
- Mood is used to adjust tone, never to diagnose. A crisis mention routes to real resources.

## Memory architecture

Extract memories, don't chunk transcripts. Token chunks split a story mid-sentence and bury one useful fact in filler. Instead, after each session an LLM pulls out short atomic memories, one claim each, and the raw transcript is kept only for audit and experiments.

**Six kinds of memory, stored by how they change:**

| Kind | Example | Where it lives | How it's recalled |
| --- | --- | --- | --- |
| Profile | MS in Information Management; targeting BDR and analyst roles | SQL row | Always in context |
| Pipeline | Sprout Social, recruiter screen, next Thursday | SQL table | Upcoming 7 days always in context; others by name |
| Story bank | Consulting-club client project, framed as a STAR story | SQL + embedding | Tag match on competency + vector search |
| Feedback patterns | Rambles on "tell me about yourself" | Atomic memory + embedding | Vector search |
| Episodes | Summary of each session | Atomic memory + embedding | Recency + vector search |
| Vibe | Nervous before panel interviews | Recent-window only | Last few sessions; decays |

Structured things (dates, stages, companies) belong in tables, not vectors. Fuzzy things (stories, patterns, feelings) get embedded.

**Each memory row carries:** text, kind, entities (companies, people), importance 1–5, created and last-used timestamps, source session, embedding, and a `superseded_by` link so corrections keep history.

**Rebuild the context every turn**, as Tolan does. Each turn assembles: persona card and tone guidance, profile, upcoming pipeline, a rolling summary plus the last \~6 raw turns, the top \~8 retrieved memories, and live signals (mode, time of day, days since last session).

**Retrieval recipe:**

1. A fast model turns the latest utterance into 2–3 questions ("What stories does the user have about leadership?").
2. Run vector search and Postgres keyword search for each question.
3. Merge the lists with reciprocal rank fusion, then boost by recency and importance.
4. Budget: retrieval under \~300 ms so the reply still starts in about a second.

**Compaction job** (nightly, or every few sessions): merge near-duplicates, let newer facts supersede older ones (the screen moved from Thursday to Friday), turn past interview dates into "how did it go?" prompts, and drop low-value entries.

&#91;embedded content: one conversational turn · live path and background memory\]

Only the top two rows sit in the live path, which must fit a roughly one-second budget. Extraction and merging run after the call, so they never slow a reply.

## Memory experiments

Run five head-to-head experiments on one fixed eval set, and publish the numbers. The measurements are what turn a demo into a portfolio piece.

| # | Question | Variants | Metrics |
| --- | --- | --- | --- |
| E1 | What unit should be stored? | 512-token transcript chunks · one chunk per turn · extracted atomic memories | Recall@5, tokens injected per turn |
| E2 | What should be searched with? | Raw utterance · 2–3 synthesized questions · a hypothetical answer (HyDE) | Recall@5, added latency (ms) |
| E3 | How should results be ranked? | Vector only · vector + keyword with rank fusion · plus recency and importance boost | Recall@5, stale-fact rate |
| E4 | Does compaction pay off? | No compaction · nightly merge and supersede | Memory count after 30 sessions, contradiction rate, recall |
| E5 | Which embedding model? | Free local model in the browser or server · Gemini embeddings (free tier) | Recall@5, latency, cost |

**Eval set:**

- **Synthetic sessions.** Generate \~30 scripted sessions for 3 made-up job seekers. Plant facts on purpose: a story told twice with different details, an interview that gets rescheduled, a company that rejects then re-engages.
- **Probe questions.** Write \~60 questions with known answers, such as "Which interview moved?" or "What is my strongest leadership story?"
- **Grading.** Recall@5 checks whether the right memory was retrieved (deterministic). An LLM judge scores whether the final reply used it correctly.
- **Real-use signal.** Count "I already told you that" moments in your own sessions. Tolan tracked memory misses through in-product frustration signals too ([OpenAI](https://openai.com/index/tolan/)).

Keep the eval harness as a script you can rerun after every change; that is the GTM-engineering habit showing through.

## Tech stack and cost

Expected out-of-pocket cost is $0, comfortably inside the $10 cap. Use a cascaded pipeline (speech-to-text, then LLM, then text-to-speech) rather than speech-to-speech, because it lets you control the context window every turn, which is the thing you want to experiment with.

| Layer | Pick | Free path | Fallback |
| --- | --- | --- | --- |
| Web + mobile | Next.js as an installable PWA | Free hosting tier (e.g. Vercel) | Plain React + Vite |
| Voice server | FastAPI with a WebSocket loop | Free container tier; cold starts are fine for demos | Pipecat (open source) if you want a framework |
| Speech-to-text | Deepgram Nova-3, streaming | $200 credit, no card, no expiry ([Deepgram pricing](https://www.happyrobot.ai/hub/deepgram-pricing)) | Groq Whisper, free tier ([Groq](https://eesel.ai/blog/groq-pricing)) |
| Conversation LLM | A fast open model on Groq | Free tier, rate-limited | Gemini Flash, free tier |
| Background LLM (extraction, compaction) | Gemini Flash | Free tier | Same model on Groq |
| Text-to-speech | Deepgram Aura-2 | Same $200 credit | Browser speech synthesis (free, more robotic) |
| Embeddings | Gemini embeddings or a local open model | Free | Compared in E5 |
| Database | Supabase Postgres with pgvector + full-text | Free tier | Local Postgres |

**Cost per session (estimate).** A 15-minute rehearsal is about $0.12 of speech-to-text at $0.0077/min ([DailyFix](https://dailyaifixs.com/blog/deepgram-pricing-2026-the-sub-cent-myth)) plus about $0.18 for \~6,000 characters of speech at $0.030 per 1,000 ([costbench](https://www.costbench.com/software/ai-transcription-apis/deepgram/)). That is roughly $0.30, so the credit covers about 600 sessions.

**Optional comparison.** Gemini's Live API offers speech-to-speech on a free tier ([Google pricing](https://ai.google.dev/gemini-api/docs/pricing?authuser=3)). Build a second mode on it late and compare time-to-first-audio against the cascade.

**Caveats.** Free tiers change without notice, and some free tiers allow the provider to use your data. Only you and consenting testers should use the free-tier build.

## MVP scope

Version 1 is one excellent voice conversation that remembers, not a full product.

**In:**

- Voice conversation in the browser with barge-in (you can interrupt Wren)
- Two modes: chat check-in and mock interview, with a persona switch
- Pipeline entry by voice ("I have a Sprout screen Thursday")
- Memory extraction after each session, per-turn context rebuild, hybrid retrieval
- "What Wren knows" page: view, edit, delete memories
- One proactive opener built from upcoming pipeline dates
- Eval harness with E1–E3 results

**Out (for later):**

- Accounts for strangers, payments, native app-store apps
- Animated 3D character (a simple illustrated avatar is enough)
- Calendar, email or job-board integrations
- Push notifications (the proactive opener appears when you open the app)
- Resume or cover-letter generation

## Six-week build plan

Build memory before voice, so the experiments start in week 2 instead of week 5. Plan for roughly 15–20 hours a week; stretch to eight weeks alongside interviews if needed.

&#91;embedded content: 6-week build plan · 3 phases, 3 gates\]

If a gate fails, fix that layer before moving on. A great voice on weak memory is just another chatbot.

Step-by-step Claude Code prompts for every week: Claude Code runbook

