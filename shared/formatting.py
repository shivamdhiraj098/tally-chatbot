"""Indian currency formatting, Financial Year helpers, and safe Decimal parsing."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any


def to_decimal(value: Any, default: Decimal = Decimal("0.00")) -> Decimal:
    """Safely convert Tally numeric strings (including commas, Dr/Cr suffixes, parens) to Decimal."""
    if value is None:
        return default
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))

    text = str(value).strip()
    if not text:
        return default

    # Handle Tally "(1,234.50)" negative format
    is_paren_neg = text.startswith("(") and text.endswith(")")
    if is_paren_neg:
        text = text[1:-1].strip()

    # Handle explicit "Dr" / "Cr" suffix (Tally convention: Dr = negative, Cr = positive)
    sign_override: int | None = None
    lower = text.lower()
    if lower.endswith(" dr") or lower.endswith("dr."):
        sign_override = -1
        text = re.sub(r"\s*dr\.?$", "", text, flags=re.IGNORECASE).strip()
    elif lower.endswith(" cr") or lower.endswith("cr."):
        sign_override = 1
        text = re.sub(r"\s*cr\.?$", "", text, flags=re.IGNORECASE).strip()

    # Strip currency symbols, commas, spaces, and units
    text = text.replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    # Extract leading number if unit text follows (e.g. "100 Nos")
    match = re.match(r"^[+-]?\d+(?:\.\d+)?", text)
    if not match:
        return default

    try:
        dec = Decimal(match.group(0))
    except InvalidOperation:
        return default

    if is_paren_neg and dec > 0:
        dec = -dec
    if sign_override == -1:
        dec = -abs(dec)
    elif sign_override == 1:
        dec = abs(dec)

    return dec


def format_inr(amount: Decimal | float | int, symbol: str = "₹", show_sign: bool = False) -> str:
    """Format a number in Indian numbering system: ₹12,45,670.50."""
    val = to_decimal(amount).quantize(Decimal("0.01"))
    is_neg = val < 0
    val = abs(val)
    whole, frac = f"{val:.2f}".split(".")

    if len(whole) > 3:
        last3 = whole[-3:]
        rest = whole[:-3]
        parts = []
        while len(rest) > 2:
            parts.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            parts.append(rest)
        parts.reverse()
        formatted_whole = ",".join(parts) + "," + last3
    else:
        formatted_whole = whole

    prefix = "-" if is_neg else ("+" if show_sign and val > 0 else "")
    return f"{prefix}{symbol}{formatted_whole}.{frac}"


def format_inr_short(amount: Decimal | float | int, symbol: str = "₹") -> str:
    """Compact Indian format: ₹1.25 Cr, ₹45.20 Lakh, or ₹85,000."""
    val = to_decimal(amount)
    is_neg = val < 0
    abs_val = abs(val)
    prefix = "-" if is_neg else ""

    if abs_val >= Decimal("10000000"):
        return f"{prefix}{symbol}{(abs_val / Decimal('10000000')):.2f} Cr"
    if abs_val >= Decimal("100000"):
        return f"{prefix}{symbol}{(abs_val / Decimal('100000')):.2f} Lakh"
    return format_inr(val, symbol=symbol)


def format_dr_cr(tally_signed_amount: Decimal | float | int, symbol: str = "₹") -> str:
    """Format a Tally-signed balance (negative=Dr, positive=Cr) as '₹1,20,000.00 Dr'."""
    val = to_decimal(tally_signed_amount).quantize(Decimal("0.01"))
    if val == Decimal("0.00"):
        return f"{symbol}0.00"
    side = "Dr" if val < 0 else "Cr"
    return f"{format_inr(abs(val), symbol=symbol)} {side}"


def get_indian_fy(
    ref_date: date | None = None, fy_start_month: int = 4, fy_start_day: int = 1
) -> tuple[date, date]:
    """Return (fy_start, fy_end) for the Indian Financial Year containing ref_date."""
    d = ref_date or date.today()
    if (d.month, d.day) >= (fy_start_month, fy_start_day):
        start = date(d.year, fy_start_month, fy_start_day)
        end = date(d.year + 1, fy_start_month, fy_start_day)
    else:
        start = date(d.year - 1, fy_start_month, fy_start_day)
        end = date(d.year, fy_start_month, fy_start_day)
    # Subtract 1 day from next FY start
    from datetime import timedelta

    return start, end - timedelta(days=1)


def fy_label(ref_date: date | None = None) -> str:
    start, end = get_indian_fy(ref_date)
    return f"FY {start.year}-{str(end.year)[-2:]}"


def parse_tally_date(raw: str | None) -> date | None:
    """Parse Tally dates like '20261130' or '30-Nov-2026' or '2026-11-30'."""
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None
