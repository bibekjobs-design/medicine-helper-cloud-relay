# -*- coding: utf-8 -*-
"""worker_main.py - runs in the cloud (Render background worker), not on any pharmacy PC.

Replaces the job cloud_scan_server.py used to do locally: poll Supabase for freshly-uploaded pack
photos, read the medicine name off each one (Google Cloud Vision), match it against the big medicine
list, and write the result back into the "scans" row for the PC confirm page to pick up.

Nothing here needs a camera, a GUI, Tesseract, or any local file on a pharmacy's computer - it only
needs the few Python modules copied in next to this file (common.py, namefinder.py, matcher.py,
ocr_reader.py, cloud_vision.py) plus medicines.csv/common_medicines.csv for name matching.

THIS IS ONE SHARED WORKER FOR EVERY STORE, not one-per-pharmacy. Earlier versions of this file signed
in as a single, fixed pharmacy (PHARMACY_EMAIL/PHARMACY_PASSWORD), which only ever processed that one
store's scans - fine for a solo pharmacy, useless as a commercial product. This version instead:

  - Connects with the Supabase **service_role** key, not a per-store login. The service_role key
    bypasses Row Level Security entirely, which is exactly what a shared worker needs: it has to see
    every store's pending scans in one query, not just one store's. Every row already carries its own
    `pharmacy_id`, so nothing about "which store does this belong to" is lost - it's just not filtered
    by a login anymore, because there is no one login to filter by.
  - **The service_role key is an admin master key for the whole database - it must live ONLY in this
    one server-side worker's environment variables (set in the Render dashboard), and NEVER anywhere a
    pharmacy's own computer or the phone page can reach.** That's exactly what putting it here (and
    only here) achieves - it never leaves Render's own servers.
  - Checks each scan's store against the `pharmacies` table (trial_ends_at/subscription_ends_at) before
    spending a Cloud Vision API call on it - a store whose trial or subscription has lapsed gets left
    as "pending" (the person sees their existing "trial ended, contact us" banner on the phone page)
    instead of this worker quietly reading for them for free forever. This is the paying-customers-only
    gate enforced where it actually matters (server-side, can't be bypassed by anything on a phone),
    not just the display-only check in index.html.

Configuration comes entirely from environment variables (set in the Render dashboard), since there is
no config.json out here:
    SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY   (required - the service_role key from Supabase's Project
                                               Settings -> API page, NOT the anon/public key)
    GCV_CREDENTIALS_JSON   the full contents of the Google Cloud Vision service-account key file,
                           pasted as one env var value (required - this worker has no Tesseract
                           fallback, so without this it can download photos but cannot read them)
    POLL_SECONDS           how often to check for new scans (default 3)
"""
import calendar
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np

import cloud_vision
import matcher
import namefinder  # noqa: F401 - imported so cloud_vision's `import namefinder` style calls resolve

HERE = os.path.dirname(os.path.abspath(__file__))
BUCKET = "pack-photos"
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "3"))
# How many scans this one worker will read at the same time. Each scan spends almost all of its time
# waiting on network calls (downloading the photo, then Cloud Vision), not CPU, so a small thread pool
# gets real parallelism cheaply - it does NOT need one thread per CPU core. Keep this modest: Cloud
# Vision has its own per-minute quota, and this process only has 512MB of RAM to work with.
WORKER_CONCURRENCY = int(os.environ.get("WORKER_CONCURRENCY", "5"))
GCV_PATH = os.path.join(HERE, "gcv_credentials.json")


def log(message):
    print("[worker] %s" % message, flush=True)


def write_gcv_credentials():
    """The service-account key comes in as one env var (Render has no per-service file upload on the
    free tier) - write it out once at startup so cloud_vision.py's normal file-based code works unchanged."""
    raw = os.environ.get("GCV_CREDENTIALS_JSON")
    if not raw:
        log("WARNING: GCV_CREDENTIALS_JSON is not set - photos can be downloaded but never read.")
        return
    try:
        json.loads(raw)   # just a sanity check that it's valid JSON before writing it out
    except ValueError as err:
        log("WARNING: GCV_CREDENTIALS_JSON is not valid JSON (%s) - OCR will fail." % err)
        return
    with open(GCV_PATH, "w", encoding="utf-8") as handle:
        handle.write(raw)


