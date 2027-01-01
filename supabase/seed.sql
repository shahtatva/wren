-- A made-up dev user for the local database, so Wren has someone to talk to: set WREN_DEV_USER_ID to this id
-- (voice/.env.example has it). `supabase db start` runs this file the first time, and `supabase db reset` runs it
-- again. `supabase db push` never does, unless it's given --include-seed: don't.

insert into auth.users (id, aud, role, email)
values ('00000000-0000-4000-8000-000000000001', 'authenticated', 'authenticated', 'dev@example.test')
on conflict do nothing;

insert into public.profiles (user_id, display_name, summary, target_roles, timezone, age_confirmed_at)
values (
  '00000000-0000-4000-8000-000000000001',
  'Sam',
  'Two years in customer support, moving into sales',
  '{"Business development representative"}',
  'America/Chicago',
  now()
)
on conflict do nothing;

-- The fixed id is what lets a second run skip it. The date is relative, so a reset makes it upcoming again.
insert into public.pipeline (id, user_id, company, role, stage, next_date, next_time)
values (
  '00000000-0000-4000-8000-000000000002',
  '00000000-0000-4000-8000-000000000001',
  'Velloway',
  'Business development representative',
  'recruiter screen',
  current_date + 3,
  '14:00'
)
on conflict do nothing;
