"""Shared input validators (regex, VIN, date, decimal, email, phone) for VoltFleet."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
PHONE_RE = re.compile(r"^\+?[0-9\- ]{9,15}$")
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
PLATE_RE = re.compile(r"^[A-Z0-9 ]{2,15}$")

MAX_INT32 = 2_147_483_647
MAX_DECIMAL_8_2 = Decimal("999999.99")
MAX_DECIMAL_10_2 = Decimal("99999999.99")
MAX_DECIMAL_12_2 = Decimal("9999999999.99")


def quantize_2dp(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def too_long(value: str | None, limit: int) -> bool:
    return bool(value is not None and len(value) > limit)


def is_valid_email(value: str) -> bool:
    return bool(EMAIL_RE.match((value or "").strip()))


def is_valid_phone(value: str) -> bool:
    clean = (value or "").strip()
    return bool(PHONE_RE.match(clean)) and sum(ch.isdigit() for ch in clean) >= 7


def is_valid_vin(value: str) -> bool:
    """Validate 17-character ISO 3779 VIN (excluding I, O, Q)."""
    return bool(VIN_RE.match((value or "").strip().upper()))


def parse_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        d = Decimal(str(value).strip())
        if not d.is_finite():
            return None
        exp = d.as_tuple().exponent
        if abs(d.adjusted()) > 18 or (isinstance(exp, int) and exp < -100):
            return None
        return d
    except (InvalidOperation, ValueError):
        return None


def parse_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None
