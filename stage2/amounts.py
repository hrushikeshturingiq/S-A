"""Money and date parsing for Indian bank statements. Exact: money -> integer paise via Decimal, never float.

parse_amount accepts: 1,23,456.78 | 12,345,678.90 | 1234.5 | (1,234.00) | -500 | 500- | 1,234.00 Dr | 1234.5Cr |
₹ 1,000 | Rs.10 | INR 10.00. Returns (paise | None, 'Dr'|'Cr'|None, reasons). The sign of a bracketed / minus amount is
reported as drcr 'Dr' only when no explicit Dr/Cr is present and reason `negative_sign` is added; callers decide.
parse_date accepts numeric d/m/y in any separator (/ - . space), d-MMM-yyyy, d MMM yy, yyyy-mm-dd.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

_CURRENCY = re.compile(r"(?i)^(?:₹|rs\.?|inr)\s*|\s*(?:₹|rs\.?|inr)$")
_DRCR = re.compile(r"(?i)\s*\(?\b(dr|cr)\b\.?\)?\s*$|(?<=\d)\s*(dr|cr)\.?\s*$")
_GROUPED = re.compile(r"^\d{1,3}(?:,\d{2})*,\d{3}(?:\.\d+)?$|^\d{1,3}(?:,\d{3})+(?:\.\d+)?$|^\d+(?:\.\d+)?$|^\.\d+$")
_MONTHS = {m: i + 1 for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_MONTHS.update({"sept": 9, "june": 6, "july": 7})


def parse_amount(s: str | None) -> tuple[int | None, str | None, list[str]]:
    if s is None:
        return None, None, ["empty"]
    t = re.sub(r"\s+", " ", str(s)).strip()
    if not t or t in ("-", "--", "—", "nil", "NIL"):
        return None, None, ["empty"]
    reasons: list[str] = []
    drcr = None
    m = _DRCR.search(t)
    if m:
        drcr = (m.group(1) or m.group(2)).capitalize()
        t = t[:m.start()].strip()
    t = _CURRENCY.sub("", t).strip()
    neg = False
    if t.startswith("(") and t.endswith(")"):
        neg, t = True, t[1:-1].strip()
    if t.startswith("-") or t.startswith("−"):
        neg, t = True, t[1:].strip()
    elif t.endswith("-"):
        neg, t = True, t[:-1].strip()
    if t.startswith("+"):
        t = t[1:].strip()
    t = _CURRENCY.sub("", t).strip()
    if not _GROUPED.match(t):
        if re.fullmatch(r"[\d,]+(?:\.\d+)?", t):
            reasons.append("irregular_grouping")
        else:
            return None, drcr, ["not_an_amount"]
    try:
        d = Decimal(t.replace(",", ""))
    except InvalidOperation:
        return None, drcr, ["not_an_amount"]
    if d.as_tuple().exponent < -2:
        reasons.append("more_than_2_decimals")
    paise = int((d * 100).to_integral_value())
    if neg:
        reasons.append("negative_sign")
        if drcr is None:
            drcr = "Dr"
        elif drcr == "Cr":
            reasons.append("sign_conflicts_drcr")
    return paise, drcr, reasons


def _year(y: str) -> int:
    v = int(y)
    return v + 2000 if len(y) == 2 and v < 70 else (v + 1900 if len(y) == 2 else v)


def _iso(y: int, m: int, d: int) -> str | None:
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def parse_date(s: str | None, dayfirst: bool = True) -> tuple[str | None, bool, list[str]]:
    """Return (ISO date | None, ambiguous, reasons). ambiguous = both d/m and m/d are valid and differ."""
    if not s:
        return None, False, ["empty"]
    t = re.sub(r"\s+", " ", str(s)).strip().rstrip(",")
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", t)
    if m:
        iso = _iso(int(m[1]), int(m[2]), int(m[3]))
        return iso, False, [] if iso else ["invalid_date"]
    m = re.fullmatch(r"(\d{1,2})[-/. ]([A-Za-z]{3,9})\.?[-/., ]+(\d{2}|\d{4})", t)
    if m:
        mon = _MONTHS.get(m[2].lower()[:4] if m[2].lower()[:4] in _MONTHS else m[2].lower()[:3])
        if mon is None:
            return None, False, ["unknown_month"]
        iso = _iso(_year(m[3]), mon, int(m[1]))
        return iso, False, [] if iso else ["invalid_date"]
    m = re.fullmatch(r"(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{2}|\d{4})", t)
    if m:
        a, b, y = int(m[1]), int(m[2]), _year(m[3])
        first = _iso(y, b, a) if dayfirst else _iso(y, a, b)
        other = _iso(y, a, b) if dayfirst else _iso(y, b, a)
        if first:
            amb = other is not None and other != first
            return first, amb, ["ambiguous_day_month"] if amb else []
        if other:
            return other, False, ["day_month_swapped"]
        return None, False, ["invalid_date"]
    return None, False, ["not_a_date"]


def resolve_dayfirst(raw_dates: list[str]) -> tuple[bool, bool]:
    """Decide day-first for a whole statement from its numeric dates. Returns (dayfirst, proven).
    Proven when some date has first part > 12 (day-first) or second part > 12 (month-first)."""
    df = mf = 0
    for s in raw_dates:
        m = re.fullmatch(r"\s*(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{2}|\d{4})\s*", s or "")
        if not m:
            continue
        a, b = int(m[1]), int(m[2])
        if a > 12 >= b:
            df += 1
        elif b > 12 >= a:
            mf += 1
    if mf and not df:
        return False, True
    return True, df > 0 or not any(re.fullmatch(r"\s*\d{1,2}[-/. ]\d{1,2}[-/. ]\d{2,4}\s*", x or "") for x in raw_dates)


def fmt_paise(p: int | None) -> str:
    """Numeric only (for audit/debug): 123456 -> '1234.56'."""
    if p is None:
        return ""
    sign = "-" if p < 0 else ""
    p = abs(p)
    return f"{sign}{p // 100}.{p % 100:02d}"
