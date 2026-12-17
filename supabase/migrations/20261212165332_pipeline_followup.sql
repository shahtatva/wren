-- "How did it go?" follow-ups for past interviews. Design: docs/superpowers/specs/2026-12-12-compaction-design.md.
--
-- null: nothing to ask, or not looked at yet.
-- 'due': the nightly compaction job found the event has passed and hasn't come up since. The opener asks about it.
-- 'asked': the opener led with this row, so it's never asked about again.
--
-- RLS and grants are unchanged: policies work on rows, and a new column inherits the table's grants.
alter table public.pipeline add column followup text check (followup in ('due', 'asked'));
