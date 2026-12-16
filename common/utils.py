"""Small, well-tested helpers shared by the projects."""
import re
from datetime import date, timedelta

from common.settings import FX_TO_USD


# --------------------------------------------------------------------------- ISIN
def isin_check_digit(body11: str) -> str:
    """ISO 6166 check digit: letters -> numbers (A=10..Z=35), then Luhn."""
    digits = "".join(str(int(c, 36)) for c in body11.upper())
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 0:          # the right-most digit is doubled
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def is_valid_isin(isin) -> bool:
    if not isinstance(isin, str):
        return False
    s = isin.strip().upper()
    if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", s):
        return False
    return isin_check_digit(s[:11]) == s[11]


# ------------------------------------------------------------------ business days
def is_business_day(d: date) -> bool:
    return d.weekday() < 5          # holidays ignored on purpose (see README)


def add_business_days(d: date, n: int) -> date:
    step = 1 if n >= 0 else -1
    remaining = abs(n)
    while remaining:
        d += timedelta(days=step)
        if is_business_day(d):
            remaining -= 1
    return d


def business_days(start: date, end: date):
    out, d = [], start
    while d <= end:
        if is_business_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def business_days_between(d1: date, d2: date) -> int:
    """Business days from d1 to d2 (positive if d2 is later)."""
    if d1 == d2:
        return 0
    sign = 1 if d2 > d1 else -1
    lo, hi = (d1, d2) if d2 > d1 else (d2, d1)
    return sign * (len(business_days(lo, hi)) - (1 if is_business_day(lo) else 0))


# ------------------------------------------------------------------- normalising
def norm_ref(x) -> str:
    """'fo-2026000123 ' and 'FO2026000123' both become 'FO2026000123'."""
    if x is None or (isinstance(x, float) and x != x):
        return ""
    return re.sub(r"[^A-Z0-9]", "", str(x).upper())


def within_tol(left: float, right: float, abs_tol: float, rel_tol: float) -> bool:
    return abs(left - right) <= max(abs_tol, rel_tol * abs(left)) + 1e-9


def to_usd(amount: float, ccy: str) -> float:
    return amount * FX_TO_USD.get(ccy, 1.0)
