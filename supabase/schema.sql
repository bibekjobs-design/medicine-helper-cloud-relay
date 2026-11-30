-- Medicine Helper cloud relay - Supabase schema.
--
-- How this fits together: the phone's web page and the PC's Medicine Helper app both talk to Supabase
-- directly (no server of our own needed for the data itself - Render only hosts the phone's static
-- page). Each pharmacy is one Supabase Auth user (email+password). Row Level Security makes sure a
-- pharmacy can only ever see/write its OWN rows and photos - this matters if you ever add a second
-- pharmacy account later.
--
-- Run this whole file once in the Supabase dashboard: SQL Editor -> New query -> paste -> Run.

-- One row per scanned pack photo, queued for the PC to pick up.
create table public.scans (
  id bigint generated always as identity primary key,
  pharmacy_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
  photo_path text not null,          -- path inside the 'pack-photos' storage bucket
  status text not null default 'pending' check (status in ('pending', 'delivered', 'done')),
  created_at timestamptz not null default now()
);

alter table public.scans enable row level security;

create policy "pharmacy can insert own scans"
  on public.scans for insert
  with check (auth.uid() = pharmacy_id);

create policy "pharmacy can read own scans"
  on public.scans for select
  using (auth.uid() = pharmacy_id);

create policy "pharmacy can update own scans"
  on public.scans for update
  using (auth.uid() = pharmacy_id);

-- So the PC can pick up new scans instantly instead of only polling.
alter publication supabase_realtime add table public.scans;

-- ---------------------------------------------------------------------------------------------------
-- STORAGE: after running the SQL above, also do this once in the dashboard:
--   1. Storage -> Create a new bucket -> name it exactly:  pack-photos  -> Private (not public).
--   2. Then come back here and run the two policies below (they reference that bucket).
-- ---------------------------------------------------------------------------------------------------

create policy "pharmacy can upload own photos"
  on storage.objects for insert
  with check (bucket_id = 'pack-photos' and (storage.foldername(name))[1] = auth.uid()::text);

create policy "pharmacy can read own photos"
  on storage.objects for select
  using (bucket_id = 'pack-photos' and (storage.foldername(name))[1] = auth.uid()::text);
