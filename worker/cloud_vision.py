# -*- coding: utf-8 -*-
"""Read a medicine pack's text using Google Cloud Vision instead of the offline Tesseract reader.

This is entirely optional and OFF unless a Cloud Vision key file is present (gcv_credentials.json,
next to this file, or whatever path config.json's "gcv_credentials" points at). scan_server.py tries
this first on every phone photo when it is available, and falls back to the normal offline reading
in ocr_reader.py the moment anything here fails - no internet, a bad/expired key, Google being slow,
the free quota being used up, anything. Scanning must keep working even if this breaks.

Needs:  pip install google-auth requests
A service-account JSON key file from a Google Cloud project with the Cloud Vision API turned on.
"""
import base64
import json
import os
import time

from common import HelperError

_TOKEN_CACHE = {"token": None, "expires": 0.0}


def _credentials_path(explicit=""):
    if explicit:
        return explicit
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "gcv_credentials.json")


def available(credentials_path=""):
    """True when a Cloud Vision key file is sitting next to the program - the only on/off switch."""
    return os.path.exists(_credentials_path(credentials_path))


def _get_access_token(credentials_path):
    """A valid OAuth2 access token for the service account; reused until it is close to expiring."""
    now = time.time()
    if _TOKEN_CACHE["token"] and now < _TOKEN_CACHE["expires"] - 60:
        return _TOKEN_CACHE["token"]
    from google.oauth2 import service_account          # needs: pip install google-auth
    from google.auth.transport.requests import Request
    creds = service_account.Credentials.from_service_account_file(
        credentials_path, scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(Request())
    _TOKEN_CACHE["token"] = creds.token
    _TOKEN_CACHE["expires"] = creds.expiry.timestamp() if creds.expiry else now + 3000
    return _TOKEN_CACHE["token"]


def _encode_jpeg(image):
    import cv2
    ok, data = cv2.imencode(".jpg", image)
    if not ok:
        raise HelperError("Could not prepare the picture to send to Cloud Vision.")
    return data.tobytes()


def _boxes_from_full_text(full, size):
    """Google's per-word boxes turned into the same {"text","conf","x","y","w","h"} shape the rest
    of the app already knows how to rank (see ocr_reader.read_boxes)."""
    boxes = []
    for page in full.get("pages", []):
        for block in page.get("blocks", []):
            for para in block.get("paragraphs", []):
                for word in para.get("words", []):
                    text = "".join(sym.get("text", "") for sym in word.get("symbols", [])).strip()
                    if not text:
                        continue
                    verts = word.get("boundingBox", {}).get("vertices", [])
                    xs = [v.get("x", 0) for v in verts]
                    ys = [v.get("y", 0) for v in verts]
                    if not xs or not ys:
                        continue
                    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
                    conf = float(word.get("confidence", 0.9)) * 100.0
                    boxes.append({"text": text, "conf": conf, "x": float(x0), "y": float(y0),
                                 "w": float(x1 - x0), "h": float(y1 - y0)})
    return boxes


def read_pack_picture_cloud(image, credentials_path="", timeout=8.0):
    """Same answer shape as ocr_reader.read_pack_picture: (words, boxes, finger, size).

    Raises HelperError/any exception on failure (no internet, bad key, timeout, no text) - the
    caller (scan_server.py) catches that and uses the offline reader instead, every time.
    """
    import requests                                      # needs: pip install requests
    import ocr_reader                                     # local import: avoids a circular import
    path = _credentials_path(credentials_path)
    if not os.path.exists(path):
        raise HelperError("No Cloud Vision key file found (%s)." % path)
    token = _get_access_token(path)
    content = base64.b64encode(_encode_jpeg(image)).decode("ascii")
    body = {"requests": [{"image": {"content": content},
                          "features": [{"type": "DOCUMENT_TEXT_DETECTION"}]}]}
    resp = requests.post("https://vision.googleapis.com/v1/images:annotate",
                         headers={"Authorization": "Bearer %s" % token, "Content-Type": "application/json"},
                         data=json.dumps(body), timeout=timeout)
    if not resp.ok:
        # requests' own raise_for_status() message is just "403 Client Error: Forbidden for url: ..." -
        # Google's actual reason (bad key, API not enabled, missing permission, quota...) is in the body.
        raise HelperError("Cloud Vision HTTP %d: %s" % (resp.status_code, resp.text[:500]))
    result = (resp.json().get("responses") or [{}])[0]
    if "error" in result:
        raise HelperError("Cloud Vision error: %s" % result["error"].get("message", "unknown"))
    h, w = image.shape[:2]
    size = (w, h)
    boxes = _boxes_from_full_text(result.get("fullTextAnnotation") or {}, size)
    finger = ocr_reader.find_finger(image)
    words = ocr_reader.words_from_boxes(boxes, size)
    return words, boxes, finger, size
