"""Per-file-version reconciliation.

Even when the `Plan` mapping itself is already approved and cached by layout
fingerprint, a *new file version* can still introduce a problem the plan
never saw: a per-unit mismatch between a category and the sheet meant to
cross-check it, or units present in the location roster but absent from
every compliance/license sheet. This module runs those checks once per file
version (not per property, not per request) and never lets a stale
"approved" flag skip a hard failure on fresh data.

Issues are structured (`Issue`), never human-readable strings a caller has to
parse: each one carries a `scope` ("central" -- dashboard/compliance-staff
only, may name other units -- or "hotel" -- may be shown on that unit's own
report, and must never name a different unit) and a `severity` ("block" --
that unit's report must not be published until resolved -- or "warn").
A central-scoped issue is *never* attached to any specific hotel's report.
New/unfamiliar status values are handled by `vocabulary_resolver.py`, not
here -- see `main.py` for how the two are combined per property.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from . import executor, plan_validator
from .cache import TTLCache
from .config import get_settings
from .plan_schema import Plan

_cache = TTLCache(ttl_seconds=get_settings().cache_ttl_seconds)

# A property string looks like "<City> - <Hotel Name>-<HotelCode>" wherever it
# appears (CLAUDE.md's documented format); used to pick it out of a reference
# sheet's layout generically, whatever that sheet's own column structure is.
# Requires the " - " city separator *and* a trailing numeric code, so a date
# range like "01-Sep-2026 till 01-Dec-2026" (which also ends in "-digits")
# can't be mistaken for one, e.g. on a brand/period dashboard sheet whose name
# also happens to contain "location".
_PROPERTY_SEGMENT_RE = re.compile(r".+ - .+-\d{3,6}$")


@dataclass
class Issue:
    scope: str  # "central" | "hotel"
    severity: str  # "block" | "warn"
    code: str
    message: str  # for scope="hotel", must never name a different unit
    affected_units: list[str] = field(default_factory=list)  # empty only for scope="central"


@dataclass
class ReconcileResult:
    status: str  # "ok" | "needs_review" | "failed" -- structural (plan_validator) only
    errors: list[str] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status != "failed"

    def central_issues(self) -> list[Issue]:
        """Every issue, exactly as compliance staff should see it on the
        Command Centre -- including ones that also block a specific unit."""
        return self.issues

    def issues_for(self, property_string: str) -> list[Issue]:
        """Only issues scoped to this one hotel -- never a central-only issue,
        and never one naming or affecting a different unit."""
        return [i for i in self.issues if i.scope == "hotel" and property_string in i.affected_units]

    def blocking_reason_for(self, property_string: str) -> str | None:
        for issue in self.issues_for(property_string):
            if issue.severity == "block":
                return issue.message
        return None


def content_digest(data: dict) -> str:
    """Stable version key from actual cell content, for sources without a
    trustworthy version/lastModified field. A digest over row counts alone
    can't tell two versions with the same number of rows but a changed
    status or due date apart -- this hashes every header and cell value, per
    sheet, so any real content change produces a different key. Callers that
    have a real Graph version id should always prefer that; this is the
    fallback of last resort."""
    hasher = hashlib.sha256()
    for name in sorted(data.keys()):
        sheet = data[name]
        hasher.update(name.encode("utf-8"))
        hasher.update(b"\0")
        for header in sheet.get("headers", []):
            hasher.update(str(header).encode("utf-8"))
            hasher.update(b"\0")
        hasher.update(b"\x1e")  # separator between headers and rows
        for row in sheet.get("rows", []):
            for header in sheet.get("headers", []):
                hasher.update(str(row.get(header, "")).encode("utf-8"))
                hasher.update(b"\0")
            hasher.update(b"\x1f")  # separator between rows
        hasher.update(b"\x02")  # separator between sheets
    return hasher.hexdigest()


def reconcile_version(version_key: str, plan: Plan, data: dict) -> ReconcileResult:
    """Cached by (file version, plan fingerprint) so this only runs once per
    file version, regardless of how many properties/requests use it. `plan`
    should be the *effective* plan (vocabulary already merged in by
    `vocabulary_resolver.sync`), so cross-checks see the current approved
    mapping, not a stale one."""
    cache_key = f"{version_key}:{plan.fingerprint}"
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached
    result = _reconcile(plan, data)
    _cache.set(cache_key, result)
    return result


def _reconcile(plan: Plan, data: dict) -> ReconcileResult:
    # A file-wide structural failure (missing sheet/column, required field gone)
    # stops the whole file version -- this is not a per-unit concern.
    validation = plan_validator.validate(plan, data)
    if validation.status == "failed":
        return ReconcileResult(status="failed", errors=validation.errors)

    issues: list[Issue] = []
    for w in validation.warnings:
        issues.append(Issue(scope="central", severity="warn", code="plan_validation_warning", message=w))

    for prop, messages in _per_unit_cross_check(plan, data).items():
        for message in messages:
            issues.append(Issue(scope="hotel", severity="block", code="cross_check_mismatch", message=message, affected_units=[prop]))

    missing_properties = unexplained_missing_properties(data, plan)
    if missing_properties:
        issues.append(
            Issue(
                scope="central", severity="warn", code="roster_gap",
                message=(
                    f"{len(missing_properties)} unit(s) appear in the location roster but have zero rows in any "
                    f"compliance/license sheet -- not assumed clean, flagged for central review: {', '.join(missing_properties)}"
                ),
            )
        )

    status = "needs_review" if issues else "ok"
    return ReconcileResult(status=status, issues=issues)


def _group_ids_by_property(rows: list[dict]) -> dict[str, set]:
    grouped: dict[str, set] = {}
    for row in rows:
        instance_id = row.get("instance_id")
        prop = row.get("property")
        if instance_id not in (None, "") and prop:
            grouped.setdefault(prop, set()).add(instance_id)
    return grouped


def _per_unit_cross_check(plan: Plan, data: dict) -> dict[str, list[str]]:
    """Per-property id-set comparisons (not just a portfolio-wide total):
    D against 'license_pending_approver', and E's Not-Updated subset (not
    every E item) against 'license_pending_owner'. Skipped entirely -- never
    treated as an empty sheet -- when the optional check sheet isn't present
    in the plan at all. A mismatch here is an *unexplained approval
    mismatch* -- blocking for that specific unit."""
    warnings: dict[str, list[str]] = {}
    d_rule = plan.categories.get("D")
    e_rule = plan.categories.get("E")
    has_approver_check = "license_pending_approver" in plan.sheets and d_rule is not None and d_rule.derivable
    has_owner_check = "license_pending_owner" in plan.sheets and e_rule is not None and e_rule.derivable
    if not has_approver_check and not has_owner_check:
        return warnings

    d_by_prop: dict[str, set] = {}
    approver_by_prop: dict[str, set] = {}
    if has_approver_check:
        d_rows: list[dict] = []
        for role in d_rule.sheets:
            d_rows.extend(executor.normalize_role(data, plan, role))
        if d_rule.filter is not None:
            d_rows = [r for r in d_rows if executor.match_filter(d_rule.filter, r)]
        d_by_prop = _group_ids_by_property(d_rows)
        approver_by_prop = _group_ids_by_property(executor.normalize_role(data, plan, "license_pending_approver"))

    e_not_updated_by_prop: dict[str, set] = {}
    owner_by_prop: dict[str, set] = {}
    if has_owner_check:
        e_rows: list[dict] = []
        for role in e_rule.sheets:
            e_rows.extend(executor.normalize_role(data, plan, role))
        not_updated_norm = executor.norm("Not Updated")
        e_not_updated_rows = [r for r in e_rows if executor.norm(r.get("status")) == not_updated_norm]
        e_not_updated_by_prop = _group_ids_by_property(e_not_updated_rows)
        owner_by_prop = _group_ids_by_property(executor.normalize_role(data, plan, "license_pending_owner"))

    properties = executor.list_properties(data, plan)
    for prop in properties:
        prop_warnings: list[str] = []
        if has_approver_check:
            d_ids = d_by_prop.get(prop, set())
            approver_ids = approver_by_prop.get(prop, set())
            if d_ids != approver_ids:
                prop_warnings.append(
                    "This unit's pending-approver license count does not match the tool's own pending-approver "
                    "record for it -- needs reconciliation before this report can be finalized."
                )
        if has_owner_check:
            e_ids = e_not_updated_by_prop.get(prop, set())
            owner_ids = owner_by_prop.get(prop, set())
            if e_ids != owner_ids:
                prop_warnings.append(
                    "This unit's not-updated license count does not match the tool's own pending-owner record "
                    "for it -- needs reconciliation before this report can be finalized."
                )
        if prop_warnings:
            warnings[prop] = prop_warnings

    return warnings


def _location_roster(data: dict) -> set[str] | None:
    """Best-effort broader property roster from any sheet that looks like a
    location/reference list (matched generically by name, never a hardcoded
    column layout -- this export's own "Location Details" sheet turns out to
    hold Property buried inside a single slash-joined composite column, not
    its own header). Returns `None` (skip the check entirely) when no such
    sheet is found or nothing recognizable comes out of it -- this cross-check
    is only ever "where reliable", never a guess."""
    # A workbook can have more than one sheet with "location" in its name (e.g.
    # a drill-down view alongside the full master roster) -- take whichever
    # yields the largest set, since a smaller one is more likely a filtered
    # subset (only units with at least one event) rather than the full roster.
    best: set[str] | None = None
    for name, sheet in data.items():
        if "location" not in name.lower():
            continue
        found: set[str] = set()
        for row in sheet.get("raw_rows", []):
            for cell in row:
                if not isinstance(cell, str):
                    continue
                for segment in cell.split("/"):
                    segment = segment.strip()
                    if _PROPERTY_SEGMENT_RE.match(segment):
                        found.add(segment)
        if found and (best is None or len(found) > len(best)):
            best = found
    return best


def unexplained_missing_properties(data: dict, plan: Plan) -> list[str]:
    """Properties the location roster knows about but that have zero rows in
    every compliance/license sheet -- flagged for central review rather than
    silently treated as "no pending work" (a unit can easily be missing from
    an export because of a reporting gap, not because it's actually clean)."""
    roster = _location_roster(data)
    if roster is None:
        return []
    covered = set(executor.list_properties(data, plan))
    return sorted(roster - covered)
