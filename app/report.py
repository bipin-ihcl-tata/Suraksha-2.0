"""Assemble structured hotel facts and render Markdown from final display fields."""

from __future__ import annotations

from datetime import date

from . import actions, executor, risk, workbook_meta
from .dates import fmt_prose_date, fmt_short_date, fmt_table_date

CATEGORY_ORDER = ("A", "B", "C", "D", "E")
CATEGORY_NAMES = {
    "A": "Statutory Compliance – Not Updated on Tool",
    "B": "Statutory Compliance – Pending Approver Review",
    "C": "Licenses – Renewal Due / Work In Progress",
    "D": "Licenses – Pending Approver Action on Tool",
    "E": "Licenses Expired / Not Obtained / Not Updated",
}


def _at_a_glance_table(categories: list[dict]) -> str:
    lines = ["| Category | Count | Risk Level |", "|---|---|---|"]
    for cat in categories:
        name = CATEGORY_NAMES[cat["key"]]
        if not cat.get("derivable", True):
            lines.append(f"| {name} | Not available in this file | – |")
            continue
        count = cat["count"]
        r = cat["risk"] if count else "Clear"
        risk_cell = f"**{r}**" if r in ("High", "Medium") else r
        lines.append(f"| {name} | {count} | {risk_cell} |")
    return "\n".join(lines)


_NEAR_EXPIRY_WINDOW_DAYS = 14


def _nearest_upcoming_expiry(categories: list[dict]) -> tuple[int, int] | None:
    """(count, days) of the licenses nearest to expiry among not-yet-overdue
    C items, when any fall within the near-term window -- `None` otherwise."""
    cat_c = next((c for c in categories if c["key"] == "C" and c.get("derivable", True)), None)
    if not cat_c:
        return None
    upcoming_days = [i["days_remaining"] for i in cat_c["items"] if not i.get("is_overdue") and i.get("days_remaining") is not None]
    upcoming_days = [d for d in upcoming_days if d <= _NEAR_EXPIRY_WINDOW_DAYS]
    if not upcoming_days:
        return None
    nearest = min(upcoming_days)
    return sum(1 for d in upcoming_days if d == nearest), nearest


def _banner(categories: list[dict]) -> str:
    # One shared unique-overdue calculation, used everywhere (JSON, HTML, PDF, dashboard) --
    # never the raw per-category sum, which double-counts a license overdue in both C and D.
    unique = actions.unique_item_count(categories)
    overdue = actions.unique_overdue_count(categories)
    expired = sum(
        1 for cat in categories if cat["key"] == "E" and cat.get("derivable", True)
        for item in cat["items"] if item.get("status") == "Expired"
    )
    if unique == 0:
        return ZERO_ACTIONS_TEXT

    total_line = f"{unique} items require action." if unique != 1 else "1 item requires action."
    if expired:
        urgent = f" {expired} license{'s have' if expired != 1 else ' has'} already expired."
    elif overdue:
        urgent = f" {overdue} {'are' if overdue != 1 else 'is'} already overdue."
    else:
        urgent = f" None of the {unique} item{'s are' if unique != 1 else ' is'} overdue yet."

    nearest = _nearest_upcoming_expiry(categories)
    if nearest:
        count, days = nearest
        urgent += f" {count} license{'s' if count != 1 else ''} expire{'s' if count == 1 else ''} within {days} day{'s' if days != 1 else ''}."
    return total_line + urgent


def _glance_callouts(action_list: list[dict], today: date) -> list[dict]:
    """Deterministic urgency buckets for the At a Glance callouts: one bucket
    for everything already overdue (across every category, combined), then
    one bucket per distinct remaining due date -- counts and labels straight
    off the already-deduped action list (one row per occurrence), never a
    re-derivation that could drift from it. A narrative `description` line
    may be overlaid per bucket later (app/narrator.py); `label` and `count`
    are never touched by that overlay."""
    if not action_list:
        return []

    overdue = [r for r in action_list if r["is_overdue"]]
    buckets = []
    if overdue:
        buckets.append({"label": f"{len(overdue)} overdue", "count": len(overdue), "kind": "overdue", "description": None})

    by_date: dict[str | None, list[dict]] = {}
    for row in action_list:
        if row["is_overdue"]:
            continue
        by_date.setdefault(row["deadline_date"], []).append(row)

    for due_iso, rows in sorted(by_date.items(), key=lambda kv: (kv[0] is None, kv[0] or "")):
        if due_iso is None:
            label = f"{len(rows)} due date not set"
        else:
            due = date.fromisoformat(due_iso)
            label = f"{len(rows)} due today" if due == today else f"{len(rows)} due {fmt_short_date(due)}"
        buckets.append({"label": label, "count": len(rows), "kind": "due", "description": None})

    return buckets


def _cell(value) -> str:
    """Keep multi-line workbook text and literal pipes inside a Markdown cell."""
    return " ".join(str(value if value not in (None, "") else "—").splitlines()).replace("|", r"\|")


