"""Applies a validated `Plan` to extracted workbook data. Pure Python, no LLM
— deterministic, same input always gives the same output."""

from __future__ import annotations

from datetime import date

from . import dates, vocabulary_store
from .plan_schema import CATEGORY_KEYS, Filter, Plan

_APPROVAL_TOOL_STATUS = {
    "pending for approval": "Pending Approval on Tool",
    "approved": "Approved on Tool",
    "sentback": "Sent Back",
}


def norm(value) -> str:
    return vocabulary_store.normalize_value(value)


def _apply_value_map(role: str, field: str, value, value_maps: dict[str, dict[str, str]]):
    if value in (None, ""):
        return value
    # Resolved vocabulary is scoped to the sheet role. The original structural
    # plan may also supply a field-wide map before vocabulary resolution.
    field_map = value_maps.get(f"{role}:{field}", value_maps.get(field))
    if not field_map:
        return value
    target = norm(value)
    for raw, mapped in field_map.items():
        if norm(raw) == target:
            return mapped
    return value


def _normalize_row(role: str, row: dict, columns: dict[str, str], value_maps: dict, sheet_name: str) -> dict:
    canonical: dict = {"source_sheet": sheet_name, "role": role}
    for field, column in columns.items():
        value = row.get(column)
        if field in ("status", "approval_status"):
            value = _apply_value_map(role, field, value, value_maps)
        canonical[field] = value
    canonical["due_date"] = dates.parse_date(canonical.get("due_date"))
    canonical["application_date"] = dates.parse_date(canonical.get("application_date"))
    canonical["owner_updated_on"] = dates.parse_date(canonical.get("owner_updated_on"))
    return canonical


def normalize_role(data: dict, plan: Plan, role: str, property_string: str | None = None) -> list[dict]:
    """Normalize every row of `role`'s sheet to canonical field names. With
    `property_string=None`, returns rows for the whole portfolio (used by the
    plan validator's dry run); otherwise filtered to that property."""
    if role not in plan.sheets or role not in plan.columns:
        return []
    sheet_name = plan.sheets[role]
    sheet = data.get(sheet_name)
    if sheet is None:
        raise ValueError(f"Plan references sheet '{sheet_name}' (role '{role}') not found in the workbook.")
    columns = plan.columns[role]
    property_column = columns.get("property")
    rows = []
    for raw_row in sheet["rows"]:
        if property_string is not None and property_column and raw_row.get(property_column) != property_string:
            continue
        rows.append(_normalize_row(role, raw_row, columns, plan.value_maps, sheet_name))
    return rows


def match_filter(f: Filter, row: dict) -> bool:
    if f.op == "all_of":
        return all(match_filter(sub, row) for sub in (f.of or []))
    if f.op == "any_of":
        return any(match_filter(sub, row) for sub in (f.of or []))

    value = row.get(f.field)
    if f.op == "not_empty":
        return value not in (None, "")
    if value in (None, ""):
        return False
    norm_value = norm(value)
    if f.op == "equals":
        return norm_value == norm(f.value)
    if f.op == "contains":
        return norm(f.value) in norm_value
    if f.op == "in":
        return norm_value in {norm(v) for v in (f.values or [])}
    raise ValueError(f"Unsupported filter op: {f.op}")


def _is_overdue(row: dict, today: date) -> bool:
    due_date = row.get("due_date")
    if due_date is not None and due_date < today:
        return True
    if row.get("role") == "compliance_overdue" or row.get("_merged_overdue_evidence"):
        return True
    if row.get("role") == "license" and norm(row.get("status")) == norm("Expired"):
        return True
    return False


def _occurrence_key(row: dict) -> str:
    """One stable key per occurrence, carried through category counts, the
    banner, actions and the dashboard -- never process-local object identity.
    Scoped by record type (compliance vs licence) first, so a licence can
    never collapse together with a statutory task just because a raw id
    happens to match."""
    record_type = "license" if row.get("role") == "license" else "compliance"
    occurrence_id = row.get("occurrence_id")
    if occurrence_id not in (None, ""):
        return f"{record_type}:occ:{occurrence_id}"
    instance_id = row.get("instance_id")
    if instance_id not in (None, ""):
        return f"{record_type}:iid:{instance_id}:{row.get('due_date')}"
    parts = (row.get("title"), row.get("area"), row.get("due_date"), row.get("owner"))
    return f"{record_type}:anon:" + "|".join(str(p) for p in parts)


