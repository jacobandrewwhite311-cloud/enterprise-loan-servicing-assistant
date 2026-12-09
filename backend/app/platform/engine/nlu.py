from __future__ import annotations

import re

_UNITS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
          "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "a": 1, "an": 1}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_MULT = {"hundred": 100, "thousand": 1000, "k": 1000, "lakh": 100000, "lakhs": 100000, "lac": 100000,
         "lacs": 100000, "l": 100000, "crore": 10000000}

_NUM_RX = re.compile(
    r"(?P<cur>₹|rs\.?|inr|rupees?)?\s*(?P<num>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<mult>k\b|thousand|lakhs?|lacs?|l\b|crore)?\s*(?P<cur2>rupees?|rs\.?|inr)?", re.I)
_WORD_RX = re.compile(
    r"\b((?:(?:" + "|".join(list(_TENS) + list(_UNITS) + list(_MULT)) + r")[\s-]*(?:and\s+)?)+)(?:rupees?)?", re.I)


def _words_to_number(s: str) -> float | None:
    total, cur, seen = 0, 0, False
    for w in re.split(r"[\s-]+", s.lower().replace(" and ", " ")):
        if not w:
            continue
        if w in _UNITS:
            cur += _UNITS[w]
            seen = True
        elif w in _TENS:
            cur += _TENS[w]
            seen = True
        elif w in _MULT and w not in ("k", "l"):
            m = _MULT[w]
            if m == 100:
                cur = max(cur, 1) * 100
            else:
                total += max(cur, 1) * m
                cur = 0
            seen = True
    return float(total + cur) if seen else None


def extract_amount(text: str) -> float | None:
    best = None
    for m in _NUM_RX.finditer(text):
        num = float(m.group("num").replace(",", ""))
        mult = (m.group("mult") or "").lower()
        has_cur = bool(m.group("cur") or m.group("cur2"))
        if mult:
            num *= _MULT.get(mult, 1)
        tail = text[m.end():m.end() + 8].lower()
        if not has_cur and not mult and (num < 1000 or re.match(r"\s*(months?|days?|years?|emis?|%)", tail)):
            continue
        if re.match(r"\s*(months?|days?|years?)", tail):
            continue
        best = num
        break
    if best is None:
        for m in _WORD_RX.finditer(text):
            phrase = m.group(1)
            if not re.search(r"thousand|lakh|lac|crore|hundred", phrase, re.I):
                continue
            v = _words_to_number(phrase)
            if v and v >= 1000:
                best = v
                break
    return best


def extract_months(text: str) -> int | None:
    m = re.search(r"(\d+|" + "|".join(_UNITS) + r"|twelve)\s*(?:months?|mo\b)", text, re.I)
    if m:
        g = m.group(1).lower()
        return int(g) if g.isdigit() else _UNITS.get(g)
    if re.search(r"\b(a|one|last|past)\s+year\b", text, re.I):
        return 12
    return None


def extract_effect(text: str) -> str | None:
    t = text.lower()
    if re.search(r"(reduce|lower|decrease|smaller|cut|bring down)\w*\s+(?:my\s+|the\s+)?(emi|instal)", t) or "emi instead" in t:
        return "reduce_emi"
    if re.search(r"tenure|loan term|finish (my )?loan (sooner|earlier|faster)|close (it )?(sooner|earlier)", t):
        return "reduce_tenure"
    return None


AFFIRM = re.compile(r"^\s*(yes|yeah|yep|yup|sure|confirm(ed)?|go ahead|do it|please do|please proceed|proceed|"
                    r"ok(ay)?\s*(,\s*)?(go ahead|do it|confirm|proceed|yes)|that'?s (right|correct)|correct)\b", re.I)
NEGATE = re.compile(r"^\s*(no|nope|nah|cancel|don'?t|do not|stop|not now|never ?mind|wait)\b", re.I)


def is_affirmative(text: str) -> bool:
    return bool(AFFIRM.search(text))


def is_negative(text: str) -> bool:
    return bool(NEGATE.search(text))


def entities(text: str) -> dict:
    return {"amount": extract_amount(text), "months": extract_months(text), "effect": extract_effect(text),
            "loan_id": (m.group(0).upper() if (m := re.search(r"\bLN\d{5}\b", text, re.I)) else None),
            "txn_id": (m.group(0).upper() if (m := re.search(r"\bTXN\d{5,}\b", text, re.I)) else None)}
