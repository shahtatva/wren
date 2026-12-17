# Nightly compaction design

Approved by the owner on 2026-12-12 · For CLAUDE.md "Memory design", Compaction, and spec.md's deferred "Nightly compaction, E4" · Rules: [CLAUDE.md](../../../CLAUDE.md), the memory-evals and wren-voice skills

## Why

Session-end extraction now writes memories after every live talk. Nothing ever tidies them up. A story told twice is stored twice. "The screen moved to Friday" sits next to "the screen is Thursday". A pile of minor details accumulates. Both duplicates and old facts take up retrieval's top 8 and push useful memories out. Compaction is the memory design's answer: merge near-duplicates, let newer facts supersede older ones, turn past interview dates into "how did it go?" prompts, and drop low-value entries. E4 measures whether it pays off.

## What the owner asked for

- Cluster memories by embedding similarity. Merge near-duplicates with Gemini.
- Mark older contradicting facts `superseded_by` the newer one.
- Turn past interview dates into "how did it go?" prompts.
- Drop low-importance entries that were never used.
- Run nightly on a free scheduler. Dry run first. (Later changed by the owner to twice a week, for users active in the last seven days.)

## The job, per user

1. **Group.** One SQL query finds pairs of current memories of the same kind whose embedding cosine similarity is at least `SIMILARITY` (0.80 to start, calibrated on the eval set before E4 runs, and recorded below). Connected pairs form a group. A group larger than `MAX_GROUP` (8) is skipped and counted, never sent.
2. **Judge.** One Gemini call per user covers all of that user's groups (prompt `voice/app/memory/prompts/compact.md`). For each group the model returns merges (members plus one merged text) and supersedes (old, new). Everything it doesn't mention is kept.
3. **Check in code.** The model proposes, the code decides:
   - Labels must exist and belong to the same group. A memory takes part in at most one action. The first action wins.
   - A supersede holds only if the new memory was said strictly later than the old one (by its session's start). The same session, or an older "new" one, is refused.
   - A merge needs two or more members and a non-empty text of at most 300 characters. The code sets the merged memory's fields: the members' kind, the highest importance, the union of entities and of source turns, the newest member's source session, and the latest `last_used_at`. The members get `superseded_by` set to the merged memory.
4. **Drop.** A memory is deleted when all of these hold: importance 2 or lower, `last_used_at` is null, it was said 30 or more days ago, it was created after usage tracking shipped (`Tuning.usage_tracked_since`), and no action in this run touches it.
5. **Follow-ups.** A current pipeline row becomes a "how did it go?" follow-up (`pipeline.followup = 'due'`) when its event has passed, at most 30 days back, its `followup` is still null, and no current memory from a session that started after the event names its company in `entities`.
6. **Write.** With `--apply`, one transaction per user, run as that user so RLS applies. Each action first re-reads its memories with `for update`. If any of them is gone, superseded or has different text (the owner deleted or edited it on "What Wren knows", or extraction raced it), that action is skipped and counted. Merged texts are embedded before the transaction opens.

History is kept. Merged and superseded rows stay, with `superseded_by` set, so "What Wren knows" shows only current rows and its delete removes the whole chain, as it does today. Only drops are permanent.

## "Never used" needs usage

Nothing writes `memories.last_used_at` today. From this change on, a reply records the ids of the memories retrieval put in its context (`TurnTiming.memory_ids`). The save that already runs after every reply (`save_turns` → `Memory.append`) stamps `last_used_at = now()` on them in the same transaction. That save runs after the reply, so it adds nothing before the first audio. Memories created before this ships never qualify for a drop, because their usage is unknown.

## How "how did it go?" reaches the user

The opener already asks about a pipeline event that happened since the last session, at most 7 days back. It now also takes rows marked `due`, at any age, and leads with the latest of either. Whichever row it leads with is marked `asked` in the same save that stamps memory use, so nothing is asked twice, and compaction never marks an asked row. This covers what the 7-day rule misses: a user away for more than a week, and the second of two interviews that both happened since the last session. The opener's wording, check and fixed line don't change.

Schema: one migration adds `pipeline.followup text check (followup in ('due', 'asked'))`. RLS and grants are unchanged.

## Dry run, and where it runs

`python -m app.tools.compact` from `voice/`:

| Flag | What it does |
| --- | --- |
| (none) | Dry run. Calls Gemini to see what it would merge, writes nothing, prints counts per user |
| `--show` | Dry run that also prints each proposed change with memory text, for the owner's own terminal. Refused when the `CI` env var is set |
| `--apply` | Writes |

Output never contains memory text or user ids, except under `--show`. Users are numbered 1, 2, 3 in the order they're processed. An error prints its type, never its message, because a validation error can echo the model's output. The exit code is 1 when any user failed or was rate-limited, so the Actions tab shows a red run.

**Scheduler: GitHub Actions**, `.github/workflows/compaction.yml`, plus a manual run with an "apply" checkbox. It runs the same Python that E4 measures. Supabase's scheduler would need the job rewritten for Edge Functions. A run every few days also keeps the Free Supabase project from pausing after a week idle.

**Cadence (the owner's change, 2026-12-12): twice a week, for active users only.** Cron `17 8 * * 1,4` runs Monday and Thursday at 2:17 am Chicago in winter, 3:17 am in summer. That's three or four nights apart, rather than every night. A run compacts only users with a session in the last seven days where they said something (`ACTIVE_WITHIN`), so no Gemini calls go on people who stopped using Wren.

Follow-ups for a user who comes back after more than a week wait for the next run after their return. The opener's own seven-day rule still covers recent interviews in the meantime.

- A scheduled run is a dry run unless the repo variable `COMPACTION_APPLY` is `1`. A manual run applies only when its checkbox is ticked.
- Secrets: `DATABASE_URL` (the session pooler string, which GitHub's IPv4 runners can reach) and `GEMINI_API_KEY`. The model ids sit in the workflow file, and a test keeps them equal to `voice/.env.example`.
- The repo is public, so the logs are public too. The counts-only output above exists for this reason.
- GitHub disables scheduled workflows after 60 days with no commits to the repo.

**Model:** `GEMINI_COMPACT_MODEL` is `gemini-4-hydrogen`, the model E4 measured. It's set in `voice/.env.example` and in the repo variable the workflow reads. It has its own 20 calls a day, so compaction leaves Flash's 20 to extraction. Empty means `GEMINI_FLASH_MODEL`. Each run makes one call per user, and a user with no groups costs no call.

## Boundaries

- The compaction prompt follows wren-voice's rules for background prompts. A merged memory keeps the user's own words for feelings, uses no clinical labels, adds nothing the members don't say, and stays in the third person ("The user ..."), since "What Wren knows" shows it.
- The job only ever sees memories that passed extraction's crisis filter, so it can't merge crisis content into an everyday memory.
- Deleted stays deleted. The job never recreates a row the owner removed, and a skipped action writes nothing.

## Evals: E4

E4 gets three arms. Each loads the eval set with atomic storage under its own user ids:

| Variant | What runs |
| --- | --- |
| `none` | No compaction (equal to E1 atomic) |
| `merge` | Group, judge and apply after each eval day, without drops |
| `nightly` | As `merge`, plus a final run 31 days after the last session with drops on |

The eval never records usage, so `nightly` shows the drop rule's worst case: a user who comes back a month later. Follow-ups touch pipeline rows, not memories, so E4 doesn't cover them. The eval schema has no pipeline table. Metrics: recall@5, stale-fact rate, tokens per turn and latency as usual. The memory count after the last night goes into the row's `change` text, since results.csv has no column for it. Judge calls are cached in `evals/.cache/compact/`. The first run may take two days of Flash's free quota.

## Not in this change

- Vibe decay, and the `stories` table.
- Re-judging only groups that changed since the last night. Each night judges every group again, which costs one call per user.
- A follow-up's `asked` state doesn't reset when the owner edits that interview's date on "What Wren knows".

## Changes after the build review

A fresh reviewer read Tasks 1–4. These fixes followed:

- **A memory that replaced others is never dropped.** Dropping one deletes every older version that leads to it, or else those versions would turn current again. That would have let a merge of two memories from before usage tracking, or a minor correction that superseded an important fact, take the protected memories with it. `MemoryRow.replaced` marks these, and the write checks it again.
- **"Talked about since" for follow-ups is computed in Python**, with the app's company match (`mock.same_company`: whole words, case and punctuation ignored), so "Velloway" counts for "Velloway Analytics".
  - For an interview with no time, a talk later that same day counts.
  - A follow-up already marked due that the user talks about before the opener asks is settled as `asked`.
- **A use stamp that fails never costs the turn its save.** The stamps run in a savepoint. A stamp can wait behind the nightly job's row locks past the live statement timeout.
- **The opener line for a due follow-up** is now "They had this. It hasn't come up since:". The old line, "Since your last session", is false for an interview from before the last session, and that's the case this change adds. The other line is unchanged. In the opener samples, the follow-up asked about Velloway in one question in 3 of 3 runs, and 0 of 21 openers were flagged.
- **Groups are sorted by when each memory was said, never by id.** The model reads each story in order, and the prompt is the same on every eval run, since E4 caches judgements by their prompt.

## Results

### Threshold

Measured on E1's atomic memories at 075a2ec. True pairs are memories of one kind that cite the same eval fact (duplicates), or a fact and the fact that supersedes it.

| Pairs | Count | Similarity |
| --- | --- | --- |
| Duplicates | 16 | min 0.661, median 0.849 |
| Supersedes | 9 | 0.741 to 0.881 |
| Unrelated, same kind | 625 | median 0.689, 95th percentile 0.812, 99th 0.862, max 0.913 |

| Threshold | Supersedes caught | Duplicates caught | Unrelated pairs over it | Groups (largest) | Too big |
| --- | --- | --- | --- | --- | --- |
| 0.75 | 7 of 9 | 12 of 16 | 118 | 16 (8) | 4 |
| **0.80** | **6 of 9** | **12 of 16** | **45** | **27 (7)** | **0** |
| 0.85 | 2 of 9 | 8 of 16 | 9 | 13 (4) | 0 |

The weakest true pairs sit below the 95th percentile of unrelated ones, so no threshold separates them cleanly. `SIMILARITY` stays at 0.80, the highest value that still catches most true pairs with no group too big to send. At 0.75, four groups pass `MAX_GROUP` and are skipped entirely.

### On the owner's account (dry run, 2026-12-12)

One user, 15 memories, one group of 3 at 0.80. Gemini proposed no change, and nothing qualified for a drop. Follow-ups weren't checked, because the migration isn't pushed yet. The first call met a Gemini server error, which is why the judge now tries once more after 30 seconds.

### E4

Logged 2026-12-16 at 2bdb021, with `gemini-4-hydrogen` judging every group. The baseline is E1 atomic: the row at 075a2ec, logged in cab8a94. Its memory count is the `none` arm's, which loads the same memories.

| Metric | Baseline | `merge` | Δ | `nightly` | Δ |
| --- | --- | --- | --- | --- | --- |
| Recall@5 | 1.0 | 0.983 | −0.017 | 0.983 | −0.017 |
| Stale-fact rate | 0 | 0 | 0 | 0 | 0 |
| Tokens per turn | 134.5 | 143.6 | +9.1 | 145.5 | +11.0 |
| Latency p95 (ms) | 1018.7 | 979.6 | −39.1 | 979.8 | −38.9 |
| Memories after the last night | 134 | 119 | −15 | 95 | −39 |

The `none` arm matched the baseline exactly (recall@5 1.0, stale 0, 134.5 tokens, 134 memories), so the arms are comparable.

**What Hydrogen did.** It made 25 judgements. 16 proposed no change, and the other 9 proposed 15 merges of 31 memories. It proposed no supersedes. In `merge`, 14 merges took 134 memories to 119. `nightly` merged once more on its final night, then dropped 23 memories, which left 95.

**The one lost probe.** Both compacted arms miss the same probe, p-maya-20: "Which habits should I fix before the Tessellate panel?" Its gold memory, about a "tell me about yourself" answer that rambled past two minutes, is unchanged in every arm. Without compaction it ranks 5th. Compaction merged two duplicate memories about panel nerves (sessions 1 and 10) into one, and the merged text ranks 5th instead. That pushes the gold memory to 6th. So it's a ranking edge, not a lost fact. The live context takes 8 memories, so a reply would still see it. A replay from the cache gave the same numbers, so the result is fixed for these judgements. A fresh set of judgements could merge differently.

**Verdicts:**

- **`merge`: keep.** It has 11% fewer memories, no stale facts, and recall within one probe, which was the bar for this change.
- **`nightly`: keep.** In the drop rule's worst case (no usage recorded, a user back after a month), it removes 29% of the memories. That costs no recall and no stale facts beyond `merge`'s one probe.
- **The cost is tokens.** Merged memories are longer, so tokens per turn rise 7% (`merge`) and 8% (`nightly`).
- **Latency comes from the harness setup, not from compaction.** Every row since October sits near 1000 ms at p95, the baseline included. Compaction runs off the live path.

**How it ran.** It took three tries, all on Hydrogen:

1. On 2026-12-14, Hydrogen's 20 calls a day ran out after 18 judgements.
2. The next try got 6 more. Then 503s and a timeout used up that day's quota, because failed requests count against it.
3. The try after the quota reset needed one call, and it logged the rows.

Every judgement is cached in `evals/.cache/compact/` by model and prompt, so this command now reruns without calling Gemini:

        GEMINI_COMPACT_MODEL=gemini-4-hydrogen python -m evals.run --experiment E4 --change "compaction on gemini-4-hydrogen at SIMILARITY 0.80: merge = merge and supersede after each eval day; nightly = merge plus drops 31 days after the last session (no usage recorded, worst case)"

**What E4 can't show.** Read the result as a check that compaction does no harm, at a ceiling. E1 atomic already scores recall@5 1.0 and a stale-fact rate of 0, so E4 can only tie or regress on those two numbers. Its gain shows in the memory count.

- **A lost detail.** Scoring is by turns, and a merged memory cites every turn its members cited. So E4 can't tell when a merged text loses a gold detail. A text-level check would close that gap: a probe's gold names and numbers must appear in a top-5 memory's text. That changes what results.csv measures, so it's the owner's call.
- **Supersede.** Hydrogen proposed no supersedes, so this run didn't test that path. The stale-fact rate of 0 shows that corrections still win, not that compaction's supersede works.

## Changes after the final review

- **"Talked about since" for follow-ups also counts:**
  - A pipeline row that came from a session after the event. Extraction writes pipeline news to the pipeline, never to memories.
  - A later session that isn't extracted yet. Until it's extracted, the follow-up waits.

  Interviews from before this ships are never marked, because the opener asked about recent ones before then and nothing recorded it. `--show` lists the follow-ups it would mark or settle.
- **A newer memory that corrects one detail of a fuller one is merged, not superseded,** so the rest of the story stays. Supersede is for full replacements. A fact that is still true, such as a rejection followed by a new opening, is never hidden. The prompt's examples no longer mirror the eval set's answers, and a test checks that.
- **The live pipeline read takes `followup` through `to_jsonb`.** Code deployed before its migration reads the column as null instead of failing every session start. The deploy order below still holds.
- **An owner's edit on "What Wren knows" counts as a use**, so compaction never drops a memory they fixed by hand.

## Deploy

Order matters:

1. **Push the migration first:** `npx supabase@2.121.0 db push --db-url "$DATABASE_URL"`. Sessions still open without the column, because the read tolerates its absence. Until it exists, though, the opener can't mark what it asked and the nightly job fails on it.
2. **Set `USAGE_TRACKING_SHIPPED`** (`voice/app/voice/tuning.py`) to the day master is pushed, or later. A memory created before replies stamp their use must never count as unused.
3. **Push master.** Render redeploys `voice/`, and replies start stamping use.
4. **Add the repo secrets** `DATABASE_URL` and `GEMINI_API_KEY`. Scheduled runs are dry runs.
5. **After a `--show` dry run** that looks right, set the repo variable `COMPACTION_APPLY` to `1`.