def _group_by_occurrence(rows: list[dict], primary_field: str) -> list[tuple[str, list[dict]]]:
    """Group rows into occurrence groups for reconciliation. `primary_field`
    is never trusted to be `instance_id` alone (see `run_plan`'s guard below):
    rows with a real occurrence id use that; rows missing it are matched only
    to a unique, compatible candidate via the composite (unit is already
    fixed per call, instance_id, task, department, due period) -- so two
    different tasks or departments can never collapse together just because
    they share an instance_id, and rows are never lumped together just
    because they all happen to lack an id. Returns `(matched_by, group)` in
    first-seen order."""
    buckets: dict[tuple, list[dict]] = {}
    matched_by: dict[tuple, str] = {}
    order: list[tuple] = []

    for row in rows:
        primary_value = row.get(primary_field)
        if primary_value not in (None, ""):
            key = ("primary", primary_value)
            kind = "primary"
        else:
            key = ("fallback", row.get("instance_id"), row.get("title"), row.get("area"), row.get("due_date"))
            kind = "fallback"
        if key not in buckets:
            buckets[key] = []
            matched_by[key] = kind
            order.append(key)
        buckets[key].append(row)

    return [(matched_by[key], buckets[key]) for key in order]


def _merge_occurrence_group(matched_by: str, group: list[dict]) -> dict:
    """Merge rows believed to be the same occurrence: combine overdue
    evidence with logical OR, fill missing fields from whichever row has
    them, and flag (never silently resolve) conflicting assignees, due
    dates or task descriptions."""
    merged = dict(group[0])
    conflicts: list[str] = []

    if len(group) > 1:
        if matched_by == "primary":
            due_dates = {r.get("due_date") for r in group if r.get("due_date") is not None}
            if len(due_dates) > 1:
                conflicts.append(f"same occurrence id but different due dates: {sorted(str(d) for d in due_dates)}")
            titles = {r.get("title") for r in group if r.get("title")}
            if len(titles) > 1:
                conflicts.append("same occurrence id but different task descriptions")

        for field in ("owner", "approver"):
            values = {r.get(field) for r in group if r.get(field) not in (None, "")}
            if len(values) > 1:
                conflicts.append(f"conflicting {field}: {sorted(values)}")

        for field in (
            "legislation", "area", "penalty", "due_date", "application_date",
            "title", "status", "approval_status", "owner", "approver",
            "instance_id", "occurrence_id",
        ):
            for r in group:
                value = r.get(field)
                if value not in (None, ""):
                    merged[field] = value
                    break

    merged["_merged_overdue_evidence"] = any(r.get("role") == "compliance_overdue" for r in group)
    merged["reconciliation_conflicts"] = conflicts
    merged["reconciliation_note"] = (
        "Matched by instance id + task + due date (no occurrence id present in this export) "
        "-- verify this is genuinely one occurrence."
        if matched_by == "fallback" and len(group) > 1
        else None
    )
    return merged


_AGEING_BANDS = ((3, "0-3"), (7, "4-7"), (15, "8-15"), (30, "16-30"))


def _approval_wait(owner_updated_on: date | None, today: date) -> tuple[int | None, str]:
    """Days since the owner last updated the record, for B/D only -- purely an
    informational display band. Never feeds risk or priority (SURAKSHA_V1_
    CLAUDE_CODE_PLAN.md §1.3). Unknown for a missing, invalid, or future
    timestamp -- never a guess."""
    if owner_updated_on is None or owner_updated_on > today:
        return None, "unknown"
    days = (today - owner_updated_on).days
    for limit, band in _AGEING_BANDS:
        if days <= limit:
            return days, band
    return days, "31+"


def _finalize_item(row: dict, today: date) -> dict:
    due_date = row.get("due_date")
    is_overdue = _is_overdue(row, today)
    # Only a real elapsed/remaining count when the date itself supports it --
    # never a clamped "0 days" standing in for a missing or contradictory date.
    overdue_days = (today - due_date).days if due_date and due_date < today else None
    date_missing_warning = is_overdue and due_date is None
    date_contradiction = is_overdue and due_date is not None and due_date >= today
    days_remaining = (due_date - today).days if due_date and due_date >= today and not date_contradiction else None
    tool_update_status = _APPROVAL_TOOL_STATUS.get(norm(row.get("approval_status"))) if row.get("approval_status") else None
    approval_wait_days, approval_wait_band = _approval_wait(row.get("owner_updated_on"), today)

    return {
        "label": row.get("title"),
        "area": row.get("area"),
        "legislation": row.get("legislation"),
        "status": row.get("status"),
        "approval_status": row.get("approval_status"),
        "application_date": row.get("application_date"),
        "due_date": due_date,
        "overdue_days": overdue_days,
        "days_remaining": days_remaining,
        "is_overdue": is_overdue,
        "date_missing_warning": date_missing_warning,
        "date_contradiction": date_contradiction,
        "owner": row.get("owner"),
        "approver": row.get("approver"),
        "penalty_type": row.get("penalty"),
        "tool_update_status": tool_update_status,
        "owner_updated_on": row.get("owner_updated_on"),
        "approval_wait_days": approval_wait_days,
        "approval_wait_band": approval_wait_band,
        "instance_id": row.get("instance_id"),
        "occurrence_id": row.get("occurrence_id"),
        "occurrence_key": _occurrence_key(row),
        "source_sheet": row.get("source_sheet"),
        "reconciliation_conflicts": row.get("reconciliation_conflicts", []),
        "reconciliation_note": row.get("reconciliation_note"),
    }


