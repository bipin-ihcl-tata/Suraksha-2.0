"""Generic, structure-agnostic Excel extraction.

No sheet allowlist, no fixed header-row index, no category knowledge — that
business logic now lives in the LLM agent's prompt (see `llm_agent.py` and
`CLAUDE.md`). This module only turns workbook bytes into plain dict/list data.
"""

from typing import Optional

import xlrd

PROPERTY_COLUMN = "Property"
_ID_COLUMN_CANDIDATES = ("Instance Id", "Intance Id")
_HEADER_SCAN_ROWS = 15
_MAX_UNFILTERED_SHEET_ROWS = 50
_MAX_CELL_CHARS = 250


def _is_hidden(wb: xlrd.book.Book, sheet_index: int) -> bool:
    visibility = getattr(wb, "_sheet_visibility", None)
    if visibility is None:
        return False
    try:
        return visibility[sheet_index] != 0
    except (IndexError, TypeError):
        return False


def _detect_header_row(sh: xlrd.sheet.Sheet) -> int:
    best_row, best_score = 0, -1
    for r in range(min(_HEADER_SCAN_ROWS, sh.nrows)):
        values = sh.row_values(r)
        score = sum(1 for v in values if isinstance(v, str) and v.strip())
        if score > best_score:
            best_row, best_score = r, score
    return best_row


def _cell_value(sh: xlrd.sheet.Sheet, wb: xlrd.book.Book, r: int, c: int):
    v = sh.cell_value(r, c)
    if sh.cell_type(r, c) == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate_as_datetime(v, wb.datemode).date().isoformat()
        except Exception:
            return v
    return v


def _read_sheet(wb: xlrd.book.Book, sheet_index: int) -> dict:
    sh = wb.sheet_by_index(sheet_index)
    header_row = _detect_header_row(sh)
    headers = sh.row_values(header_row)
    idx = {h.strip(): c for c, h in enumerate(headers) if isinstance(h, str) and h.strip()}

    rows = []
    for r in range(header_row + 1, sh.nrows):
        row = {name: _cell_value(sh, wb, r, c) for name, c in idx.items()}
        if any(v not in (None, "") for v in row.values()):
            rows.append(row)

    return {
        "hidden": _is_hidden(wb, sheet_index),
        "headers": list(idx.keys()),
        "rows": rows,
    }


def extract_workbook(file_bytes: bytes) -> dict[str, dict]:
    """Dump every sheet in the workbook (including hidden ones) to plain data."""
    wb = xlrd.open_workbook(file_contents=file_bytes)
    return {name: _read_sheet(wb, i) for i, name in enumerate(wb.sheet_names())}


def list_properties(extracted: dict[str, dict]) -> list[str]:
    props: set[str] = set()
    for sheet in extracted.values():
        if PROPERTY_COLUMN not in sheet["headers"]:
            continue
        for row in sheet["rows"]:
            p = row.get(PROPERTY_COLUMN)
            if p:
                props.add(p)
    return sorted(props)


def resolve_property(extracted: dict[str, dict], code: str) -> list[str]:
    code = code.strip()
    return sorted({p for p in list_properties(extracted) if code in p})


def _drop_verbose_columns(rows: list[dict]) -> list[dict]:
    """Drop columns that are consistently long free-text (legal clause/
    description/penalty text, often 1-4k+ chars) so they don't dominate the
    LLM payload. This is a generic per-column size statistic, not a
    column-name allowlist: identifying fields the report actually needs
    (Legislation, Compliance/License titles, dates, names) stay well under
    this cap in practice; verbose legal prose doesn't. Dropping the whole
    column (rather than truncating each cell) avoids sending unreadable
    half-sentence fragments that nothing downstream uses anyway.
    """
    if not rows:
        return rows
    max_len: dict[str, int] = {}
    for row in rows:
        for k, v in row.items():
            if isinstance(v, str):
                max_len[k] = max(max_len.get(k, 0), len(v))
    verbose_cols = {k for k, length in max_len.items() if length > _MAX_CELL_CHARS}
    if not verbose_cols:
        return rows
    return [{k: v for k, v in row.items() if k not in verbose_cols} for row in rows]


def _id_column(headers: list[str]) -> Optional[str]:
    for c in _ID_COLUMN_CANDIDATES:
        if c in headers:
            return c
    return None


def _drop_redundant_sheets(filtered: dict[str, dict]) -> dict[str, dict]:
    """Drop sheets whose rows (matched by an Instance Id-like column) are a
    subset of another sheet's rows already in the payload -- the same
    record viewed from a different filtered angle (e.g. a "pending
    owner/approver action" sheet vs. the master sheet it's filtered from)
    adds nothing but duplicate tokens. Detected statistically (by ID-set
    containment), not by sheet name, so it generalizes to any workbook with
    this pattern rather than assuming this one's sheet names.
    """
    id_sets: dict[str, set] = {}
    for name, sheet in filtered.items():
        col = _id_column(sheet["headers"])
        if col and sheet["rows"]:
            ids = {row.get(col) for row in sheet["rows"] if row.get(col) not in (None, "")}
            if ids:
                id_sets[name] = ids

    redundant: set[str] = set()
    for b_name, b_ids in id_sets.items():
        for a_name, a_ids in id_sets.items():
            if a_name == b_name or b_name in redundant:
                continue
            same_size = len(a_ids) == len(b_ids)
            if b_ids <= a_ids and (len(a_ids) > len(b_ids) or (same_size and a_name < b_name)):
                redundant.add(b_name)
                break

    return {name: sheet for name, sheet in filtered.items() if name not in redundant}


def filter_to_property(extracted: dict[str, dict], property_string: str) -> dict[str, dict]:
    """Keep only rows for `property_string` on sheets that have a Property column;
    pass small reference/lookup sheets (no Property column) through unfiltered, but
    drop large ones (e.g. portfolio-wide Location/Legislation Details, often
    thousands of rows spanning every property) since they can't be specific to a
    single property and would otherwise dominate the payload for no benefit.
    """
    filtered: dict[str, dict] = {}
    for name, sheet in extracted.items():
        if PROPERTY_COLUMN in sheet["headers"]:
            rows = [row for row in sheet["rows"] if row.get(PROPERTY_COLUMN) == property_string]
            filtered[name] = {"hidden": sheet["hidden"], "headers": sheet["headers"], "rows": _drop_verbose_columns(rows)}
        elif len(sheet["rows"]) <= _MAX_UNFILTERED_SHEET_ROWS:
            filtered[name] = {
                "hidden": sheet["hidden"],
                "headers": sheet["headers"],
                "rows": _drop_verbose_columns(sheet["rows"]),
            }
    return _drop_redundant_sheets(filtered)
