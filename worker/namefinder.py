# -*- coding: utf-8 -*-
"""Pick the medicine NAME out of everything the camera read on a pack.

No medicine list is needed. Two checks are combined:
  * finger  - if a fingertip points at some text, that text is the best guess;
  * size    - otherwise the biggest, clearest printed words (the brand name) are.
Pure Python, so it can be tested without a camera.

A "box" is a dict: {"text", "conf" (0-100), "x", "y", "w", "h"} in picture pixels.
A "finger" is {"x", "y", "dx", "dy"}: the fingertip and the direction it points (unit vector).
"""
import math
import re

# Words printed on almost every pack that are never the name.
NOISE = {"TABLET", "TABLETS", "TAB", "TABS", "CAPSULE", "CAPSULES", "CAP", "SYRUP", "INJECTION", "OINTMENT",
         "CREAM", "GEL", "DROPS", "EACH", "CONTAINS", "COATED", "FILM", "STRIP", "OF", "THE", "AND", "FOR",
         "IP", "I.P.", "BP", "USP", "RX", "SCHEDULE", "KEEP", "STORE", "BELOW", "COOL", "DRY", "PLACE",
         "MFG", "MFD", "MANUFACTURED", "MARKETED", "BY", "LTD", "PVT", "LIMITED", "PRIVATE", "BATCH", "NO",
         "EXP", "DATE", "MRP", "INCL", "TAXES", "PER", "TO", "BE", "SOLD", "ON", "PRESCRIPTION", "ONLY",
         "WARNING", "DOSAGE", "USE", "PHARMA", "PHARMACEUTICALS", "LABORATORIES", "HEALTHCARE", "LIFESCIENCES",
         # Composition/ingredients-panel and regulatory boilerplate - common on ORS sachets, injections and
         # anything with a printed formula table; big clear print here was being mistaken for the brand name.
         "NOT", "DO", "MUST", "SHOULD", "CONSULT", "DOCTOR", "PHYSICIAN", "CHILDREN", "REACH", "AWAY", "ADULTS",
         "READ", "LEAFLET", "INSERT", "INFORMATION", "PATIENT", "ORAL", "REHYDRATION", "SALTS", "SALT", "SOLUTION",
         "GLUCOSE", "ORS", "BASED", "WHO", "W.H.O", "FORMULA", "COMPOSITION", "ELECTROLYTES", "ELECTROLYTE",
         "SODIUM", "POTASSIUM", "CHLORIDE", "CITRATE", "DEXTROSE", "ANHYDROUS", "CONCENTRATIONS", "CONCENTRATION",
         "OSMOLARITY", "LITRE", "LITER", "WATER", "TOTAL", "SACHET", "SACHETS", "FOLLOWING", "SUPPLIES", "SUPPLY",
         "EXCIPIENT", "EXCIPIENTS", "GRAM", "GRAMS", "MG", "MCG", "ML", "W/V", "W/W", "V/V",
         # Chemical salt/ester suffixes - these are almost always printed bigger than the actual brand
         # name on Indian generic packs (e.g. "...HYDROCHLORIDE" towers over the brand name above it),
         # so without this the "biggest print" fallback kept picking the salt instead of the brand.
         "HYDROCHLORIDE", "HCL", "SULPHATE", "SULFATE", "TARTRATE", "MALEATE", "FUMARATE", "SUCCINATE",
         "PHOSPHATE", "BESYLATE", "MESYLATE", "BENZOATE", "BROMIDE", "ACETATE", "NITRATE", "STEARATE",
         "PALMITATE", "GLUCONATE", "LACTATE", "VALERATE", "PROPIONATE", "DECANOATE", "ESTOLATE", "PAMOATE",
         "EMBONATE", "DIHYDRATE", "MONOHYDRATE", "TRIHYDRATE", "HEMIHYDRATE", "HYDRATE", "DISODIUM",
         "CALCIUM", "MAGNESIUM", "ZINC",
         # More dosage-form words (same idea as TABLET/SYRUP/GEL above) and a couple of generic active-
         # ingredient names seen towering over their own brand name on real scanned packs (e.g. AZEFLO's
         # "AZELASTINE"/"FLUTICASONE" nasal spray box).
         "NASAL", "SPRAY", "AZELASTINE", "FLUTICASONE"}
# A line holding any of these is price / date / address text, not a name.
JUNK_LINE = re.compile(r"(MRP|₹|\bRS\b|\bEXP|\bMFG|\bMFD|\bB\.?NO|BATCH|\d{1,2}\s*[/\-.]\s*\d{2,4}|WWW\.|@|\.COM)", re.I)

MIN_PRESENT_HEIGHT = 0.07      # to decide a pack is really there, the name must fill this much of the box
MIN_NAME_HEIGHT = 0.025       # a name is printed at least this tall (fraction of picture height)
MAX_WORDS = 5


def _words(text):
    return [w for w in re.split(r"\s+", text.strip()) if w]


def clean_text(text):
    """Remove boilerplate words and stray punctuation; return '' if nothing name-like is left."""
    kept = []
    for word in _words(text.upper()):
        bare = re.sub(r"[^A-Z0-9+\-]", "", word)
        if not bare or bare in NOISE:
            continue
        kept.append(bare)
    out = " ".join(kept)
    letters = sum(ch.isalpha() for ch in out)
    if letters < 3 and not (letters >= 1 and any(ch.isdigit() for ch in out) and len(out) >= 3):
        return ""
    return out[:40]


