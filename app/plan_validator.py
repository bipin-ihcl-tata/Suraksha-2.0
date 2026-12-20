"""Checks a `Plan` against the real workbook data before it's trusted for
summaries — a dry run, not just schema validation."""

from __future__ import annotations

from dataclasses import dataclass, field

from . import executor
from .config import get_settings
from .plan_schema import Plan

_REQUIRED_FIELDS_BASE = ("property", "status", "due_date", "owner", "approver", "instance_id")


@dataclass
class ValidationResult:
    status: str  # "ok" | "needs_review" | "failed"
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _roles_in_use(plan: Plan) -> set[str]:
    roles: set[str] = set()
    for rule in plan.categories.values():
        if rule.derivable:
            roles.update(rule.sheets)
    return roles


def _check_sheets_and_columns(plan: Plan, data: dict, errors: list[str]) -> None:
    for role in _roles_in_use(plan):
        sheet_name = plan.sheets.get(role)
        if not sheet_name:
            errors.append(f"Category references role '{role}' with no sheet mapped in plan.sheets.")
            continue
        sheet = data.get(sheet_name)
        if sheet is None:
            errors.append(f"Plan sheet '{sheet_name}' (role '{role}') does not exist in the workbook.")
            continue
        header_row = plan.header_rows.get(sheet_name)
        if header_row is not None and header_row != sheet.get("header_row"):
            errors.append(
                f"Plan header_rows['{sheet_name}']={header_row} does not match the detected "
                f"header row {sheet.get('header_row')}."
            )
        columns = plan.columns.get(role, {})
        for canonical_field, column_name in columns.items():
            if column_name not in sheet["headers"]:
                errors.append(f"Plan column '{column_name}' (role '{role}', field '{canonical_field}') not found in sheet '{sheet_name}'.")


def _check_required_fields(plan: Plan, errors: list[str]) -> None:
    needs_approval_status = any(
        rule.derivable and rule.filter is not None and _filter_uses_field(rule.filter, "approval_status")
        for rule in plan.categories.values()
    )
    for role, columns in plan.columns.items():
        if role not in _roles_in_use(plan):
            continue
        required = list(_REQUIRED_FIELDS_BASE)
        if role == "license" and needs_approval_status:
            required.append("approval_status")
        missing = [f for f in required if f not in columns]
        if missing:
            errors.append(f"Role '{role}' is missing required canonical field(s): {missing}.")


def _filter_uses_field(f, field_name: str) -> bool:
    if f.field == field_name:
        return True
    return any(_filter_uses_field(sub, field_name) for sub in (f.of or []))


def _filter_values(f) -> list[str]:
    values = list(f.values or [])
    if f.value:
        values.append(f.value)
    for sub in (f.of or []):
        values.extend(_filter_values(sub))
    return values


def _check_filter_values_exist(plan: Plan, data: dict, warnings: list[str]) -> None:
    for key, rule in plan.categories.items():
        if not rule.derivable or rule.filter is None:
            continue
        field_name = rule.filter.field
        if field_name is None:
            continue
        seen = set()
        for role in rule.sheets:
            for row in executor.normalize_role(data, plan, role):
                v = row.get(field_name)
                if v not in (None, ""):
                    seen.add(executor.norm(v))
        for expected in _filter_values(rule.filter):
            if executor.norm(expected) not in seen:
                warnings.append(f"Category {key}: filter value '{expected}' for field '{field_name}' never occurs in the data.")


def _check_dedupe_safety(plan: Plan, warnings: list[str]) -> None:
    """`instance_id` can legitimately repeat across reporting periods for a
    recurring task; a plan that configures `dedupe_by="instance_id"` would,
    taken at face value, silently collapse distinct periods together. The
    executor already never actually does this (it transparently substitutes
    `occurrence_id`, falling back to a safe composite match), but such a plan
    still needs correcting at the source rather than being silently
    tolerated forever -- flagged for review, not a hard failure, since it's
    already safely mitigated."""
    for key, rule in plan.categories.items():
        if rule.derivable and rule.dedupe_by == "instance_id":
            warnings.append(
                f"Category {key}: dedupe_by is 'instance_id', which can repeat across reporting periods for a "
                f"recurring task -- the executor safely substitutes 'occurrence_id' instead, but this plan should "
                f"be corrected to use 'occurrence_id' (or no dedupe_by, for the safe composite fallback) directly."
            )