def _detail_rows(cat_key: str, items: list[dict]) -> str:
    is_license = cat_key in ("C", "D", "E")
    headings = ["Area", "License" if is_license else "Task", "Legislation", "Due Date",
                "Overdue By", "Penalty", "Owner", "Approver"]
    if is_license:
        headings.append("Tool Status")
    lines = ["| " + " | ".join(headings) + " |", "|" + "---|" * len(headings)]
    for item in items:
        days = item.get("overdue_days")
        overdue = f"{days} day{'s' if days != 1 else ''}" if days is not None else None
        if item.get("date_missing_warning"):
            overdue = "unavailable"
        due = item.get("due_date")
        cells = [item.get("area"), item.get("label"), item.get("legislation"),
                 fmt_table_date(date.fromisoformat(due)) if due else None,
                 overdue, item.get("penalty_type"), item.get("owner"), item.get("approver")]
        if is_license:
            cells.append(item.get("tool_update_status"))
        lines.append("| " + " | ".join(map(_cell, cells)) + " |")
    return "\n".join(lines)


def _approval_ageing_note(items: list[dict]) -> str | None:
    known = [i["approval_wait_days"] for i in items if i.get("approval_wait_days") is not None]
    unknown_count = sum(1 for i in items if i.get("approval_wait_days") is None)
    if not known and not unknown_count:
        return None
    parts = []
    if known:
        parts.append(f"oldest pending approval is {max(known)} day{'s' if max(known) != 1 else ''} since the owner last updated it")
    if unknown_count:
        parts.append(f"{unknown_count} item(s) have no usable owner-update timestamp")
    return (
        "_Note: " + "; ".join(parts) + " (based on 'Owner Updated On'; this does not yet drive risk or priority, "
        "pending confirmation it reflects the approval submission date)._"
    )


def _detail_section(cat_key: str, items: list[dict], observation: str | None) -> str:
    name = CATEGORY_NAMES[cat_key]
    parts = [f"### {name} ({len(items)})"]

    if observation:
        parts.append(observation)

    overdue_items = [i for i in items if i.get("is_overdue")]
    pending_items = [i for i in items if not i.get("is_overdue")]

    if overdue_items:
        parts.append(f"**Overdue ({len(overdue_items)})**\n\n{_detail_rows(cat_key, overdue_items)}")

    if pending_items:
        parts.append(f"**Due / Upcoming ({len(pending_items)})**\n\n{_detail_rows(cat_key, pending_items)}")

    if cat_key in ("B", "D"):
        note = _approval_ageing_note(items)
        if note:
            parts.append(note)

    return "\n\n".join(parts)


ZERO_ACTIONS_TEXT = "No outstanding actions were identified in the available categories."


def _action_list_table(action_list: list[dict]) -> str:
    if not action_list:
        return f"_{ZERO_ACTIONS_TEXT}_"
    lines = ["| # | Action | Responsible | Deadline | Priority |", "|---|---|---|---|---|"]
    for a in action_list:
        priority = f"**{a['priority']}**" if a["priority"] in ("Critical", "High") else a["priority"]
        lines.append(f"| {a['number']} | {_cell(a['action'])} | {_cell(a['responsible'])} | {a['deadline']} | {priority} |")
    return "\n".join(lines)


def build_markdown(summary: dict) -> str:
    """Render the same final display fields used by the HTML and JSON responses."""
    name, code = summary["hotel_name"], summary["hotel_code"]
    header = f"## At a Glance — {name} ({code})" if code else f"## At a Glance — {name}"
    parts = [header, "", _at_a_glance_table(summary["categories"]), "", summary["banner"], ""]
    for bucket in summary["glance_callouts"]:
        detail = bucket.get("description")
        parts.append(f"- **{bucket['label']}**" + (f" — {detail}" if detail else ""))
    for warning in summary["warnings"]:
        parts.append(f"- {warning}")
    for issue in summary.get("validation", {}).get("rejected_fields", []):
        scope = ""
        if "action_number" in issue:
            scope = f"Action #{issue['action_number']} · "
        elif "category" in issue:
            scope = f"Section {issue['category']} · "
        elif "callout" in issue:
            scope = summary["glance_callouts"][issue["callout"] - 1]["label"] + " · "
        parts.append(f"- {scope}{issue['field'].replace('_', ' ')} · {issue['reason']}")
    for cat in summary["categories"]:
        if cat["derivable"] and cat["items"]:
            note = summary.get("category_notes", {}).get(cat["key"])
            parts.extend(["", _detail_section(cat["key"], cat["items"], note)])
    parts.extend(["", "### Consolidated Action List", _action_list_table(summary["action_list"])])
    return "\n".join(parts)


def _intro_text(city: str, name: str, code: str, source_report_date: date | None, calculation_date: date, has_actions: bool) -> str:
    """Never substitutes the SharePoint file-modification date for a missing
    source report date -- falls back to an explicit "Summary as of" wording
    instead."""
    location = f"{city} \u2013 {name}" if city else name
    if source_report_date:
        date_clause = f"based on the Group Delayed Summary Report dated {fmt_prose_date(source_report_date)}"
    else:
        date_clause = f"summary as of {fmt_prose_date(calculation_date)}"
    text = f"Please find below the Project Suraksha status summary for **{location} (Hotel Code: {code})**, {date_clause}."
    if source_report_date and source_report_date != calculation_date:
        text += f" (Calculated as of {fmt_prose_date(calculation_date)}.)"
    if has_actions:
        text += " This requires your immediate attention and follow-up with the respective owners and approvers."
    return text


