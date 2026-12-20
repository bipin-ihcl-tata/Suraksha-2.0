"""Workbook -> compact profile + layout fingerprint.

The profile is the *only* thing sent to the planner LLM (`planner.py`) — never
full row data — so it stays small and never leaks personal data unless
`MASK_NAMES_IN_PROFILE` is left off. It also gives us a `fingerprint` that
identifies "this layout", used to look up (or invalidate) a cached plan.
"""

from __future__ import annotations

import hashlib
import re

from . import dates
from .config import get_settings

_MAX_CELL_CHARS = 120
_NAME_COLUMN_HINTS = ("owner", "approver")
_ID_COLUMN_HINTS = ("instance id", "intance id")
_WHITESPACE_RE = re.compile(r"\s+")

# Columns whose *values* must never leave this process for the planner LLM --
# names/emails/comments/property-level detail/penalties/document refs/individual
# ids. Column *names* (headers) are not restricted; the planner needs them to map
# fields.
_RESTRICTED_VALUE_COLUMN_HINTS = (
    "owner", "approver", "email", "comment", "penalty", "reference", "ref doc",
    "instance id", "intance id", "property", "brand", "ownership", "entity",
    "region", "state", "city", "legislation", "clause", "additional information",
    "description", "compliance id", "eycomplianceid", "location", "phone",
    "address",
)


def _is_restricted_value_column(name: str) -> bool:
    low = name.strip().lower()
    return any(hint in low for hint in _RESTRICTED_VALUE_COLUMN_HINTS)


def _normalize(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.strip().lower())


def _truncate(value) -> object:
    if isinstance(value, str) and len(value) > _MAX_CELL_CHARS:
        return value[:_MAX_CELL_CHARS] + "…"
    return value


def _looks_like_id_column(name: str, rows: list[dict]) -> bool:
    low = name.strip().lower()
    if any(hint in low for hint in _ID_COLUMN_HINTS):
        return True
    if "id" not in low:
        return False
    values = [r.get(name) for r in rows if r.get(name) not in (None, "")]
    if len(values) < 5:
        return False
    return len(set(values)) == len(values)


def _date_column_stats(name: str, rows: list[dict]) -> dict | None:
    parsed = [dates.parse_date(r.get(name)) for r in rows if r.get(name) not in (None, "")]
    parsed = [d for d in parsed if d is not None]
    if len(parsed) < max(3, int(0.5 * len([r for r in rows if r.get(name) not in (None, "")]) or 1)):
        return None
    return {"min": min(parsed).isoformat(), "max": max(parsed).isoformat()}


def _distinct_values(name: str, rows: list[dict], max_distinct: int) -> dict[str, int] | None:
    counts: dict[str, int] = {}
    for r in rows:
        v = r.get(name)
        if v in (None, ""):
            continue
        key = str(v)
        counts[key] = counts.get(key, 0) + 1
        if len(counts) > max_distinct:
            return None
    return counts or None


def _mask_value(column: str, value, counter: dict[str, int]) -> object:
    low = column.strip().lower()
    if not any(hint in low for hint in _NAME_COLUMN_HINTS):
        return value
    if value in (None, ""):
        return value
    key = str(value)
    seen = counter.setdefault("_map", {})
    if key not in seen:
        seen[key] = f"Person {len(seen) + 1}"
    return seen[key]


def compute_fingerprint(extracted: dict[str, dict]) -> str:
    """The layout fingerprint alone -- sheet names, header rows, and column
    names, nothing else. Used on every request to look up a cached plan, so
    it must stay cheap: unlike `build_profile`, it never scans row content
    (no id-column detection, date-range stats, distinct-value counts, or
    sample rows), which is what makes it safe to call synchronously on every
    request instead of only when a new layout actually needs profiling."""
    fingerprint_parts: list[str] = []
    for name, sheet in sorted(extracted.items()):
        fingerprint_parts.append(_normalize(name))
        fingerprint_parts.append(str(sheet.get("header_row", 0)))
        fingerprint_parts.extend(_normalize(h) for h in sheet["headers"])
    return hashlib.sha256("\x1f".join(fingerprint_parts).encode("utf-8")).hexdigest()


def build_profile(extracted: dict[str, dict]) -> dict:
    """The full profile sent to the planner LLM when a layout is actually
    new -- includes per-column sampling/stats, so it's comparatively
    expensive (scans every row of every column). Callers that only need the
    fingerprint to look up an already-approved plan should call
    `compute_fingerprint` instead and avoid this cost on the common path."""
    settings = get_settings()
    sample_n = settings.profile_sample_rows
    distinct_max = settings.profile_distinct_max
    mask = settings.mask_names_in_profile

    sheets_profile: dict[str, dict] = {}

    for name, sheet in sorted(extracted.items()):
        headers = sheet["headers"]
        rows = sheet["rows"]
        header_row = sheet.get("header_row", 0)

        date_columns = {}
        id_columns = []
        distinct_values = {}
        for h in headers:
            if _looks_like_id_column(h, rows):
                id_columns.append(h)
                continue
            stats = _date_column_stats(h, rows)
            if stats:
                date_columns[h] = stats
                continue
            dv = _distinct_values(h, rows, distinct_max)
            if dv:
                distinct_values[h] = dv

        sample_rows = []
        mask_counter: dict[str, dict] = {}
        for row in rows[:sample_n]:
            sample = {}
            for h in headers:
                v = _truncate(row.get(h))
                if mask:
                    v = _mask_value(h, v, mask_counter.setdefault(h, {}))
                sample[h] = v
            sample_rows.append(sample)

        missing_counts = {h: sum(1 for r in rows if r.get(h) in (None, "")) for h in headers}

        sheets_profile[name] = {
            "name": name,
            "n_rows": len(rows),
            "n_cols": len(headers),
            "hidden": sheet.get("hidden", False),
            "header_row": header_row,
            "columns": headers,
            "sample_rows": sample_rows,
            "distinct_values": distinct_values,
            "date_columns": date_columns,
            "id_columns": id_columns,
            "missing_counts": missing_counts,
        }

    return {"fingerprint": compute_fingerprint(extracted), "sheets": sheets_profile}


def to_planner_payload(profile: dict) -> dict:
    """The *only* projection of the workbook ever sent to the planner LLM.
    Never raw sample rows; `distinct_values` restricted to approved categorical
    fields only (statuses/classifications), never names, emails, comments,
    property-level detail, penalties, document references or individual ids.
    Structural metadata (sheet/column names, header rows, date ranges, id
    column names, missing counts) is not sensitive and is sent in full -- the
    planner needs it to map fields correctly."""
    sheets_payload = {}
    for name, sheet in profile["sheets"].items():
        sheets_payload[name] = {
            "name": sheet["name"],
            "n_rows": sheet["n_rows"],
            "n_cols": sheet["n_cols"],
            "hidden": sheet["hidden"],
            "header_row": sheet["header_row"],
            "columns": sheet["columns"],
            "distinct_values": {
                h: counts for h, counts in sheet["distinct_values"].items() if not _is_restricted_value_column(h)
            },
            "date_columns": sheet["date_columns"],
            "id_columns": sheet["id_columns"],
            "missing_counts": sheet["missing_counts"],
        }
    return {"fingerprint": profile["fingerprint"], "sheets": sheets_payload}