def group_lines(boxes):
    """Join boxes that sit on the same row into lines. Returns [{"text","x","y","w","h","conf"}]."""
    lines = []
    for box in sorted(boxes, key=lambda b: (b["y"] + b["h"] / 2.0, b["x"])):
        cy = box["y"] + box["h"] / 2.0
        home = None
        for line in lines:
            lcy = line["y"] + line["h"] / 2.0
            gap = max(box["x"] - (line["x"] + line["w"]), line["x"] - (box["x"] + box["w"]))   # either side
            near = -0.5 * box["h"] <= gap <= 1.4 * max(box["h"], line["h"])
            if abs(cy - lcy) <= 0.6 * max(box["h"], line["h"]) and near and \
                    0.5 <= box["h"] / float(line["h"]) <= 2.0:
                home = line
                break
        if home is None:
            lines.append({"parts": [box]})
            lines[-1].update(_span([box]))
        else:
            home["parts"].append(box)
            home.update(_span(home["parts"]))
    for line in lines:
        line["parts"].sort(key=lambda b: b["x"])
        line["text"] = " ".join(b["text"] for b in line["parts"])
        line["conf"] = sum(b["conf"] for b in line["parts"]) / float(len(line["parts"]))
    lines.sort(key=lambda l: (l["y"], l["x"]))
    return lines


def _span(parts):
    left = min(b["x"] for b in parts)
    top = min(b["y"] for b in parts)
    right = max(b["x"] + b["w"] for b in parts)
    bottom = max(b["y"] + b["h"] for b in parts)
    heights = sorted(b["h"] for b in parts)
    return {"x": left, "y": top, "w": right - left, "h": heights[len(heights) // 2]}


def _attach_strength(lines):
    """'NUTRA' on one line and '9G' right under it belong together: join them."""
    out = []
    used = set()
    for i, line in enumerate(lines):
        if i in used:
            continue
        merged = dict(line)
        for j in range(i + 1, len(lines)):
            below = lines[j]
            gap = below["y"] - (merged["y"] + merged["h"])
            if gap > 1.0 * merged["h"]:
                break
            overlap = min(merged["x"] + merged["w"], below["x"] + below["w"]) - max(merged["x"], below["x"])
            short = len(below["text"].replace(" ", "")) <= 6 and any(ch.isdigit() for ch in below["text"])
            if short and overlap > -merged["h"] and below["h"] >= 0.25 * merged["h"] and gap >= -merged["h"]:
                merged["text"] = merged["text"] + " " + below["text"]
                merged["h"] = max(merged["h"], below["h"])
                merged["w"] = max(merged["x"] + merged["w"], below["x"] + below["w"]) - merged["x"]
                used.add(j)
                break
        out.append(merged)
    return out


def _distance(line, tip):
    """Pixels from the fingertip to the line's box (0 when the tip is on it)."""
    dx = max(line["x"] - tip[0], 0, tip[0] - (line["x"] + line["w"]))
    dy = max(line["y"] - tip[1], 0, tip[1] - (line["y"] + line["h"]))
    return math.hypot(dx, dy)


def pick_names(boxes, image_size, finger=None, limit=4):
    """Best guesses for the name, most likely first: [{"text", "why", "score"}].

    why is "pointed" (the finger points at it), "biggest" (largest clear print) or "also".
    """
    width, height = image_size
    ref = max(height, 0.5 * width)                      # distance scale (a wide, short box would be too strict)
    good = [b for b in boxes if b.get("conf", 0) >= 30 and b["text"].strip()]
    lines = _attach_strength(group_lines(good))
    cands = []
    for line in lines:
        if JUNK_LINE.search(line["text"]):
            continue
        text = clean_text(line["text"])
        if not text or len(_words(text)) > MAX_WORDS:
            continue
        rel_h = line["h"] / float(height)
        cands.append({"text": text, "line": line, "rel_h": rel_h, "conf": line["conf"]})
    if not cands:
        return []

    for c in cands:                                     # size check
        c["size_score"] = min(c["rel_h"], 0.3) * (0.4 + 0.6 * c["conf"] / 100.0)

    pointed = None
    if finger:
        tip = (finger["x"], finger["y"])
        best = None
        for c in cands:
            dist = _distance(c["line"], tip) / float(ref)
            cx = c["line"]["x"] + c["line"]["w"] / 2.0
            cy = c["line"]["y"] + c["line"]["h"] / 2.0
            norm = math.hypot(cx - tip[0], cy - tip[1]) or 1.0
            ahead = ((cx - tip[0]) * finger["dx"] + (cy - tip[1]) * finger["dy"]) / norm
            score = math.exp(-dist / 0.08) * (1.0 if ahead > -0.2 else 0.5) * (0.5 + 0.5 * c["conf"] / 100.0)
            c["finger_score"] = score
            if dist <= 0.2 and (best is None or score > best["finger_score"]):
                best = c
        pointed = best

    ranked = sorted(cands, key=lambda c: -c["size_score"])
    ordered = []
    if pointed:
        ordered.append((pointed, "pointed"))
    biggest = ranked[0]
    if not pointed or biggest["text"] != pointed["text"]:
        ordered.append((biggest, "biggest"))
    for c in ranked[1:]:
        ordered.append((c, "also"))
    out, seen = [], set()
    for c, why in ordered:
        if c["text"] in seen:
            continue
        seen.add(c["text"])
        out.append({"text": c["text"], "why": why,
                    "box": {k: c["line"][k] for k in ("x", "y", "w", "h")},
                    "score": c.get("finger_score", 0) if why == "pointed" else c["size_score"]})
        if len(out) >= limit:
            break
    return out


def is_pack_like(picks, min_conf_boxes=None):
    """True when the best guess looks like a printed name (used to decide a pack is in view)."""
    return bool(picks) and len(picks[0]["text"]) >= 3
