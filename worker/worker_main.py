# -*- coding: utf-8 -*-
"""worker_main.py - runs in the cloud (Render background worker), not on any pharmacy PC.

Replaces the job cloud_scan_server.py used to do locally: poll Supabase for freshly-uploaded pack
photos, read the medicine name off each one (Google Cloud Vision), match it against the big medicine
list, and write the result back into the "scans" row for the PC confirm page to pick up.

Nothing here needs a camera, a GUI, Tesseract, or any local file on a pharmacy's computer - it only
needs the few Python modules copied in next to this file (common.py, namefinder.py, matcher.py,
ocr_reader.py, cloud_vision.py) plus medicines.csv/common_medicines.csv for name matching.

Configuration comes entirely from environment variables (set in the Render dashboard), since there is
no config.json out here:
    SUPABASE_URL, SUPABASE_ANON_KEY, PHARMACY_EMAIL, PHARMACY_PASSWORD   (required)
    GCV_CREDENTIALS_JSON   the full contents of the Google Cloud Vision service-account key file,
                           pasted as one env var value (required - this worker has no Tesseract
                           fallback, so without this it can download photos but cannot read them)
    POLL_SECONDS           how often to check for new scans (default 3)
"""
import json
import os
import sys
import time

import cv2
import numpy as np

import cloud_vision
import matcher
import namefinder  # noqa: F401 - imported so cloud_vision's `import namefinder` style calls resolve

HERE = os.path.dirname(os.path.abspath(__file__))
BUCKET = "pack-photos"
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "3"))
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


def main():
    write_gcv_credentials()
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_ANON_KEY")
    email = os.environ.get("PHARMACY_EMAIL")
    password = os.environ.get("PHARMACY_PASSWORD")
    if not (url and key and email and password):
        log("FATAL: SUPABASE_URL / SUPABASE_ANON_KEY / PHARMACY_EMAIL / PHARMACY_PASSWORD must all be set.")
        sys.exit(1)

    import supabase as supabase_pkg
    client = supabase_pkg.create_client(url, key)
    client.auth.sign_in_with_password({"email": email, "password": password})
    log("signed in as %s, polling every %.0fs" % (email, POLL_SECONDS))

    names = load_names()
    seen = set()
    while True:
        try:
            rows = (
                client.table("scans")
                .select("id, photo_path")
                .eq("status", "pending")
                .order("created_at")
                .execute()
            ).data
            for row in rows:
                if row["id"] in seen:
                    continue
                seen.add(row["id"])
                handle_row(client, row, names)
        except Exception as err:  # noqa - one bad poll must never kill the whole worker
            log("poll failed (will retry): %s" % err)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
