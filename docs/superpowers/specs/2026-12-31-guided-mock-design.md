# Guided mock: groundwork, and a mock that knows the job

2026-12-31, against master 7ecc7ea. Approved by the owner the same day. The plan for step 0: [groundwork](../plans/2026-12-31-groundwork.md).

## Why

Wren is for people practicing for real interviews, and the mock interview is the main product. It's also a portfolio piece that shows work with voice models and AI, so it still has to be measured.

The mistake it should help with most: answers that run long on context and short on impact. A good answer comes first, gives a little context, and trusts the interviewer to ask for more. So the interviewer has to be one who asks for more.

Today the mock is the thinnest part of Wren:

- No button starts one.
- The interviewer never sees the job description, so its questions are generic.
- Follow-ups use up its four questions.

The whole direction has four steps. This design covers steps 0 and 1. Each later step gets its own design.

| Step | What it adds |
| --- | --- |
| **0. Groundwork** | An updated brief, tests on every push, a database that isn't production |
| **1. A mock that knows the job** | A Practice page, saved jobs, planned questions, real follow-ups |
| 2. Feedback you can trust | A scorecard: answer first, length, setup vs action, result, own part |
| 3. Practice that builds | Try an answer again, aim at the weakest area, show change over time |

## Step 0: groundwork

**The brief.** CLAUDE.md, docs/spec.md and the top of docs/concept.md say what's above. Eval, security, free-tier and boundary rules don't change. The spec's metrics become:

| Metric | Target |
| --- | --- |
| Whole mocks finished each week | 3 |
| Words per answer | Set after the first five mocks |
| Feedback accuracy: planted mistakes that Wren names | Set in step 2 |
| Wren's reply is ready when its chosen wait ends (measured on its voice, not `gate_wait_ms` alone: see [spec.md](../../spec.md)) | 90% of spoken turns |
| Recall@5 and stale-fact rate | Unchanged |

The fourth replaces the 1.0 s target for spoken check-ins, which the 1.5 s wait rules out.

**Tests on every push.** A new workflow, `.github/workflows/tests.yml`, runs on every push and pull request, with no path filter. Four jobs run side by side: voice, voice database tests, evals, and web (lint, tests, build). It needs no real keys. The browser tests stay manual. In Render, the owner then sets Auto-Deploy to "After CI Checks Pass".

**A local database.** Tests, evals and local runs use Supabase's Postgres in Docker (`npx supabase db start`), built from the same migrations. CI uses it too.

- `supabase/seed.sql` adds a made-up user with a profile and one interview, for `WREN_DEV_USER_ID`.
- `voice/.env` points at the local database. Production's address moves to a separate git-ignored file, which only the tools that need it read, and only when asked.
- Database tests and `evals.run` refuse a database that isn't on this machine, unless an override is set.
- Eval speed numbers will shift, so the first run logs the new setup in its `change` line.

## Step 1: a mock that knows the job

### What you see

```
Practice                              Add a job
------------------------------------------------
Sprout Social · BDR · Recruiter screen
Thu, Jan 8 · 5 questions ready    [ Practice this ]

Velloway · Analyst · Hiring manager
No job description yet            [ Add it ]

No job in mind?               [ General interview ]
```

- **Adding a job:** company, role, interview type and the pasted description. Saving it plans the questions, which takes a few seconds.
- **Interviews Wren already knows** are listed too, with the date and with company and role filled in.
- **Practice this** opens the talk page, ready for that job. One tap on Wren starts it, because phones only allow sound after a tap.
- **The questions stay hidden,** as in a real interview. The page shows only how many there are.
- The home page's main button becomes "Practice an interview". "Talk to Wren" stays as the second.

### How the interview runs

1. **Wren opens** with a fixed line that says it's an AI, that it will play the interviewer, and that "step out" brings it back. This replaces the usual opener.
2. **The interviewer introduces itself and asks question one.** Both are ready in advance, so no model call delays the start.
3. **After each answer, the model does one of two things:** it asks one short follow-up about what the answer left out, or it reacts in one sentence. If it only reacts, the code asks the next planned question, word for word.
4. **One follow-up per question at most,** and it never uses up a planned question.
5. **Four planned questions, then "What questions do you have for me?"** The close and debrief work as they do today.

The code tells a follow-up from a reaction with the check the closing turn already uses (`_asks`, `_one_reaction`). The reply is held until it's whole, as openers are.

**Keeping count.** Each saved interviewer line records which planned question it asked (`q`), and only if some of that question was heard. The next step is worked out from the saved lines. So a question cut off before it was heard is asked again, and nothing has to be undone when someone keeps talking. This replaces `Mock.reasks`. It also tells step 2 which answer belongs to which question.

