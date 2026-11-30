# Medicine Helper - cloud phone scan (setup)

This replaces "phone connects to the PC over WiFi" (the thing that kept breaking - Windows Firewall,
McAfee, router isolation, Smart App Control) with "phone and PC both reach out to the internet"
(Supabase). Nothing on the PC accepts incoming connections anymore, so there's nothing left for a
firewall to block. The only requirement becomes: both devices have internet.

You need two free accounts: **Supabase** (the database/login/photo storage) and **Render** (hosts the
phone's web page). Do these once; after that, scanning just works from anywhere.

## 1. Create the Supabase project

1. Go to https://supabase.com, sign up (free), click "New project".
2. Pick any name/region, set a database password (you won't need it day-to-day - Supabase generates
   it for its own internal use).
3. Once it's ready, open **SQL Editor** (left sidebar) -> New query -> paste the entire contents of
   `supabase/schema.sql` from this folder -> Run.
4. Open **Storage** (left sidebar) -> New bucket -> name it exactly `pack-photos` -> leave it **Private**
   (not public) -> Create.
5. Go back to **SQL Editor** -> New query -> paste just these two policies (also at the bottom of
   `schema.sql`) -> Run:
   ```sql
   create policy "pharmacy can upload own photos"
     on storage.objects for insert
     with check (bucket_id = 'pack-photos' and (storage.foldername(name))[1] = auth.uid()::text);

   create policy "pharmacy can read own photos"
     on storage.objects for select
     using (bucket_id = 'pack-photos' and (storage.foldername(name))[1] = auth.uid()::text);
   ```
6. Open **Authentication** -> **Users** -> "Add user" -> create the pharmacy's login: an email and a
   password. This is the one login used by both the phone page and the PC app.
7. Open **Project Settings** -> **API**. Copy two values and send them back to me:
   - **Project URL** (looks like `https://xxxxx.supabase.co`)
   - **anon public** key (a long string - NOT the `service_role` key, never share that one)

## 2. Deploy the phone page to Render

1. Go to https://render.com, sign up (free) - easiest is "Sign up with GitHub".
2. Once I have your Supabase URL/key (step 1.7), I'll fill them into `web/index.html` and give you the
   finished file (or push it to a GitHub repo, if you connect GitHub here so I can).
3. On Render: **New** -> **Static Site**. Either connect the GitHub repo I push to, or use Render's
   manual "Deploy from a public Git repository" / drag-and-drop option - whichever Render offers you.
4. Deploy. Render gives you a URL like `https://medicine-helper-scan.onrender.com` - that's the one
   link you'll ever need to open on the phone (bookmark it there).

## 3. Tell Medicine Helper about it

Send me:
- The Supabase Project URL and anon key (step 1.7)
- The pharmacy's email/password you created in step 1.6
- The Render page URL (step 2.4)

I'll put these into `config.json` on the PC (`supabase_url`, `supabase_anon_key`, `pharmacy_email`,
`pharmacy_password`, `phone_page_url`) and restart Medicine Helper. From then on, "Scan from phone..."
uses the cloud path automatically - no QR code needed except the very first time, to bookmark the page.

## Notes

- Free Supabase and Render tiers are enough for one pharmacy scanning packs all day - no cost unless
  you outgrow them.
- The `anon` key is meant to be public (it's embedded in the phone page's own code) - it can only ever
  do what the database's Row Level Security rules allow, which is: sign in, and see/write only this
  pharmacy's own rows and photos. Never share the `service_role` key the same way; it bypasses all of
  that.
- If Medicine Helper's `config.json` has no `supabase_url` set, "Scan from phone..." falls back to the
  old same-WiFi behaviour automatically - nothing is removed, just added as an alternative.