def _check_cross_references(plan: Plan, data: dict, warnings: list[str]) -> None:
    if "license_pending_approver" in plan.sheets and "D" in plan.categories and plan.categories["D"].derivable:
        d_ids = {r.get("instance_id") for r in _run_category_rows(plan, data, "D") if r.get("instance_id")}
        approver_ids = {r.get("instance_id") for r in executor.normalize_role(data, plan, "license_pending_approver") if r.get("instance_id")}
        if approver_ids and d_ids != approver_ids:
            warnings.append(
                f"Category D instance ids ({len(d_ids)}) do not match 'license_pending_approver' "
                f"sheet ids ({len(approver_ids)}) — cross-check mismatch."
            )

    if "license_pending_owner" in plan.sheets and "E" in plan.categories and plan.categories["E"].derivable:
        owner_ids = {r.get("instance_id") for r in executor.normalize_role(data, plan, "license_pending_owner") if r.get("instance_id")}
        e_ids = {r.get("instance_id") for r in _run_category_rows(plan, data, "E") if r.get("instance_id")}
        if owner_ids and not owner_ids <= e_ids:
            warnings.append(
                f"'license_pending_owner' sheet ids ({len(owner_ids)}) are not all contained in "
                f"category E's ids ({len(e_ids)}) — cross-check mismatch."
            )


def _run_category_rows(plan: Plan, data: dict, key: str) -> list[dict]:
    rule = plan.categories[key]
    rows: list[dict] = []
    for role in rule.sheets:
        rows.extend(executor.normalize_role(data, plan, role))
    if rule.filter is not None:
        rows = [r for r in rows if executor.match_filter(rule.filter, r)]
    return rows


def _dry_run(plan: Plan, data: dict, errors: list[str]) -> None:
    for key, rule in plan.categories.items():
        if not rule.derivable:
            continue
        try:
            rows = _run_category_rows(plan, data, key)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if not rows and rule.filter is not None:
            field_name = rule.filter.field
            values_exist = any(
                executor.norm(v) in {
                    executor.norm(r.get(field_name)) for role in rule.sheets
                    for r in executor.normalize_role(data, plan, role) if r.get(field_name) not in (None, "")
                }
                for v in _filter_values(rule.filter)
            ) if field_name else False
            if values_exist:
                errors.append(f"Category {key}: filter matched zero rows portfolio-wide even though its filter values exist in the data.")


def validate(plan: Plan, data: dict) -> ValidationResult:
    errors: list[str] = []
    warnings: list[str] = []

    _check_sheets_and_columns(plan, data, errors)
    if errors:
        return ValidationResult(status="failed", errors=errors, warnings=warnings)

    _check_required_fields(plan, errors)
    if errors:
        return ValidationResult(status="failed", errors=errors, warnings=warnings)

    _check_filter_values_exist(plan, data, warnings)
    _check_dedupe_safety(plan, warnings)
    _check_cross_references(plan, data, warnings)
    _dry_run(plan, data, errors)

    if errors:
        return ValidationResult(status="failed", errors=errors, warnings=warnings)

    settings = get_settings()
    if plan.confidence < settings.plan_confidence_min:
        warnings.append(f"Plan confidence {plan.confidence:.2f} is below the minimum {settings.plan_confidence_min:.2f}.")

    if warnings:
        return ValidationResult(status="needs_review", errors=errors, warnings=warnings)
    return ValidationResult(status="ok", errors=errors, warnings=warnings)
