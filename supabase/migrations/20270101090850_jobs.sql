-- Jobs someone is practicing for: the description as pasted, a short summary of it, and the questions planned from it.
-- Design: docs/superpowers/specs/2026-12-31-guided-mock-design.md.
--
-- It isn't part of public.pipeline because a reschedule replaces that row (superseded_by), and the description would be
-- lost with it. A job finds its interview's date and notes by company name.
create table public.jobs (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  company text not null,
  role text not null,
  interview_type text not null check (interview_type in ('recruiter_screen', 'hiring_manager', 'final_round')),
  description text not null, -- as pasted. Only the planner and the Practice page read it
  summary text,
  questions jsonb not null default '[]' check (jsonb_typeof(questions) = 'array'), -- [{text, shows}], or [] when planning failed
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index jobs_user_created_idx on public.jobs (user_id, created_at desc);

create trigger jobs_set_updated_at before update on public.jobs
  for each row execute function public.set_updated_at();

alter table public.jobs enable row level security;

create policy "Users manage their own jobs" on public.jobs
  for all to authenticated
  using ((select auth.uid()) = user_id)
  with check ((select auth.uid()) = user_id);

revoke all on table public.jobs from anon;
grant select, insert, update, delete on table public.jobs to authenticated, service_role;
