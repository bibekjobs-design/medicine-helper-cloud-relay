# -*- coding: utf-8 -*-
"""Read the words on a medicine pack from a camera (or an image file).

Needs:  pip install opencv-python pytesseract    and the Tesseract program itself
        (Windows installer: "Tesseract-OCR" by UB Mannheim).
The camera picture is only kept in memory and thrown away after reading.
"""
import math
import os
import sys

import difflib

import namefinder
from common import HelperError

_WIN_TESSERACT = (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                  r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe")
IMAGE_TYPES = (".jpg", ".jpeg", ".png", ".bmp")


def _hide_console_windows():
    """On Windows every Tesseract run opens (and closes) a console window - with Windows Terminal as the
    default it shows up as a black-bordered box flashing on screen. Start child programs with no window."""
    import subprocess
    if not sys.platform.startswith("win") or getattr(subprocess, "_helper_no_window", False):
        return
    real = subprocess.Popen

    class QuietPopen(real):
        def __init__(self, *args, **kwargs):
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x08000000     # CREATE_NO_WINDOW
            real.__init__(self, *args, **kwargs)
    subprocess.Popen = QuietPopen
    subprocess._helper_no_window = True


def _load_libs(tesseract_cmd=""):
    _hide_console_windows()
    try:
        import cv2
        import numpy
        import pytesseract
    except ImportError as err:
        raise HelperError("Camera reading needs extra packages. Install them with:\n"
                          "  pip install opencv-python pytesseract\n(missing: %s)" % err)
    cmd = tesseract_cmd
    if not cmd:
        bundled = os.path.join(os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False)
                                                              else __file__)), "tesseract", "tesseract.exe")
        if os.path.exists(bundled):                     # shipped inside the installed program
            cmd = bundled
            os.environ.setdefault("TESSDATA_PREFIX", os.path.join(os.path.dirname(bundled), "tessdata"))
    if not cmd and sys.platform.startswith("win"):
        cmd = next((p for p in _WIN_TESSERACT if os.path.exists(p)), "")
    if cmd:
        pytesseract.pytesseract.tesseract_cmd = cmd
    try:
        pytesseract.get_tesseract_version()
    except Exception:  # noqa - pytesseract raises its own "not found" error type
        raise HelperError("The Tesseract program was not found. Install 'Tesseract-OCR' (Windows "
                          "installer from UB Mannheim), or put its full path in config.json as "
                          "\"tesseract_cmd\".")
    return cv2, numpy, pytesseract


# ------------------------------------------------------------------ camera
def capture_best_frame(camera_index=0, frames=6, tesseract_cmd=""):
    """Grab a few frames and return the sharpest one (a numpy image, never saved)."""
    cv2, numpy, _ = _load_libs(tesseract_cmd)
    api = cv2.CAP_DSHOW if sys.platform.startswith("win") else 0
    cap = None
    for attempt in range(6):          # give a just-released camera a moment to be ready again
        cap = cv2.VideoCapture(camera_index, api)
        if cap.isOpened():
            ok, frame = cap.read()
            if ok and frame is not None:
                break
        cap.release()
        cap = None
        import time as _time
        _time.sleep(0.35)
    if cap is None:
        raise HelperError("Cannot open camera %d. Close other programs using it, or set "
                          "\"camera_index\" in config.json (try 1)." % camera_index)
    try:
        for _ in range(3):          # let auto-exposure and focus settle
            cap.read()
        best, best_score = None, -1.0
        for _ in range(max(1, frames)):
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            score = cv2.Laplacian(gray, cv2.CV_64F).var()
            if score > best_score:
                best, best_score = frame, score
    finally:
        cap.release()
    if best is None:
        raise HelperError("The camera opened but gave no picture. Try another camera_index.")
    return best

