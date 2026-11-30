# -*- coding: utf-8 -*-
"""Turn text read from a medicine pack into the most likely medicine names.

Pure Python (difflib), so it needs nothing installed. If `rapidfuzz` happens to be
installed it is used for speed; the results are the same kind of similarity score.
Works on Python 3.8+.
"""
import csv
import difflib
import re

try:  # optional speed-up
    from rapidfuzz import fuzz as _fuzz

    def _similarity(a, b):
        return _fuzz.ratio(a, b) / 100.0
except Exception:  # noqa - rapidfuzz is optional
    def _similarity(a, b):
        return difflib.SequenceMatcher(None, a, b).ratio()

# Letters that OCR often returns instead of digits. Only used on number-looking tokens.
_TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "|": "1",
             "S": "5", "B": "8", "Z": "2", "G": "6"}

MIN_WORD_SIMILARITY = 0.6   # a pack word must be at least this close to count
STRIP_BONUS = 0.05          # extra credit when the matched word is printed large


def load_names(path):
    """Read medicine names from medicines.csv (column `name`)."""
    names = []
    seen = set()
    with open(path, newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            name = " ".join((row.get("name") or "").upper().split())
            # `seen` (a set, O(1) lookup) is what makes this safe on a 100,000+ row file - checking
            # "in names" against the growing list itself was O(n) per row, O(n^2) overall, and on the
            # big bulk-imported medicines.csv that alone could take minutes before a single OCR match
            # was even attempted.
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    return names


# Digits that OCR often returns instead of letters. Only used when comparing words.
_TO_LETTER = {"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G"}


def split_tokens(text):
    """'Dolo650 tab.' -> ['DOLO', '650', 'TAB']  (upper case, letters/digits only).

    Letters glued to a number are split ('PAN40' -> PAN, 40). A word with digits mixed
    into the middle ('D0L0', 'M1') is kept whole, so damaged brand names stay in one piece.
    """
    out = []
    for chunk in re.findall(r"[A-Z0-9|]+", text.upper()):
        glued = re.fullmatch(r"([A-Z|]{2,})([0-9]+)", chunk) or re.fullmatch(r"([0-9]+)([A-Z|]{2,})", chunk)
        if glued:
            out.extend(glued.groups())
        else:
            out.append(chunk)
    return out


def digit_form(token):
    """Fix look-alike letters in a number-like token ('6S0' -> '650').

    Only tokens that really contain a digit are treated as numbers, so a word such as
    DOLO is never turned into digits.
    """
    if not token or not any(ch.isdigit() for ch in token):
        return ""
    fixed = "".join(_TO_DIGIT.get(ch, ch) for ch in token)
    return fixed if fixed.isdigit() else ""


def alpha_forms(token):
    """The word as read, plus a version with look-alike digits turned back into letters."""
    swapped = "".join(_TO_LETTER.get(ch, ch) for ch in token)
    return (token,) if swapped == token else (token, swapped)


def _prepare(ocr_words):
    """Accept ['Dolo', '650'] or [('Dolo', 40), ('650', 22)] -> [(TOKEN, height)]."""
    prepared = []
    for item in ocr_words:
        if isinstance(item, (tuple, list)):
            text, height = item[0], float(item[1])
        else:
            text, height = item, 1.0
        for tok in split_tokens(str(text)):
            prepared.append((tok, height))
    return prepared


def _word_weight(token):
    return 1.0 if token.isdigit() else min(len(token), 8) / 4.0


def score_name(name, tokens, max_height):
    """0..1 - how well the pack words cover this medicine's name."""
    parts = split_tokens(name)
    if not parts:
        return 0.0
    total = 0.0
    got = 0.0
    bonus = 0.0
    for part in parts:
        weight = _word_weight(part)
        total += weight
        best = 0.0
        best_height = 0.0
        for tok, height in tokens:
            if part.isdigit():
                sim = 1.0 if (tok == part or digit_form(tok) == part) else 0.0
            else:
                sim = max(_similarity(a, b) for a in alpha_forms(part) for b in alpha_forms(tok))
                if sim < MIN_WORD_SIMILARITY:
                    sim = 0.0
            if sim > best or (sim == best and sim > 0 and height > best_height):
                best, best_height = sim, height
        got += weight * best
        if best >= 0.8 and not part.isdigit() and max_height > 0:
            bonus = max(bonus, STRIP_BONUS * (best_height / max_height))
    return min(1.0, got / total + bonus)


def match(ocr_words, names, top=3):
    """Return up to `top` (name, score) pairs, best first. Score is 0..1."""
    tokens = _prepare(ocr_words)
    if not tokens:
        return []
    max_height = max(h for _, h in tokens)
    scored = [(name, score_name(name, tokens, max_height)) for name in names]
    scored = [item for item in scored if item[1] > 0]
    scored.sort(key=lambda item: (-item[1], len(item[0]), item[0]))
    return scored[:top]


_COMMON_NAMES = None


def _common_names():
    """Your original, curated medicine names (e.g. DOLO 650) - loaded once and cached, so everyday
    names are never buried under obscure matches from the much bigger bulk-imported medicines.csv."""
    global _COMMON_NAMES
    if _COMMON_NAMES is None:
        import os
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "common_medicines.csv")
        _COMMON_NAMES = set(load_names(path)) if os.path.exists(path) else set()
    return _COMMON_NAMES


def search_text(query, names, limit=8):
    """Plain type-ahead: every typed word must be inside the name (manual fallback).

    Common/curated names come first, so an everyday name like DOLO 650 is never buried under an
    obscure bulk-list match that happens to sort earlier alphabetically.
    """
    words = query.upper().split()
    if not words:
        return []
    common = _common_names()
    hits = [n for n in names if all(w in n for w in words)]
    hits.sort(key=lambda n: (n not in common, not n.startswith(words[0]), n))
    return hits[:limit]