def load_names():
    path = os.path.join(HERE, "medicines.csv")
    if not os.path.exists(path):
        log("WARNING: medicines.csv not found next to worker_main.py - matching will be weak.")
        return []
    names = matcher.load_names(path)
    log("loaded %d medicine names for matching" % len(names))
    return names


# ------------------------------------------------------------------------- candidate picking
# Copied unchanged from medicine_helper/helper.py (build_candidates/pick_one) so this worker needs no
# dependency on helper.py itself, which pulls in Windows-only automation modules (winutil, tkinter)
# that do not exist on a Linux server.
def build_candidates(words, boxes, size, finger, names):
    out = [(p["text"], None, p["why"]) for p in namefinder.pick_names(boxes, size, finger)]
    if names and words:
        common = matcher._common_names()
        pool = list(common)
        listed = [(n, s, "list") for n, s in matcher.match(words, pool, top=3) if s >= 0.8] if pool else []
        if not listed:
            listed = [(n, s, "list") for n, s in matcher.match(words, names, top=3) if s >= 0.8]
        if listed:
            out = listed + out
    return out


def pick_one(candidates):
    return [candidates[0]] if candidates else []


# --------------------------------------------------------------------------------- reading a pack
def read_pack(image):
    """Cloud Vision only - no Tesseract fallback out here. Raises on failure; caller marks the row
    needs_review so a human can type the name in on the confirm page instead."""
    if not cloud_vision.available(GCV_PATH):
        raise RuntimeError("Cloud Vision credentials not set up (GCV_CREDENTIALS_JSON missing/invalid).")
    return cloud_vision.read_pack_picture_cloud(image, GCV_PATH)


def load_active_pharmacy_ids(client):
    """Which stores are currently allowed to be read for (trial or paid subscription still running).
    Fetched once per poll cycle (not once per row) - cheap, and good enough since a trial/subscription
    ending mid-poll-cycle costs at most one extra scan processed a few seconds late, never a security
    problem (RLS/service_role access isn't what's being gated here, just whether we spend a Cloud
    Vision call on this store)."""
    try:
        rows = client.table("pharmacies").select("user_id, trial_ends_at, subscription_ends_at").execute().data
    except Exception as err:  # noqa - one bad lookup must never stop the whole poll
        log("could not load pharmacies table (%s) - treating no store as active this cycle" % err)
        return set()
    now = time.time()
    active = set()
    for row in rows:
        trial_ends = _parse_iso(row.get("trial_ends_at"))
        sub_ends = _parse_iso(row.get("subscription_ends_at"))
        if (sub_ends and sub_ends > now) or (trial_ends and trial_ends > now):
            active.add(row["user_id"])
    return active