def crop_box(shape, roi, pad=0.0):
    """Pixel box (x0, y0, x1, y1) of the green read-box `roi` = (left, top, right, bottom) fractions.

    `pad` grows the box outward by that fraction of its own size on every side - used so the actual
    reading area is a bit MORE forgiving than the green line drawn on screen (a name just outside the
    drawn box still gets read), without changing what the green box looks like.
    """
    h, w = shape[:2]
    left, top, right, bottom = [min(1.0, max(0.0, float(v))) for v in roi]
    if pad:
        bw, bh = right - left, bottom - top
        left, right = max(0.0, left - bw * pad), min(1.0, right + bw * pad)
        top, bottom = max(0.0, top - bh * pad), min(1.0, bottom + bh * pad)
    x0, x1 = int(left * w), max(int(right * w), int(left * w) + 16)
    y0, y1 = int(top * h), max(int(bottom * h), int(top * h) + 16)
    return x0, y0, min(x1, w), min(y1, h)


def guide_png(frame, roi, locked, text="", width=360):
    """The camera picture with the green read-box drawn on it, as PNG bytes for the small preview window."""
    cv2, numpy, _ = _load_libs("")
    shown = frame.copy()
    x0, y0, x1, y1 = crop_box(shown.shape, roi)
    colour = (0, 230, 0) if locked else (60, 200, 60)
    cv2.rectangle(shown, (x0, y0), (x1, y1), colour, 6 if locked else 3)
    scale = width / float(shown.shape[1])
    shown = cv2.resize(shown, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode(".png", shown)
    return data.tobytes() if ok else b""


def wait_for_pack(camera_index, names=None, matcher_module=None, tesseract_cmd="", timeout=60.0,
                  should_cancel=None, on_status=None, need_stable=2, min_score=0.55, clock=None, sleep=None,
                  roi=None, on_frame=None, votes=None, debug=None, still_seconds=0.6):
    """Camera on with the green box live; wait until a pack is held STILL in the box; then stop.

    No text reading happens while waiting (that is what made it look many times). A pack counts as held
    when the picture inside the green box stops moving for `still_seconds` and has printed detail in it.
    The sharpest frame of that still moment is returned (a numpy image, never saved) and the caller
    reads it once. Returns None if cancelled; raises HelperError if nothing was held up within `timeout`.
    on_frame(frame, locked) is called for the live preview.
    """
    import time as _time
    clock = clock or _time.time
    sleep = sleep or _time.sleep
    cv2, numpy, _ = _load_libs(tesseract_cmd)
    api = cv2.CAP_DSHOW if sys.platform.startswith("win") else 0
    say = on_status or (lambda text: None)
    say("Opening camera...")
    # Windows sometimes isn't done releasing the camera from the LAST pack a second ago
    # (common with DirectShow) - a reopen right away can fail or come up giving no picture.
    # Try a few times, a short pause apart, before giving up. (Shown as "Opening camera..." above so this
    # doesn't look like the app has frozen while it waits.)
    cap = None
    for attempt in range(6):
        cap = cv2.VideoCapture(camera_index, api)
        if cap.isOpened():
            ok, frame = cap.read()
            if ok and frame is not None:
                break
        cap.release()
        cap = None
        if debug:
            debug("camera reopen attempt %d not ready yet" % (attempt + 1))
        sleep(0.35)
    if cap is None:
        raise HelperError("Cannot open camera %d. Close other programs using it, or change the camera "
                          "number in the app (try 1)." % camera_index)
    started, last_emit = clock(), -1.0
    previous, still_since = None, None
    best, best_sharp = None, -1.0
    try:
        say("Show a pack to the camera...")
        while clock() - started < timeout:
            if should_cancel and should_cancel():
                return None
            ok, frame = cap.read()
            if not ok or frame is None:
                sleep(0.05)
                continue
            now = clock()
            held = still_since is not None
            if on_frame and now - last_emit >= 0.1:
                last_emit = now
                on_frame(frame, held)
            region = frame
            if roi:
                x0, y0, x1, y1 = crop_box(frame.shape, roi)
                region = frame[y0:y1, x0:x1]
            gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
            sharp = cv2.Laplacian(gray, cv2.CV_64F).var()
            small = cv2.resize(gray, (64, 48), interpolation=cv2.INTER_AREA).astype("float32")
            moved = previous is None or float(numpy.abs(small - previous).mean()) > 12.0     # tolerant of hand shake / auto-exposure
            previous = small
            if moved or sharp < 40:                      # moving, blurry or an empty view: start over
                if still_since is not None:
                    say("Show a pack to the camera...")
                still_since, best, best_sharp = None, None, -1.0
                continue
            if still_since is None:
                still_since = now
                say("Reading... hold still")
            if sharp > best_sharp:
                best, best_sharp = frame.copy(), sharp
            if now - still_since >= still_seconds:
                if debug:
                    debug("pack held still; reading once")
                return best
    finally:
        cap.release()
    raise HelperError("No medicine pack was held in the green box within %d seconds. Click Read pack again "
                      "and hold the pack still, name inside the box." % int(timeout))


def boxes_ok(pick, boxes, size):
    """A printed name in view must be tall enough and read with reasonable confidence."""
    height = float(size[1])
    words = [b for b in boxes if b["text"].upper() in pick["text"].split() and b["conf"] >= 55]
    return bool(words) and max(b["h"] for b in words) / height >= namefinder.MIN_PRESENT_HEIGHT


def load_image(path, tesseract_cmd=""):
    cv2, numpy, _ = _load_libs(tesseract_cmd)
    try:
        data = numpy.fromfile(path, dtype=numpy.uint8)      # works with any folder name
    except IOError as err:
        raise HelperError("Cannot read %s (%s)" % (path, err))
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if image is None:
        raise HelperError("%s is not a readable picture." % path)
    return image


# --------------------------------------------------------------------- OCR
def _variants(image, cv2, fast=False):
    """A few differently-cleaned copies; packs vary (dark on light, light on dark, shiny, huge brand print)."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    clahe_op = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))

    def sized(target):
        h, w = gray.shape[:2]
        short = min(h, w)
        if short < target * 0.9 or short > target * 1.4:   # enlarge small pictures, shrink huge camera frames
            scale = min(3.0, target / short)
            return cv2.resize(gray, None, fx=scale, fy=scale,
                              interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA)
        return gray

    quick = clahe_op.apply(sized(520.0))
    if fast:
        return [(quick, 12)]
    clahe = clahe_op.apply(sized(900.0))
    # (image, tesseract psm). psm 12 = sparse text, finds short size/strength numbers like "40".
    # Normal, inverted (light print on dark), a different layout mode, and a SMALL copy because
    # Tesseract misreads very large brand print unless it is shrunk.
    # (An adaptive-threshold variant was dropped: it took ~25 s on an ordinary PC and read garbage.)
    # Size kept full (900/360, not shrunk) - shrinking made stylised/small brand print like
    # "BILANIX" misread more often. The early-stop below is what makes easy packs fast;
    # these full sizes are what keep hard packs readable.
    small = clahe_op.apply(sized(360.0))
    # Normal and inverted first; the slower extra tries run only if those did not already give a clear name.
    return [(clahe, 12), (255 - clahe, 12), (clahe, 11), (small, 12), (255 - small, 12)]


def _clear_name(boxes, size):
    """True when the printed name is already plain to see (tall, confident words): no need for more tries."""
    if not boxes:
        return False
    picks = namefinder.pick_names(boxes, size, None, limit=1)
    if not picks or picks[0]["why"] not in ("pointed", "biggest"):
        return False
    words = [b for b in boxes if b["text"].upper() in picks[0]["text"].split()]
    return bool(words) and min(b["conf"] for b in words) >= 75 and boxes_ok(picks[0], boxes, size)


def _read_passes(image, cv2, pytesseract, fast=False, max_variants=None):
    """Run OCR variants over one picture and return its boxes, stopping early once a name is clear."""
    orig_h, orig_w = image.shape[:2]
    boxes = []
    variants = _variants(image, cv2, fast)
    if max_variants:
        variants = variants[:max_variants]
    for number, (variant, psm) in enumerate(variants):
        if number >= 1 and _clear_name(boxes, (orig_w, orig_h)):
            break                                     # already clear - no need for the rest
        if number == 0:
            _save_variant_picture(variant)           # what Tesseract actually sees, for debugging
        data = pytesseract.image_to_data(variant, config="--oem 3 --psm %d" % psm,
                                         output_type=pytesseract.Output.DICT)
        sx = variant.shape[1] / float(orig_w)
        sy = variant.shape[0] / float(orig_h)
        for text, conf, left, top, width, height in zip(data["text"], data["conf"], data["left"], data["top"],
                                                        data["width"], data["height"]):
            text = (text or "").strip()
            try:
                conf = float(conf)
            except (TypeError, ValueError):
                continue
            if not text or conf < 30:
                continue
            if len(text) < 2 and not text.isdigit():
                continue
            box = {"text": text, "conf": conf, "x": left / sx, "y": top / sy, "w": width / sx, "h": height / sy}
            for other in boxes:                       # same place already read by another copy?
                if _overlap(box, other) > 0.5:
                    if box["conf"] > other["conf"]:
                        other.update(box)
                    break
            else:
                boxes.append(box)
    return boxes, (orig_w, orig_h)


def read_boxes(image, tesseract_cmd="", fast=False):
    """Every word found on the picture with its place: ([{"text","conf","x","y","w","h"}], (width, height)).

    Positions are in pixels of the ORIGINAL picture, whatever size OCR worked at. The same word found by
    several cleaned-up copies is kept once (the most confident one).

    If the pack doesn't look readable right-way-up, the picture is also tried rotated 180 degrees
    (the pack held reversed / upside-down) before giving up.

    (An auto-straighten-a-tilted-pack step was tried and dropped: with a real, cluttered background
    behind the pack - not a plain scanner page - it could not reliably tell the pack's angle from the
    room's, so it either did nothing or made the picture worse. Holding the pack level is still the
    reliable fix for a tilted read.)
    """
    cv2, numpy, pytesseract = _load_libs(tesseract_cmd)
    boxes, size = _read_passes(image, cv2, pytesseract, fast)
    if not fast and not _clear_name(boxes, size):
        rotated = cv2.rotate(image, cv2.ROTATE_180)
        rot_boxes, rot_size = _read_passes(rotated, cv2, pytesseract, fast=False, max_variants=2)
        if _clear_name(rot_boxes, rot_size):
            w, h = rot_size                            # map back to the picture's own (unrotated) coordinates
            boxes = [dict(b, x=w - b["x"] - b["w"], y=h - b["y"] - b["h"]) for b in rot_boxes]
            size = rot_size
    return boxes, size


def _overlap(a, b):
    w = min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"])
    h = min(a["y"] + a["h"], b["y"] + b["h"]) - max(a["y"], b["y"])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    return inter / float(min(a["w"] * a["h"], b["w"] * b["h"]) or 1)


def words_from_boxes(boxes, image_size):
    """[(WORD, height)] biggest print first; height is a fraction of the picture height."""
    best = {}
    for box in boxes:
        rel = box["h"] / float(image_size[1])
        key = box["text"].upper()
        if rel > best.get(key, 0.0):
            best[key] = rel
    return sorted(best.items(), key=lambda item: -item[1])


def read_words(image, tesseract_cmd="", fast=False):
    """All words found on the pack as [(WORD, height)], biggest print first."""
    boxes, size = read_boxes(image, tesseract_cmd, fast)
    return words_from_boxes(boxes, size)


def find_finger(image, tesseract_cmd=""):
    """Look for a finger or hand in the picture and the point it is pointing at.

    Skin-colour search only (no AI, no internet). Returns {"x","y","dx","dy"} in picture pixels
    (dx, dy = the direction the finger points), or None when no hand is seen.
    """
    cv2, numpy, _ = _load_libs(tesseract_cmd)
    h, w = image.shape[:2]
    scale = 320.0 / max(w, 1)
    small = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) if scale < 1 else image
    sh, sw = small.shape[:2]
    ycrcb = cv2.cvtColor(small, cv2.COLOR_BGR2YCrCb)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(ycrcb, (0, 135, 85), (255, 175, 125)) & cv2.inRange(hsv, (0, 30, 60), (25, 190, 255))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = cv2.morphologyEx(cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel), cv2.MORPH_CLOSE, kernel)
    found = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contours = found[-2]
    if not contours:
        return None
    blob = max(contours, key=cv2.contourArea)
    area = cv2.contourArea(blob)
    frac = area / float(sw * sh)
    if frac < 0.012 or frac > 0.45:                     # too small to be a hand, or the whole view is skin-coloured
        return None
    moments = cv2.moments(blob)
    if not moments["m00"]:
        return None
    cx, cy = moments["m10"] / moments["m00"], moments["m01"] / moments["m00"]
    hull = cv2.convexHull(blob).reshape(-1, 2)
    dists = numpy.hypot(hull[:, 0] - cx, hull[:, 1] - cy)
    tip = hull[int(dists.argmax())]
    reach = float(dists.max())
    if reach < 0.9 * math.sqrt(area):                   # roundish blob (not a finger sticking out)
        return None
    dx, dy = tip[0] - cx, tip[1] - cy
    norm = math.hypot(dx, dy) or 1.0
    return {"x": float(tip[0]) / scale if scale < 1 else float(tip[0]),
            "y": float(tip[1]) / scale if scale < 1 else float(tip[1]),
            "dx": dx / norm, "dy": dy / norm}


def rescue_strength(image, picks, tesseract_cmd=""):
    """Small print right under a big brand name ('9G' under 'NUTRA') is often skipped by the page-wide read.

    Look again at narrow strips inside and just under each leading guess's box, reading only short
    tokens that contain a digit (strengths like 9G, 500, 5MG). Returns extra boxes (may be empty).
    """
    cv2, numpy, pytesseract = _load_libs(tesseract_cmd)
    height, width = image.shape[:2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    extra = []
    for pick in picks[:2]:
        box = pick["box"]
        if any(ch.isdigit() for ch in pick["text"].split()[-1]):
            continue                                        # already ends with a number / strength
        left = max(0, int(box["x"] - box["h"] * 0.2))
        right = min(width, int(box["x"] + max(box["w"], box["h"] * 4)))
        limit_y = box["y"] + box["h"] * 1.1                 # tokens further down are other small print
        for lo, hi in ((0.35, 1.0), (0.9, 1.6)):
            top, bottom = int(box["y"] + box["h"] * lo), min(height, int(box["y"] + box["h"] * hi))
            if bottom - top < 12 or right - left < 12:
                continue
            crop = gray[top:bottom, left:right]
            scale = max(1.0, min(3.0, 80.0 / crop.shape[0]))
            crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            for variant in (crop, 255 - crop):
                for psm in (6, 7):
                    data = pytesseract.image_to_data(variant, config="--oem 3 --psm %d" % psm,
                                                     output_type=pytesseract.Output.DICT)
                    for text, conf, l, t, w, h in zip(data["text"], data["conf"], data["left"], data["top"],
                                                      data["width"], data["height"]):
                        text = (text or "").strip()
                        try:
                            conf = float(conf)
                        except (TypeError, ValueError):
                            continue
                        y = top + t / scale
                        if conf >= 60 and 1 < len(text) <= 6 and any(ch.isdigit() for ch in text) \
                                and y < limit_y and not any(e["text"] == text for e in extra):
                            extra.append({"text": text, "conf": conf, "x": left + l / scale, "y": y,
                                          "w": w / scale, "h": h / scale})
    return extra


def _save_box_picture(crop):
    """Keep only the green-box crop of the last read (debug_read_box.jpg, overwritten each time) so a wrong
    read can be looked at. The rest of the camera picture is never saved."""
    try:
        import cv2
        import common
        cv2.imwrite(os.path.join(common.DATA_DIR, "debug_read_box.jpg"), crop)
    except Exception:  # noqa - debugging aid only
        pass


def _save_variant_picture(variant):
    """Save the cleaned-up (grayscale/contrast-boosted/resized) picture actually handed to Tesseract
    (debug_variant.jpg, overwritten each time) - lets us see if the cleanup step itself is the problem."""
    try:
        import cv2
        import common
        cv2.imwrite(os.path.join(common.DATA_DIR, "debug_variant.jpg"), variant)
    except Exception:  # noqa - debugging aid only
        pass


def read_pack_picture(image, tesseract_cmd="", fast=False, roi=None):
    """One look at a picture: (words, boxes, finger, size). `finger` is None when no hand is seen.

    With `roi` (the green box) only that part is read for text; the finger is looked for on the whole picture
    and its position is given relative to the box. `size` is the size of what was read.
    """
    region, ox, oy = image, 0, 0
    if roi:
        x0, y0, x1, y1 = crop_box(image.shape, roi, pad=0.25)   # a bit more forgiving than the drawn box
        _save_box_picture(image[y0:y1, x0:x1])
        region, ox, oy = image[y0:y1, x0:x1], x0, y0
    boxes, size = read_boxes(region, tesseract_cmd, fast)
    finger = find_finger(image, tesseract_cmd)
    if finger:
        finger = dict(finger, x=finger["x"] - ox, y=finger["y"] - oy)
    if not fast and boxes:
        picks = namefinder.pick_names(boxes, size, finger, limit=3)
        for extra in rescue_strength(region, picks, tesseract_cmd):
            same = [b for b in boxes if b["text"].upper() == extra["text"].upper() and _overlap(extra, b) > 0.3]
            if same:
                same[0].update({k: extra[k] for k in ("x", "y", "w", "h")})   # tighter, truer position
                same[0]["conf"] = max(same[0]["conf"], extra["conf"])
            elif all(_overlap(extra, b) <= 0.5 for b in boxes if b["h"] < 2 * extra["h"]):
                boxes.append(extra)
    return words_from_boxes(boxes, size), boxes, finger, size


# -------------------------------------------------------------- evaluation
def label_from_filename(filename):
    """'DOLO 650_2.jpg' -> 'DOLO 650'.  Photos are named  <medicine name>_<anything>.jpg"""
    stem = os.path.splitext(os.path.basename(filename))[0]
    for sep in ("__", "_"):
        if sep in stem:
            stem = stem.split(sep)[0]
            break
    return " ".join(stem.upper().split())


def evaluate_folder(folder, names, matcher_module, tesseract_cmd="", log=print):
    """Run every labelled picture in a folder through OCR + matching; return the counts."""
    files = sorted(f for f in os.listdir(folder) if f.lower().endswith(IMAGE_TYPES))
    if not files:
        raise HelperError("No .jpg/.png pictures found in %s" % folder)
    total = top1 = top3 = unlabeled = 0
    for fname in files:
        label = label_from_filename(fname)
        if label not in names:
            log("  skip   %-28s name '%s' is not in medicines.csv" % (fname, label))
            unlabeled += 1
            continue
        words = read_words(load_image(os.path.join(folder, fname), tesseract_cmd), tesseract_cmd)
        got = [n for n, _ in matcher_module.match(words, names, 3)]
        total += 1
        top1 += bool(got) and got[0] == label
        top3 += label in got
        status = "OK1" if got[:1] == [label] else ("OK3" if label in got else "MISS")
        log("  %-5s %-28s read: %-40s -> %s" % (status, fname, " ".join(w for w, _ in words[:6]),
                                              ", ".join(got) or "(nothing)"))
    return {"total": total, "top1": top1, "top3": top3, "skipped": unlabeled}
