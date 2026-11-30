# -*- coding: utf-8 -*-
"""Shared pieces: error type and settings (config.json next to the program)."""
import json
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _data_dir():
    """Where settings, taught steps and the medicine list live.

    Installed (.exe) copy: %APPDATA%\\MedicineHelper (a normal user can always write there,
    unlike Program Files). Running from source: the program's own folder.
    """
    override = os.environ.get("MEDICINE_HELPER_DATA")
    if override:
        return override
    if getattr(__import__("sys"), "frozen", False):
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "MedicineHelper")
    return BASE_DIR


DATA_DIR = _data_dir()


class HelperError(Exception):
    """A problem the user can fix; the message is shown to them as-is."""


DEFAULTS = {
    "camera_index": 0,            # 0 = first camera; try 1 for a USB camera next to a laptop webcam
    "capture_hotkey": "",         # optional key that starts a camera read, e.g. "<f8>". Empty = use the Read pack button.
                                  # (Many laptops use F-keys for sound/brightness unless Fn is held.)
    "abort_hotkey": "",           # optional key that stops a replay in progress, e.g. "<f10>"
    "record_hotkey": "f9",        # starts/stops recording while teaching
    "name_chars": 0,              # 0 = type the full medicine name; N = only its first N letters
    "delay_scale": 1.0,           # 1.0 = same speed as when taught; 2.0 = twice as slow
    "min_after_text": 0.35,       # seconds to wait after typing a name (lets the list appear)
    "medicines_csv": "medicines.csv",
    "workflow_file": "workflow.json",
    "tesseract_cmd": "",          # full path to tesseract.exe if it is not found automatically
    "read_box": [0.08, 0.16, 0.92, 0.84],   # green box on the camera picture: left, top, right, bottom (0-1)
                                  # (taller than it used to be - on a bottle the name is often higher up
                                  # than the ingredients list, and a short box kept missing it)
    "show_camera": True,          # small live camera window with the green box while reading
    "wait_timeout": 60,           # seconds to wait for a pack after pressing the key
    "frames_per_capture": 6,      # camera frames grabbed per press; the sharpest is read
    "billing_dir": "",            # folder of the billing app, for new medicines added while confirming
                                  # a scan; empty = the usual install location (see helper.py)
    # Cloud phone-scan relay (cloud_scan_server.py) - leave supabase_url empty to keep using the old
    # same-WiFi scan_server.py instead. See cloud_relay/README.md for how to fill these in.
    "supabase_url": "",
    "supabase_anon_key": "",
    "pharmacy_email": "",
    "pharmacy_password": "",
    "phone_page_url": "",          # the Render URL of the phone scan page, shown in the "Scan from
                                  # phone" popup once cloud scanning is set up
}


def load_config(base_dir=None):
    base_dir = base_dir or DATA_DIR
    config = dict(DEFAULTS)
    path = os.path.join(base_dir, "config.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8-sig") as handle:
                user = json.load(handle)
        except ValueError as err:
            raise HelperError("config.json is not valid JSON: %s" % err)
        if not isinstance(user, dict):
            raise HelperError("config.json must contain a JSON object like {\"camera_index\": 1}")
        unknown = sorted(set(user) - set(DEFAULTS))
        if unknown:
            raise HelperError("config.json has unknown setting(s): %s" % ", ".join(unknown))
        config.update(user)
    return config


def resolve(path, base_dir=None):
    base_dir = base_dir or DATA_DIR
    return path if os.path.isabs(path) else os.path.join(base_dir, path)
