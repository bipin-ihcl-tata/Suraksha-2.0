"""Workbook-level descriptive metadata that isn't part of any per-property
data sheet -- e.g. the Group Delayed Summary Report's own "Generated on" date
and reporting "Period" -- so it isn't modeled by the `Plan` at all.

Found generically by scanning every sheet's raw cells for a recognizable
label, never a hardcoded sheet name or cell address: the cover/dashboard
sheet carrying this metadata is sparse (label/value pairs, not a tabular
header+rows shape) and its name/layout can vary between exports.
"""

from __future__ import annotations

from datetime import date

from . import dates

_REPORT_DATE_LABELS = ("generated on",)
_PERIOD_LABELS = ("period",)


def _norm_label(value) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().strip(":").lower()


def _find_label_value(data: dict, labels: tuple[str, ...]) -> str | None:
    for sheet in data.values():
        for row in sheet.get("raw_rows", []):
            for i, cell in enumerate(row):
                if _norm_label(cell) not in labels:
                    continue
                for next_cell in row[i + 1 :]:
                    if next_cell not in (None, ""):
                        return next_cell
    return None


def source_report_date(data: dict) -> date | None:
    """The workbook's own "Generated on" date, if findable -- never a stand-in
    for the SharePoint file-modification timestamp, which can differ from
    when the underlying export itself was actually produced."""
    value = _find_label_value(data, _REPORT_DATE_LABELS)
    if value is None:
        return None
    return dates.parse_date(value)


def source_period(data: dict) -> str | None:
    """The workbook's own reporting period label (e.g. "01-Sep-2026 till
    01-Dec-2026"), if findable. Display-only; never parsed into dates."""
    value = _find_label_value(data, _PERIOD_LABELS)
    return str(value) if value is not None else None
