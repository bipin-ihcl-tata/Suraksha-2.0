"""Builds the Consolidated Action List: one row per distinct task/occurrence,
never grouped by owner+deadline -- the team needs to know exactly what to do,
who must do it and by when, without cross-referencing earlier pages. No
LLM-written text: every action's wording is a deterministic template over
structured fields.
"""

from __future__ import annotations

from datetime import date

from . import risk
from .dates import fmt_table_date

_E_STATUS_VERB = {
    "expired": "Renew {label} with the authority and update the tool entry.",
    "not obtained": "Obtain {label} and update the tool entry.",
    "not updated": "Update the tool entry for {label} (already in hand).",
}


def _area_note(item: dict) -> str:
    area = item.get("area")
    return f" ({area})" if area else ""


def _action_text(cat_key: str, item: dict) -> str:
    label = item.get("label") or "this item"
    if cat_key == "A":
        text = f"Update {label} on the Suraksha tool{_area_note(item)}."
    elif cat_key == "B":
        text = f"Approve {label} on the Suraksha tool{_area_note(item)}."
    elif cat_key == "C":
        text = f"Confirm renewal of {label} with the licensing authority and complete the tool entry."
    elif cat_key == "D":
        text = f"Approve the {label} update on the Suraksha tool."
    elif cat_key == "E":
        status_norm = (item.get("status") or "").strip().lower()
        template = _E_STATUS_VERB.get(status_norm, "Review and resolve {label}'s status.")
        text = template.format(label=label)
    else:
        text = f"Review {label}."

    conflicts = item.get("reconciliation_conflicts") or []
    if conflicts:
        text += f" -- NEEDS RECONCILIATION: {'; '.join(conflicts)}"
    elif item.get("date_missing_warning"):
        text += " (Overdue \u00b7 days unavailable)"
    return text


def _combined_cd_text(item: dict) -> str:
    label = item.get("label") or "this license"
    text = f"Confirm renewal of {label} with the licensing authority and approve the tool update."
    conflicts = item.get("reconciliation_conflicts") or []
    if conflicts:
        text += f" -- NEEDS RECONCILIATION: {'; '.join(conflicts)}"
    return text


def _responsible(cat_key: str, item: dict) -> str:
    """A/C/E are the owner's step (update the tool / confirm renewal / renew
    or obtain); B/D are the approver's step. Each single-category row names
    only the person actually responsible for *that* step -- never borrowed
    from the other role, and never silently defaulted when missing."""
    owner = item.get("owner") or None
    approver = item.get("approver") or None
    if cat_key in ("B", "D"):
        return approver or "Unassigned (approver not recorded)"
    return owner or "Unassigned (owner not recorded)"


def _deadline_label(due_date: date | None, is_overdue: bool, today: date) -> str:
    """Immediately for overdue/expired, Today for due today, By DD-Mon-YYYY
    for a future date, Not set only when genuinely unknown without overdue
    evidence. Machine-readable dates are kept in a separate field for API
    consumers -- see `deadline_date` below."""
    if is_overdue:
        return "Immediately"
    if due_date is None:
        return "Not set"
    if due_date == today:
        return "Today"
    return f"By {fmt_table_date(due_date)}"


def _priority(item: dict, today: date) -> str:
    if item.get("is_overdue"):
        return "Critical"
    return risk.action_priority([item], today)


def build_action_list(categories: list[dict], today: date) -> list[dict]:
    """`categories` is the executor's per-category result list: each entry has
    `key` ('A'..'E'), `derivable`, `items` (normalized rows). One action row
    per distinct occurrence; a license that is both Renewal Due (C) and
    Pending Approver Action (D) becomes a single combined row naming both
    steps, counted once."""
    by_key: dict[str, list[dict]] = {cat["key"]: cat["items"] for cat in categories if cat.get("derivable", True)}

    c_by_occurrence = {item["occurrence_key"]: item for item in by_key.get("C", [])}
    d_items = by_key.get("D", [])
    combined_keys = {item["occurrence_key"] for item in d_items if item["occurrence_key"] in c_by_occurrence}

    rows: list[dict] = []

    for key in ("A", "B", "C", "D", "E"):
        items = by_key.get(key, [])
        for item in items:
            if key == "C" and item["occurrence_key"] in combined_keys:
                continue  # folded into the combined C/D row below instead
            if key == "D" and item["occurrence_key"] in combined_keys:
                c_item = c_by_occurrence[item["occurrence_key"]]
                rows.append(
                    {
                        "action": _combined_cd_text(c_item),
                        "responsible": f"{c_item.get('owner') or 'Unassigned'} \u2192 {item.get('approver') or 'Unassigned'}",
                        "due_date": c_item.get("due_date"),
                        "is_overdue": bool(c_item.get("is_overdue") or item.get("is_overdue")),
                        "merged_item": c_item,
                        "occurrence_key": item["occurrence_key"],
                    }
                )
                continue

            rows.append(
                {
                    "action": _action_text(key, item),
                    "responsible": _responsible(key, item),
                    "due_date": item.get("due_date"),
                    "is_overdue": bool(item.get("is_overdue")),
                    "merged_item": item,
                    "occurrence_key": item["occurrence_key"],
                }
            )

    for row in rows:
        row["priority"] = _priority(row["merged_item"], today)

    priority_order = {"Critical": 0, "High": 1, "Medium": 2}
    rows.sort(key=lambda r: (priority_order.get(r["priority"], 9), r["due_date"] or date.max, r["occurrence_key"]))

    numbered = []
    for i, row in enumerate(rows, start=1):
        numbered.append(
            {
                "number": i,
                "action": row["action"],
                "responsible": row["responsible"],
                "deadline": _deadline_label(row["due_date"], row["is_overdue"], today),
                "deadline_date": row["due_date"].isoformat() if row["due_date"] else None,
                "priority": row["priority"],
                # Stable identity for this row, additive -- lets a later narrative overlay
                # (app/narrator.py) target a specific row's wording without guessing by
                # position or text-matching.
                "occurrence_key": row["occurrence_key"],
                # Additive -- lets report.py group rows into "N overdue" / "N due <date>"
                # callout buckets without re-deriving overdue status from the deadline label.
                "is_overdue": row["is_overdue"],
            }
        )
    return numbered


def unique_item_count(categories: list[dict]) -> int:
    """Distinct occurrences across all categories, by the executor's stable
    `occurrence_key` -- never a raw id alone (a licence and a statutory task
    could coincidentally share a numeric id) and never process-local object
    identity."""
    keys: set = set()
    for cat in categories:
        if not cat.get("derivable", True):
            continue
        for item in cat["items"]:
            keys.add(item["occurrence_key"])
    return len(keys)


def unique_overdue_count(categories: list[dict]) -> int:
    """Distinct overdue occurrences, deduped by `occurrence_key` -- a licence
    overdue in both C and D (e.g. renewal due *and* pending approval) counts
    once, same principle as `unique_item_count`. The one shared overdue
    calculation used everywhere (banner, JSON, HTML, PDF, dashboard) -- never
    a raw per-category sum, which double-counts cross-category overlaps."""
    keys: set = set()
    for cat in categories:
        if not cat.get("derivable", True):
            continue
        for item in cat["items"]:
            if item.get("is_overdue"):
                keys.add(item["occurrence_key"])
    return len(keys)