def assemble(property_string: str, today: date, executor_result: dict, data: dict | None = None,
             *, render_markdown: bool = True) -> dict:
    """`executor_result` is `executor.run_plan`'s output: `{key -> {derivable, note, items}}`
    for A-E. Builds the full `SummaryResponse`-shaped dict. `data` is the extracted
    workbook (optional, additive) -- used only to look up the workbook's own
    "Generated on" report date via `workbook_meta`."""
    categories = [
        {
            "key": key,
            "derivable": executor_result[key]["derivable"],
            "note": executor_result[key].get("note"),
            "items": executor_result[key]["items"],
        }
        for key in CATEGORY_ORDER
    ]

    action_list = actions.build_action_list(categories, today)

    categories_out = []
    for cat in categories:
        risk_level = risk.category_risk(cat["items"], cat["derivable"]) if cat["derivable"] else "–"
        categories_out.append(
            {
                "key": cat["key"],
                "name": CATEGORY_NAMES[cat["key"]],
                "count": len(cat["items"]) if cat["derivable"] else 0,
                "risk": risk_level,
                "items": [_item_out(i) for i in cat["items"]],
                "derivable": cat["derivable"],
                "note": cat["note"],
            }
        )

    warnings = [f"{CATEGORY_NAMES[c['key']]}: {c['note']}" for c in categories if not c["derivable"] and c["note"]]

    conflicted = [i for c in categories for i in c["items"] if i.get("reconciliation_conflicts")]
    if conflicted:
        warnings.append(
            f"{len(conflicted)} item(s) need reconciliation review before this report should be treated as final "
            f"(conflicting data merged under one occurrence): "
            + "; ".join(f"{i.get('label') or i.get('instance_id')} ({', '.join(i['reconciliation_conflicts'])})" for i in conflicted[:5])
        )

    missing_dates = [i for c in categories for i in c["items"] if i.get("date_missing_warning")]
    if missing_dates:
        warnings.append(f"{len(missing_dates)} overdue item(s) have no usable due date on file (shown as days unavailable).")

    contradictions = [i for c in categories for i in c["items"] if i.get("date_contradiction")]
    if contradictions:
        warnings.append(
            f"{len(contradictions)} item(s) are marked overdue by their source sheet but carry a due date still in "
            f"the future -- flagged for review rather than shown with a misleading countdown."
        )

    sentback = executor_result.get("_sentback") or []
    if sentback:
        names = ", ".join(sorted({i.get("label") for i in sentback if i.get("label")})[:5])
        warnings.append(
            f"{len(sentback)} license(s) sent back by the approver to the owner "
            f"(excluded from categories above to avoid double-counting with C): {names}"
        )

    city, hotel_name, hotel_code = executor.parse_property(property_string)
    source_report_date = workbook_meta.source_report_date(data) if data is not None else None
    source_period = workbook_meta.source_period(data) if data is not None else None
    unique = actions.unique_item_count(categories)

    summary = {
        "property": property_string,
        "as_of": today.isoformat(),
        "categories": categories_out,
        "action_list": action_list,
        "banner": _banner(categories),
        "glance_callouts": _glance_callouts(action_list, today),
        "unique_item_count": unique,
        "warnings": warnings,
        "needs_review": bool(conflicted),
        # The one shared unique-overdue calculation, used everywhere (banner, dashboard,
        # JSON) -- never the raw per-category sum, which double-counts a license overdue
        # in more than one category at once.
        "overdue_count": actions.unique_overdue_count(categories),
        "approval_ageing": _approval_ageing_summary(categories),
        "city": city,
        "hotel_name": hotel_name,
        "hotel_code": hotel_code,
        "calculation_date": today.isoformat(),
        "source_report_date": source_report_date.isoformat() if source_report_date else None,
        "source_period": source_period,
        "intro_text": _intro_text(city, hotel_name, hotel_code, source_report_date, today, unique > 0),
    }
    if render_markdown:
        summary["markdown_report"] = build_markdown(summary)
    return summary


def _approval_ageing_summary(categories: list[dict]) -> dict:
    """Oldest known 'days since owner update' + unknown count for B/D, for the
    dashboard -- informational only."""
    summary: dict = {}
    for cat in categories:
        if cat["key"] not in ("B", "D") or not cat.get("derivable", True) or not cat["items"]:
            continue
        known = [i["approval_wait_days"] for i in cat["items"] if i.get("approval_wait_days") is not None]
        unknown_count = sum(1 for i in cat["items"] if i.get("approval_wait_days") is None)
        summary[cat["key"]] = {"oldest_days": max(known) if known else None, "unknown_count": unknown_count}
    return summary


def _item_out(item: dict) -> dict:
    out = dict(item)
    for key in ("due_date", "application_date", "owner_updated_on"):
        if isinstance(out.get(key), date):
            out[key] = out[key].isoformat()
    return out