def _compute_categories(get_role_rows, plan: Plan, today: date) -> dict[str, dict]:
    """Shared per-category computation. `get_role_rows(role)` supplies that
    role's already-normalized, already-property-scoped rows -- the only thing
    that differs between a single property (`run_plan`, re-scans the sheet)
    and the whole portfolio (`run_plan_for_all_properties`, scans each sheet
    once and reuses a pre-grouped index per property)."""
    result: dict[str, dict] = {}
    role_cache: dict[str, list[dict]] = {}

    def rows_for_role(role: str) -> list[dict]:
        if role not in role_cache:
            role_cache[role] = get_role_rows(role)
        return role_cache[role]

    for key in CATEGORY_KEYS:
        rule = plan.categories.get(key)
        if rule is None or not rule.derivable:
            result[key] = {"derivable": False, "note": rule.reason if rule else "Not defined in plan.", "items": []}
            continue

        rows: list[dict] = []
        for role in rule.sheets:
            rows.extend(rows_for_role(role))

        if rule.filter is not None:
            rows = [r for r in rows if match_filter(rule.filter, r)]

        if rule.dedupe_by:
            # Python, not the plan, controls occurrence identity: raw `instance_id` is
            # never trusted as the sole grouping key, even if a plan (cached, migrated,
            # or freshly generated) asks for it -- it can legitimately repeat across
            # reporting periods for a recurring task, and grouping by it alone would
            # silently collapse genuinely distinct periods. `occurrence_id` is the only
            # field ever used as the primary grouping key; anything else configured
            # falls back to the safe composite match instead.
            primary_field = rule.dedupe_by if rule.dedupe_by != "instance_id" else "occurrence_id"
            groups = _group_by_occurrence(rows, primary_field)
            rows = [_merge_occurrence_group(matched_by, group) for matched_by, group in groups]

        items = [_finalize_item(r, today) for r in rows]
        result[key] = {"derivable": True, "note": None, "items": items}

    result["_sentback"] = _sentback_items(rows_for_role("license"), today) if "license" in plan.sheets else []
    return result


def run_plan(data: dict, plan: Plan, property_string: str, today: date) -> dict[str, dict]:
    return _compute_categories(lambda role: normalize_role(data, plan, role, property_string), plan, today)


def _group_role_rows_by_property(data: dict, plan: Plan, role: str) -> dict[str, list[dict]]:
    """Normalize every row of `role`'s sheet exactly once, grouped by property."""
    grouped: dict[str, list[dict]] = {}
    for row in normalize_role(data, plan, role):
        grouped.setdefault(row.get("property"), []).append(row)
    return grouped


def run_plan_for_all_properties(data: dict, plan: Plan, today: date) -> dict[str, dict[str, dict]]:
    """Same per-property result as calling `run_plan` once per property, but
    each role's sheet is normalized and grouped by property exactly once and
    reused for every unit, instead of re-scanning the whole sheet per unit.
    Used by the Command Centre dashboard, not the single-property routes."""
    role_groups: dict[str, dict[str, list[dict]]] = {}

    def get_role_group(role: str) -> dict[str, list[dict]]:
        if role not in role_groups:
            role_groups[role] = _group_role_rows_by_property(data, plan, role)
        return role_groups[role]

    results: dict[str, dict[str, dict]] = {}
    for prop in list_properties(data, plan):
        results[prop] = _compute_categories(lambda role, _prop=prop: get_role_group(role).get(_prop, []), plan, today)
    return results


def _sentback_items(license_rows: list[dict], today: date) -> list[dict]:
    return [_finalize_item(r, today) for r in license_rows if norm(r.get("approval_status")) == norm("SentBack")]


def _derivable_property_roles(plan: Plan) -> list[str]:
    roles: set[str] = set()
    for key, rule in plan.categories.items():
        if rule.derivable:
            roles.update(rule.sheets)
    return sorted(roles)


def list_properties(data: dict, plan: Plan) -> list[str]:
    props: set[str] = set()
    for role in _derivable_property_roles(plan):
        if role not in plan.sheets or role not in plan.columns:
            continue
        sheet_name = plan.sheets[role]
        property_column = plan.columns[role].get("property")
        sheet = data.get(sheet_name)
        if sheet is None or not property_column:
            continue
        for row in sheet["rows"]:
            p = row.get(property_column)
            if p:
                props.add(p)
    return sorted(props)


def parse_property(property_string: str) -> tuple[str, str, str]:
    """Split the final code once for both reporting and exact API lookup."""
    location, sep, code = property_string.rpartition("-")
    code = code.strip()
    if not sep or not code.isalnum():
        return "", property_string, ""
    if " - " not in location and location.endswith(" ") and code.isalpha():
        # A city and a one-word hotel name with no trailing code.
        return "", property_string, ""
    city, sep, name = location.partition(" - ")
    return (city.strip(), name.strip(), code) if sep else ("", location.strip(), code)


def resolve_property(data: dict, plan: Plan, code: str) -> list[str]:
    code = code.strip().casefold()
    if not code:
        return []
    return [p for p in list_properties(data, plan) if parse_property(p)[2].casefold() == code]