def _parse_iso(value):
    if not value:
        return None
    try:
        # Supabase returns UTC timestamps like "2026-12-04T10:00:00+00:00". Parse just the date/time
        # part and treat it as UTC with calendar.timegm (NOT time.mktime, which assumes the SERVER's
        # own local timezone - wrong unless this worker happens to run in UTC, which isn't guaranteed).
        return calendar.timegm(time.strptime(value[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def handle_row(client, row, names):
    row_id = row["id"]
    try:
        data = client.storage.from_(BUCKET).download(row["photo_path"])
    except Exception as err:  # noqa - still mark the row so it is not retried forever
        log("scan %s: could not download photo - %s" % (row_id, err))
        client.table("scans").update({"status": "needs_review"}).eq("id", row_id).execute()
        return
    try:
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("photo did not decode as an image")
        words, boxes, finger, size = read_pack(image)
        candidates = pick_one(build_candidates(words, boxes, size, finger, names))
        if not candidates:
            log("scan %s: no name could be read" % row_id)
            client.table("scans").update({"status": "needs_review"}).eq("id", row_id).execute()
            return
        name, _score, why = candidates[0]
        log("scan %s: matched %r (%s)" % (row_id, name, why))
        client.table("scans").update({
            "status": "matched",
            "matched_name": name,
            "match_why": why,
        }).eq("id", row_id).execute()
    except Exception as err:  # noqa - a crash here must still free up the row, not hang it forever
        log("scan %s: reading failed - %s" % (row_id, err))
        client.table("scans").update({"status": "needs_review"}).eq("id", row_id).execute()


def cleanup_done_photos(client):
    """Delete photos for scans a human has already resolved (status='done', set by confirm.html's
    Add/Skip buttons once the pharmacist has seen and acted on the photo there). Once that happens the
    photo has no further purpose - the matched/typed name is already saved as text - so there is no
    reason to keep paying storage for it. Runs every poll cycle; normally a cheap no-op (0 rows) once
    the backlog is clear. `photo_path` is set to NULL after a successful delete so a row is never
    retried here again, and so this cleanup pass itself stays cheap as the scans table grows (the
    WHERE clause only ever matches rows that still have cleanup work left to do)."""
    try:
        rows = (
            client.table("scans")
            .select("id, photo_path")
            .eq("status", "done")
            .not_.is_("photo_path", "null")
            .limit(100)
            .execute()
        ).data
    except Exception as err:  # noqa - cleanup must never take down the main poll loop
        log("could not check for done-scan photos to clean up (%s)" % err)
        return
    for row in rows:
        try:
            client.storage.from_(BUCKET).remove([row["photo_path"]])
            client.table("scans").update({"photo_path": None}).eq("id", row["id"]).execute()
        except Exception as err:  # noqa - one bad cleanup must never stop the others or the poll loop
            log("scan %s: could not delete photo during cleanup (%s)" % (row["id"], err))


def main():
    write_gcv_credentials()
    url = os.environ.get("SUPABASE_URL")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not (url and service_key):
        log("FATAL: SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY must both be set. (Note: this is the "
            "service_role key from Supabase's Project Settings -> API page, NOT the anon/public key - "
            "a single pharmacy login is no longer used here, this worker now serves every store.)")
        sys.exit(1)

    # Temporary diagnostic: one of these two values has a non-ASCII character in it somewhere (an
    # invisible character that likely rode along during a copy/paste), which is why every request is
    # failing with "'ascii' codec can't encode characters". This prints ONLY the variable name, its
    # length, and the position + numeric codepoint of each bad character - never the character itself
    # or any of the real value - so it is safe to show up in Render's logs.
    for _name, _val in (("SUPABASE_URL", url), ("SUPABASE_SERVICE_ROLE_KEY", service_key)):
        _bad = [(_i, ord(_c)) for _i, _c in enumerate(_val) if ord(_c) > 127]
        if _bad:
            log("DIAGNOSTIC: %s (length %d) has non-ASCII char(s) at %s" % (_name, len(_val), _bad[:5]))
        else:
            log("DIAGNOSTIC: %s (length %d) is clean ASCII" % (_name, len(_val)))

    import supabase as supabase_pkg
    # No sign-in here on purpose: the service_role key IS the credential, already full-access, with no
    # single-user session to establish. This is what lets one worker see every store's scans at once.
    client = supabase_pkg.create_client(url, service_key)
    log("connected with the service-role key (serves every store), polling every %.0fs" % POLL_SECONDS)

    names = load_names()
    seen = set()
    # One pool for the whole life of the process (not re-created every poll cycle) so scans keep
    # processing in the background between polls, and a slow one never blocks the others queued
    # behind it. handle_row already catches its own errors and always leaves the row in a finished
    # state (matched/needs_review), so a background failure here can't leave a row stuck or crash
    # the pool.
    executor = ThreadPoolExecutor(max_workers=WORKER_CONCURRENCY, thread_name_prefix="scan")
    log("processing up to %d scans at once" % WORKER_CONCURRENCY)
    while True:
        try:
            active_ids = load_active_pharmacy_ids(client)
            rows = (
                client.table("scans")
                .select("id, photo_path, pharmacy_id")
                .eq("status", "pending")
                .order("created_at")
                .execute()
            ).data
            for row in rows:
                if row["id"] in seen:
                    continue
                if row["pharmacy_id"] not in active_ids:
                    # Left as "pending" on purpose, not marked needs_review or anything else - a
                    # lapsed trial/subscription is expected to be temporary (they renew, or the store
                    # just hasn't been granted a trial yet), and the phone page already shows its own
                    # "trial ended, contact us" banner. If they do pay, the very next poll picks this
                    # same row up and processes it normally - nothing is lost by waiting.
                    continue
                # Marked seen immediately (before the thread even starts) so the very next poll,
                # 3 seconds later, never hands the same still-processing row to a second thread too.
                seen.add(row["id"])
                executor.submit(handle_row, client, row, names)
            cleanup_done_photos(client)
        except Exception as err:  # noqa - one bad poll must never kill the whole worker
            log("poll failed (will retry): %s" % err)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
