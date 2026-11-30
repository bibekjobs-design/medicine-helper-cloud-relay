# -*- coding: utf-8 -*-
"""cloud_scan_server.py - the cloud version of scan_server.py.

Same job, same public interface (ScanServer with .start()/.stop()/.results/.local_url()) so app.pyw
and multiscan_window.py need NO changes at all - only app.pyw's "import scan_server" line changes to
"import cloud_scan_server as scan_server" (see cloud_relay/README.md).

What's different inside: the old scan_server.py ran its own little web server that the phone had to
reach directly over the shop's WiFi - which is exactly what kept breaking (Windows Firewall, McAfee,
router isolation, the PC's IP changing, Smart App Control blocking the EXE - a different flavour of the
same problem on every machine). This version makes no such listener at all. Instead, both this PC and
the phone's page independently reach OUT to Supabase (a normal outbound HTTPS connection, which every
firewall/antivirus allows by default, the same way any ordinary app phones home for updates) - the PC
polls for new scans, the phone uploads photos and rows. Nothing needs to accept an incoming connection
from the network, so there is nothing left for a firewall to block.

The actual pack-reading (OCR + name matching) is untouched - copied over unchanged from scan_server.py.
"""
import queue
import threading
import time

import helper
import ocr_reader

POLL_SECONDS = 2.0
BUCKET = "pack-photos"


class ScanServer(object):
    """Drop-in replacement for scan_server.py's ScanServer. Polls Supabase instead of listening."""

    def __init__(self, names, config, debug=None):
        self.names = names
        self.config = config
        self.results = queue.Queue()
        self.count = 0
        self._lock = threading.Lock()
        self._debug = debug
        self._stop_event = threading.Event()
        self._thread = None
        self._client = None
        self._seen_ids = set()   # scan row ids already queued, so a retry/poll overlap never doubles up

    def log(self, message):
        if self._debug:
            try:
                self._debug("[cloud scan] " + message)
            except Exception:  # noqa - logging must never break a scan
                pass

    def local_url(self):
        """Kept for app.pyw's existing QR-popup call - now just points at the bookmarkable phone page
        instead of a local IP. Set the real URL once you know where it's deployed (see README.md)."""
        return self.config.get("phone_page_url") or "(set phone_page_url in config.json)"

    # ------------------------------------------------------------------------------------- lifecycle
    def start(self):
        if self._thread is not None:
            return
        url = self.config.get("supabase_url")
        key = self.config.get("supabase_anon_key")
        email = self.config.get("pharmacy_email")
        password = self.config.get("pharmacy_password")
        if not (url and key and email and password):
            raise helper.HelperError(
                "Cloud scan needs supabase_url, supabase_anon_key, pharmacy_email and pharmacy_password "
                "set in config.json first - see cloud_relay/README.md.")
        import supabase as supabase_pkg   # pip install supabase
        self._client = supabase_pkg.create_client(url, key)
        auth_res = self._client.auth.sign_in_with_password({"email": email, "password": password})
        if not auth_res.user:
            raise helper.HelperError("Could not sign in to the cloud with that email/password.")
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()
        self.log("signed in as %s, polling every %.0fs" % (email, POLL_SECONDS))

    def stop(self):
        self._stop_event.set()
        self._thread = None
        self._client = None

    # ------------------------------------------------------------------------------------- polling
    def _poll_loop(self):
        while not self._stop_event.is_set():
            try:
                self._poll_once()
            except Exception as err:  # noqa - one bad poll must never kill the whole loop
                self.log("poll failed (will retry): %s" % err)
            self._stop_event.wait(POLL_SECONDS)

    def _poll_once(self):
        rows = (
            self._client.table("scans")
            .select("id, photo_path")
            .eq("status", "pending")
            .order("created_at")
            .execute()
        ).data
        for row in rows:
            if row["id"] in self._seen_ids:
                continue
            self._seen_ids.add(row["id"])
            threading.Thread(target=self._handle_row, args=(row,), daemon=True).start()

    def _handle_row(self, row):
        with self._lock:
            self.count += 1
            n = self.count
        try:
            data = self._client.storage.from_(BUCKET).download(row["photo_path"])
        except Exception as err:  # noqa - the row still needs marking so it isn't retried forever
            self.log("photo %d: could not download - %s" % (n, err))
            self.results.put({"n": n, "words": [], "candidates": [], "time": time.time()})
            self._mark_done(row["id"])
            return
        self.log("photo %d: %d bytes downloaded" % (n, len(data)))
        try:
            import cv2
            import numpy as np
            image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError("did not decode as an image")
            words, boxes, finger, size = self._read_pack(image)
            candidates = helper.pick_one([], helper.build_candidates(words, boxes, size, finger, self.names))
            self.log("photo %d: words=%s -> %s" % (n, words, candidates))
            self.results.put({"n": n, "words": words, "candidates": candidates, "time": time.time()})
        except Exception as err:  # noqa - a crash here must still show up on the PC, not vanish silently
            try:
                detail = str(err)
            except Exception:  # noqa - last-resort fallback, never let logging the crash crash too
                detail = "%s (could not format the error message)" % type(err).__name__
            self.log("photo %d: reading crashed - %s" % (n, detail))
            self.results.put({"n": n, "words": [], "candidates": [], "time": time.time()})
        self._mark_done(row["id"])

    def _mark_done(self, row_id):
        try:
            self._client.table("scans").update({"status": "done"}).eq("id", row_id).execute()
        except Exception as err:  # noqa - cosmetic (row stays "pending"/"done" in the cloud) - never fatal
            self.log("could not mark row %s done: %s" % (row_id, err))

    def _read_pack(self, image):
        """Identical to scan_server.py's _read_pack: Google Cloud Vision first if set up, the offline
        Tesseract reader otherwise or on any failure."""
        try:
            import cloud_vision
            if cloud_vision.available():
                try:
                    result = cloud_vision.read_pack_picture_cloud(image)
                    self.log("  (read with Cloud Vision)")
                    return result
                except Exception as err:  # noqa - fall back silently; the offline reader always works
                    self.log("  Cloud Vision failed (%s) - reading offline instead" % err)
        except ImportError:
            pass
        return ocr_reader.read_pack_picture(image, self.config["tesseract_cmd"], roi=None)
