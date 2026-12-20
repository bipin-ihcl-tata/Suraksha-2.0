"""Date parsing/formatting shared by the executor, risk and report modules.

Report date is always "today" in the configured timezone — never read from the
workbook.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .config import get_settings

_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_DMY_DASH_RE = re.compile(r"^(\d{1,2})-([A-Za-z]{3,9})-(\d{2,4})$")
_DMY_SLASH_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$")
# e.g. "01 Dec 2026 at  9:34AM" (a report's own "Generated on" timestamp) -- not
# anchored at the end, so trailing time-of-day text is tolerated.
_DMY_SPACE_RE = re.compile(r"^(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})")
_MONTH_ABBR = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH_ABBR_DISPLAY = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_NAMES_DISPLAY = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def today() -> date:
    return datetime.now(ZoneInfo(get_settings().timezone)).date()


def fmt_table_date(d: date | None) -> str:
    """DD-Mon-YYYY, for table cells. Shared by `report.py` and `actions.py`
    so every surface agrees on date formatting."""
    return f"{d.day:02d}-{_MONTH_ABBR_DISPLAY[d.month - 1]}-{d.year}" if d else "—"


def fmt_short_date(d: date | None) -> str:
    """"DD Mon", no year -- for the At a Glance callout buckets, where the
    report's own calculation date already pins the year contextually."""
    return f"{d.day} {_MONTH_ABBR_DISPLAY[d.month - 1]}" if d else "—"


def fmt_prose_date(d: date | None) -> str:
    """Long form, for prose (e.g. the PDF intro sentence)."""
    return f"{d.day} {_MONTH_NAMES_DISPLAY[d.month - 1]} {d.year}" if d else "—"


def parse_date(value) -> date | None:
    """Best-effort date parse. Returns None (never raises) when unparseable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        # Excel serial date (1900 date system); xlrd/openpyxl readers normally
        # convert these before this point, but guard in case a raw serial slips through.
        try:
            base = date(1899, 12, 30)
            return date.fromordinal(base.toordinal() + int(value))
        except (ValueError, OverflowError):
            return None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    m = _ISO_RE.match(text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None

    m = _DMY_DASH_RE.match(text)
    if m:
        day, mon_name, year = m.groups()
        month = _MONTH_ABBR.get(mon_name[:3].lower())
        if month:
            year_i = int(year)
            if year_i < 100:
                year_i += 2000
            try:
                return date(year_i, month, int(day))
            except ValueError:
                return None

    m = _DMY_SPACE_RE.match(text)
    if m:
        day, mon_name, year = m.groups()
        month = _MONTH_ABBR.get(mon_name[:3].lower())
        if month:
            try:
                return date(int(year), month, int(day))
            except ValueError:
                return None

    m = _DMY_SLASH_RE.match(text)
    if m:
        day, month, year = (int(g) for g in m.groups())
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            return None

    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue

    return None
