"""Builds the Consolidated Action List: one row per distinct task/occurrence,
never grouped by owner+deadline -- the team needs to know exactly what to do,
who must do it and by when, without cross-referencing earlier pages. Wording starts from
structured fields and may later receive a reviewed narrative edit.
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
        if label.casefold().startswith("obtain "):
            label = label[7:].strip()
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


def build_action_list(categories: list[dict], today: date) -> list[dict]:
    """One action per occurrence. Keep the category rows intact for detail tables."""
    groups: dict[str, list[tuple[str, dict]]] = {}
    for cat in categories:
        if cat.get("derivable", True):
            for item in cat["items"]:
                groups.setdefault(item["occurrence_key"], []).append((cat["key"], item))

    rows = []
    for occurrence, entries in groups.items():
        # Owner steps precede sign-off even when D is listed before E.
        entries.sort(key=lambda pair: pair[0] in ("B", "D"))
        items = [item for _, item in entries]
        has_owner_step = any(key in ("A", "C", "E") for key, _ in entries)
        steps = []
        people = []
        for key, item in entries:
            if key in ("B", "D") and has_owner_step:
                steps.append("Approve the tool update.")
            else:
                steps.append(_action_text(key, item))
            people.append(_responsible(key, item))

        rows.append({
            "occurrence_key": occurrence,
            "action": " ".join(dict.fromkeys(steps)),
            "responsible": " → ".join(dict.fromkeys(people)),
            "due_date": min((i["due_date"] for i in items if i.get("due_date")), default=None),
            "is_overdue": any(i.get("is_overdue") for i in items),
            "priority": risk.action_priority(items, today),
        })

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
