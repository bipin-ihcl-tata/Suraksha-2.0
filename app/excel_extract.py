"""Generic, structure-agnostic Excel extraction.

No sheet allowlist, no fixed header-row index, no category knowledge, no
hardcoded property column, and no lossy heuristics that drop columns/rows —
that business logic lives in the plan (`plan_schema.py`, produced by
`planner.py` or `default_plan.json`) and is applied by `executor.py`. This
module only turns workbook bytes into plain dict/list data, one entry per
sheet (including hidden ones), with every row and column intact.
"""

from __future__ import annotations

from datetime import date, datetime

import openpyxl
import xlrd

_HEADER_SCAN_ROWS = 15

# Used only to *detect* which row is the header row (vocabulary score) — never
# to decide what a column means. That's the planner/LLM's job.
_HEADER_VOCABULARY = (
    "property", "status", "due date", "due", "owner", "approver", "license",
    "compliance", "legislation", "instance id", "intance id", "department",
    "approval status", "approval required", "brand", "entity", "penalty",
)


def _vocabulary_score(values: list) -> int:
    score = 0
    for v in values:
        if isinstance(v, str) and v.strip():
            low = v.strip().lower()
            if any(term in low for term in _HEADER_VOCABULARY):
                score += 1
    return score


def _text_score(values: list) -> int:
    return sum(1 for v in values if isinstance(v, str) and v.strip())


def _detect_header_row(row_values_fn, n_rows: int) -> int:
    """Pick the header row by vocabulary score first, falling back to the row
    with the most non-empty text cells on a tie (score 0 everywhere)."""
    best_row, best_vocab, best_text = 0, -1, -1
    for r in range(min(_HEADER_SCAN_ROWS, n_rows)):
        values = row_values_fn(r)
        vocab = _vocabulary_score(values)
        text = _text_score(values)
        if (vocab, text) > (best_vocab, best_text):
            best_row, best_vocab, best_text = r, vocab, text
    return best_row


def _is_xlsx(file_bytes: bytes) -> bool:
    return file_bytes[:2] == b"PK"


def _read_xls(file_bytes: bytes) -> dict[str, dict]:
    wb = xlrd.open_workbook(file_contents=file_bytes)
    visibility = getattr(wb, "_sheet_visibility", None)

    def cell_value(sh, r, c):
        v = sh.cell_value(r, c)
        if sh.cell_type(r, c) == xlrd.XL_CELL_DATE:
            try:
                return xlrd.xldate_as_datetime(v, wb.datemode).date().isoformat()
            except Exception:
                return v
        return v

    sheets: dict[str, dict] = {}
    for i, name in enumerate(wb.sheet_names()):
        sh = wb.sheet_by_index(i)

        # Every row, every column, with no header-row model applied -- needed for
        # sparse label/value sheets (e.g. a cover sheet's "Generated on: <date>")
        # that don't fit the tabular header+rows shape at all, and reused below
        # to derive the tabular headers/rows without re-reading cells twice.
        raw_rows = [[cell_value(sh, r, c) for c in range(sh.ncols)] for r in range(sh.nrows)]

        def row_values(r, _rows=raw_rows):
            return _rows[r]

        header_row = _detect_header_row(row_values, sh.nrows)
        headers = raw_rows[header_row] if raw_rows else []
        idx = {h.strip(): c for c, h in enumerate(headers) if isinstance(h, str) and h.strip()}

        rows = []
        for r in range(header_row + 1, sh.nrows):
            row = {name_: raw_rows[r][c] for name_, c in idx.items()}
            if any(v not in (None, "") for v in row.values()):
                rows.append(row)

        hidden = False
        if visibility is not None:
            try:
                hidden = visibility[i] != 0
            except (IndexError, TypeError):
                hidden = False

        sheets[name] = {
            "hidden": hidden,
            "header_row": header_row,
            "headers": list(idx.keys()),
            "rows": rows,
            "raw_rows": raw_rows,
        }
    return sheets


def _read_xlsx(file_bytes: bytes) -> dict[str, dict]:
    import io

    def convert_cell(v):
        if isinstance(v, datetime):
            return v.date().isoformat()
        if isinstance(v, date):
            return v.isoformat()
        return v

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    sheets: dict[str, dict] = {}
    for ws in wb.worksheets:
        all_rows = [[convert_cell(v) for v in row] for row in ws.iter_rows(values_only=True)]
        n_rows = len(all_rows)

        def row_values(r, _rows=all_rows):
            return list(_rows[r]) if r < len(_rows) else []

        header_row = _detect_header_row(row_values, n_rows)
        headers = all_rows[header_row] if header_row < n_rows else []
        idx = {h.strip(): c for c, h in enumerate(headers) if isinstance(h, str) and h.strip()}

        rows = []
        for r in range(header_row + 1, n_rows):
            raw = all_rows[r]
            row = {name_: (raw[c] if c < len(raw) else None) for name_, c in idx.items()}
            if any(v not in (None, "") for v in row.values()):
                rows.append(row)

        sheets[ws.title] = {
            "hidden": ws.sheet_state != "visible",
            "header_row": header_row,
            "headers": list(idx.keys()),
            "rows": rows,
            "raw_rows": all_rows,
        }
    wb.close()
    return sheets


def extract_workbook(file_bytes: bytes) -> dict[str, dict]:
    """Dump every sheet in the workbook (including hidden ones) to plain data:
    `{sheet_name: {hidden, header_row, headers, rows}}`. Reader is chosen by
    file signature, not extension, so a mis-named file still parses."""
    if _is_xlsx(file_bytes):
        return _read_xlsx(file_bytes)
    return _read_xls(file_bytes)
