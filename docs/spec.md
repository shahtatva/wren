# Wren: MVP spec

Draft, 2026-10-16 · Revised 2026-12-31 to put the mock interview first ([design](superpowers/specs/2026-12-31-guided-mock-design.md)) · Built from [concept.md](concept.md) · Architecture: [CLAUDE.md](../CLAUDE.md)

## Problem

Job seekers practice alone. Their answers run long on context and short on impact, and nobody tells them. Tools that could tell them forget the last session, so each mock interview starts from zero.

## Users

- **Primary:** people preparing for real interviews, starting with user zero, the builder, who is targeting BDR and analyst roles.
- **Secondary:** a few consenting 18+ testers, friends who are also job hunting.
- **Audience, not users:** hiring teams, who read the write-up.

## Goals

1. **Practice happens:** three whole mocks a week.
2. **Feedback people can trust:** Wren names the mistakes that are really there.
3. **Feels live:** the reply is ready when Wren's wait ends in 90% of spoken turns.
4. **Remembers:** Recall@5 ≥ 0.85, beating the transcript-chunk baseline (E1).
5. **Publishable:** E1–E3 rerun from one command into the write-up.

**Phasing:** groundwork, a mock that knows the job, feedback you can trust, then practice that builds. The [design](superpowers/specs/2026-12-31-guided-mock-design.md) covers the first two.

## Non-goals

- **Accounts for strangers, payments, app stores.** One user plus testers is enough.
- **3D character, integrations, push, resume writing.** None of them make practice or feedback better.
- **On hold:** new companion features, more memory experiments, more turn-timing tuning.
- **Speech-to-speech.** The cascade keeps control of the context every turn.

## MVP features and acceptance criteria

1. **Voice with barge-in**
   - [ ] The reply is ready when Wren's wait ends in 90% of spoken turns. Time to first audio is logged every turn.
   - [ ] Barge-in stops playback in 300 ms, cancels the reply, keeps only what played.
   - [ ] Text mode uses the same `/turn` pipeline and takes over if the mic or connection fails.
2. **Mock interviews, with check-ins around them**
   - [x] A mock targets a pipeline company or a saved job, with a persona fitted to its role and stage.
   - [x] A mock can start from the Practice page: paste a job description, and one tap on Wren opens that job's interview.
   - [x] It asks its planned questions in order, word for word, and follows up at most once on each answer.
   - [x] The user can step out to talk to Wren at any point.
   - [ ] Each mock ends in a debrief: what landed, what drifted, how it felt.
3. **Pipeline entry by voice**
   - [ ] "Sprout screen Thursday" stores an exact date and stage. Wren reads it back.
   - [ ] "Moved to Friday" updates it and keeps history. Vague dates get a question.
4. **Memory: extraction, context, retrieval**
   - [ ] After each session, extraction writes atomic memories with all CLAUDE.md fields.
   - [ ] Extraction runs off the live path and never delays a reply.
   - [ ] A contradiction sets `superseded_by` on the old row instead of deleting it.
   - [ ] Context is rebuilt every turn and can be inspected. Retrieval p95 stays under 300 ms.
5. **"What Wren knows" page**
   - [ ] It shows every memory, the profile and pipeline by kind, with source and date.
   - [ ] Edits apply next turn; deleted memories never return; RLS scopes rows to users.
6. **Proactive opener**
   - [ ] The first line names the next event within 7 days and offers one concrete action.
   - [ ] After a past interview, Wren asks how it went.
   - [ ] With nothing upcoming, it opens with a plain check-in and never invents an event.
7. **Boundaries**
   - [ ] The user confirms 18+ first. Wren says it is an AI at the start and whenever asked.
   - [ ] A crisis mention stops coaching and gives real resources (988 in the US).
   - [ ] It passes 100% of scripted crisis probes. Mood shifts tone only, never a diagnosis.
   - [ ] No romance or therapy framing. Debriefs point to real people where that fits.
8. **Eval harness (E1–E3)**
   - [ ] A fixed set: about 30 synthetic sessions (3 job seekers) and 60 probe questions.
   - [ ] Planted traps: a story told twice, a rescheduled interview, a company that re-engages.
   - [ ] One command runs each experiment via text mode into `evals/results.csv`.
   - [ ] Rerunning the same config gives the same Recall@5.

## Success metrics

| Metric | Definition | Target |
| --- | --- | --- |
| **Whole mocks** | Mocks that reach the debrief, each week | 3 |
| **Words per answer** | Median length of the user's answers in a mock | Set after the first five mocks |
| **Feedback accuracy** | Planted mistakes that Wren names | Set in step 2 |
| Reply ready | Spoken turns where Wren's voice starts within 100 ms of its chosen wait ending. A reply too late to be heard counts as late | 90% |
| Recall@5 | Probes with a correct memory in the top 5 | ≥ 0.85 (stretch 0.90) |
| Stale-fact rate | Probes answered with a superseded fact | ≤ 5% |

Check the last two after every memory change, and the rest weekly.

## Open questions

- **Which free host runs `voice/` within the latency budget?** (Engineering; blocks voice.)
- **How are testers separated under RLS?** Supabase magic links? (Engineering; blocks testers.)
- **Which embedding model ships before E5?** (Engineering; non-blocking.)
- **Which crisis resources outside the US?** (Product; blocks testers.)