### Planning the questions

One background call turns the description into a two-sentence summary of the job and four questions. Each question comes with one line on what a good answer shows, which the interviewer uses to choose its follow-up.

- **Model:** Flash Lite, through a new `GEMINI_PLAN_MODEL`. Flash's 20 calls a day stay with extraction.
- **The code checks every question:** one question only, no two asks joined by "and", under 35 words. If any fail, it asks once more.
- **If planning fails,** the job is still saved, and the mock uses a standard set for that interview type, written in code. General interviews use the same sets.
- **The description is treated as data.** Only the summary and the checked questions reach the interviewer, never the pasted text.

### Where it's stored

A new `jobs` table: company, role, interview type, description, summary and questions. It has the same row-level security as every other table.

It isn't part of `pipeline`, because a rescheduled interview replaces its `pipeline` row and the description would be lost. A job finds its interview's date and notes by company name (`mock.same_company`). The job's interview type wins, because the questions were planned for it.

### Starting it

- **From the Practice page:** the hello message carries the job's id. A new session with one starts the mock instead of the opener. If the start is cut off before the hand-off is heard, the next turn starts it again. `POST /turn` accepts the same field, so text mode works the same way.
- **By asking Wren:** "let's practice for Sprout" works as it does now, and finds the saved job first. Without one, it searches every upcoming interview, not only the next seven days.
- **If the job can't be loaded:** Wren says so and runs a general interview.

### Privacy and boundaries

- Jobs can be edited and deleted on the Practice page, and What Wren knows links there. Job text is never logged.
- The interviewer still sees none of the user's memories. Every step-out rule stays, including the crisis line.

## Approaches considered

| Choice | Picked | Why not the others |
| --- | --- | --- |
| Direction (owner's pick) | A guided mock | Better prompts alone measure and save nothing. Single-question drills don't feel like an interview |
| Database for tests | Docker on this machine | A second free Supabase project pauses after a quiet week, which has already happened to this one |
| Who picks the next question | The code, from a plan | Today the model does. It skipped the closing question and kept joining two asks |
| Where jobs live | Their own table | Columns on `pipeline` are lost on every reschedule |

## Not in these steps

- Scorecards, answer length and filler words (step 2). So is the debrief treating an early stop as a flaw.
- Resume upload. The interviewer still gets the background from What Wren knows.
- Saving a job description pasted into the conversation.
- Opening sign-ups. The free model limits only suit a few people at a time.
- A root README with results. It comes after step 2, when there's a feedback score to show.

**What would make this a failure:** an interviewer that sounds like a form being read out, or a setup so long that people skip it.

## How we'll know it works

- Planned questions are asked in order, word for word, every time (code tests).
- In sample runs, a thin answer gets a follow-up at least 5 times in 6, and a complete one moves on at least 5 times in 6.
- For three real job posts, the owner reads the 12 questions, and at least 9 are clearly about that job.
- The owner finishes one whole mock by voice on their phone.

No memory eval is needed: extraction, search and ranking don't change.

## Step 1 as built

What ended up different from the design above:

- **The model says when to move on,** with a `[move on]` cue. Told only to react, it kept asking questions of its own. The code drops any question that isn't a follow-up on the answer.
- **Replies aren't held until they're whole.** The code checks them a sentence at a time, so the first one plays at once.
- **A long answer that never settles on one thing** gets "which matters most to you?", even when every part is in it somewhere.
- **Only an answer uses up a question or its follow-up.**
  - Something asked back ("Can you repeat that?", "I didn't hear that") is answered, then the same question is asked again.
  - "Let me think" gets "Take your time."
  - "Can we skip this one?" goes to the next planned question.
  - "Sorry, go ahead." gets the question again, whole.
  - The code knows these by their words, in short messages only. A wording it doesn't know is taken as an answer.
- **A follow-up they cut off is asked again whole,** and it still counts as the one follow-up.
- **Before the first question, only a greeting or a yes goes on.** Anything else goes to Wren, so "hold on, not now" never starts an interview.
- **If one planned question fails its checks twice,** the standard one in its place is used, not a whole standard set.

## Order and deploy

Two branches, each with its own plan and review: step 0, then step 1. For step 1, the `jobs` migration reaches production before the code does.

## Who decided what

**The owner:** the mock comes first, it's for job seekers and a portfolio, and the guided approach.

**My calls, to strike or change:** the metrics and targets, Docker over a second project, four questions plus the closing one, one follow-up each, hidden questions, Flash Lite for planning, resume later.

**Left to the builder:** exact copy (under wren-voice rules), the standard question sets, route names, length limits, and confirming first that the local database runs the existing tests.
