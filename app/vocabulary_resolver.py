"""Orchestrates automatic LLM resolution of new/unfamiliar status values.

Runs once per file version (cached), batched across every newly-observed
value for the whole file (never once per hotel). A known layout with only
recognized values never calls the model at all. A genuinely new value is
resolved with compact, non-identifying evidence; the result is validated in
Python and persisted to the vocabulary store before any hotel report is
published. A value that can't be resolved (planner offline, or the evidence
is genuinely ambiguous) is marked unresolved and the specific units
containing it are reported so they can be blocked -- never a silent zero,
never an invented classification.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field

from . import executor, vocabulary_store as vstore
from .cache import TTLCache
from .config import get_settings
from .plan_schema import Plan

_STATUS_FIELDS = ("status", "approval_status")
_cache = TTLCache(ttl_seconds=get_settings().cache_ttl_seconds)
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(fingerprint: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(fingerprint, threading.Lock())


@dataclass
class UnresolvedValue:
    role: str
    field: str
    value: str
    affected_properties: list[str] = field(default_factory=list)


@dataclass
class VocabSyncResult:
    plan: Plan  # the effective plan, with the vocabulary merged in
    llm_called: bool = False
    planner_unavailable: bool = False
    newly_resolved: list[dict] = field(default_factory=list)
    unresolved: list[UnresolvedValue] = field(default_factory=list)
    revision: int = 1  # the vocabulary bundle revision this result reflects


def _roles_with_field(plan: Plan, field_name: str) -> list[str]:
    return [role for role, cols in plan.columns.items() if field_name in cols]


def _observed_values(data: dict, plan: Plan, role: str, field_name: str) -> dict[str, tuple[str, int]]:
    """normalize_value -> (original_label, count), scanning *every* row --
    never capped, so a value can't silently disappear just because a column
    has high cardinality or the value only appears in the last row."""
    counts: dict[str, tuple[str, int]] = {}
    for row in executor.normalize_role(data, plan, role):
        value = row.get(field_name)
        if value in (None, ""):
            continue
        norm = vstore.normalize_value(value)
        label, n = counts.get(norm, (str(value), 0))
        counts[norm] = (label, n + 1)
    return counts


def _evidence_digest(distribution: dict[str, tuple[str, int]]) -> str:
    parts = sorted(f"{k}:{v[1]}" for k, v in distribution.items())
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _build_evidence_for_value(
    data: dict, plan: Plan, role: str, field_name: str, norm_value: str, rows: list[dict]
) -> dict:
    """Compact, non-identifying evidence for one new value -- counts and
    cross-tab aggregates only, never raw IDs, free text or individual rows."""
    matching = [r for r in rows if vstore.normalize_value(r.get(field_name)) == norm_value]
    other_field = "approval_status" if field_name == "status" else "status"
    other_counts: dict[str, int] = {}
    application_date_present = 0
    for r in matching:
        other_value = r.get(other_field)
        if other_value not in (None, ""):
            other_counts[str(other_value)] = other_counts.get(str(other_value), 0) + 1
        if r.get("application_date") is not None:
            application_date_present += 1

    pending_approver_matches = 0
    if role == "license" and "license_pending_approver" in plan.sheets:
        approver_ids = {
            r.get("instance_id") for r in executor.normalize_role(data, plan, "license_pending_approver") if r.get("instance_id")
        }
        pending_approver_matches = sum(1 for r in matching if r.get("instance_id") in approver_ids)

    return {
        "rows": len(matching),
        f"{other_field}_counts": other_counts,
        "pending_approver_sheet_matches": pending_approver_matches,
        "application_date_present": application_date_present,
    }


def _affected_properties(rows: list[dict], field_name: str, norm_value: str) -> list[str]:
    return sorted(
        {r.get("property") for r in rows if vstore.normalize_value(r.get(field_name)) == norm_value and r.get("property")}
    )


def sync_version(version_key: str, plan: Plan, data: dict) -> VocabSyncResult:
    """Cached by (file version, plan fingerprint, vocabulary bundle revision),
    the same way `reconcile.reconcile_version` is -- so concurrent requests
    for the same file version never trigger duplicate logical planning
    requests, and a repeat request for a version already synced costs
    nothing. The revision is part of the key because the bundle is shared
    across every file version with this layout fingerprint: resolving a new
    value while processing *another* file version bumps the revision, and a
    cached result for *this* version keyed only by (version, fingerprint)
    would otherwise keep serving a now-outdated vocabulary forever. Synchronous;
    callers on the event loop must run this via a threadpool."""
    current_revision = vstore.get_or_bootstrap(plan).revision
    cache_key = f"{version_key}:{plan.fingerprint}:{current_revision}"
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached
    result = sync(plan, data)
    _cache.set(cache_key, result)
    return result


def sync(plan: Plan, data: dict) -> VocabSyncResult:
    """Detect new values against the approved vocabulary, resolve them (one
    batched planner call for the whole file, not per hotel), validate and
    persist only safe decisions, and return the effective plan plus anything
    still unresolved. Synchronous -- callers on the event loop must run this
    via a threadpool."""
    with _lock_for(plan.fingerprint):
        bundle = vstore.get_or_bootstrap(plan)

        to_resolve: list[dict] = []  # requests for the planner
        unresolved_out: list[UnresolvedValue] = []
        role_rows_cache: dict[str, list[dict]] = {}

        for field_name in _STATUS_FIELDS:
            for role in _roles_with_field(plan, field_name):
                if role not in role_rows_cache:
                    role_rows_cache[role] = executor.normalize_role(data, plan, role)
                rows = role_rows_cache[role]
                distribution = _observed_values(data, plan, role, field_name)
                digest = _evidence_digest(distribution)
                allowed_actions = {}
                for category, rule in plan.categories.items():
                    if rule.derivable and role in rule.sheets and rule.filter:
                        values = vstore.filter_values_by_field(rule.filter).get(field_name)
                        if values:
                            allowed_actions[category] = sorted(values)

                for norm, (label, count) in distribution.items():
                    existing = bundle.get(role, field_name, norm)
                    if existing is not None and existing["classification"] != vstore.UNRESOLVED:
                        # An old mapping can predate field/role checks. Recheck it
                        # against this export before allowing it to suppress a call.
                        if existing["classification"] != vstore.ACTION:
                            continue
                        request = {"role": role, "field": field_name, "observed_value": label}
                        if existing["source"] == "builtin":
                            # A filter value like "Not Updated" can be shared by
                            # different categories. Use this role's rules only.
                            if not allowed_actions or any(
                                executor.norm(existing["canonical_value"]) == executor.norm(v)
                                for values in allowed_actions.values() for v in values
                            ):
                                continue
                        elif _validate_proposal(plan, data, existing, request, rows)[0]:
                            continue
                    elif existing is not None and existing.get("last_seen_evidence_digest") == digest:
                        # Still unresolved, and nothing about the evidence changed since the
                        # last attempt -- reuse the pending result rather than re-asking.
                        unresolved_out.append(UnresolvedValue(role, field_name, label, _affected_properties(rows, field_name, norm)))
                        continue

                    evidence = _build_evidence_for_value(data, plan, role, field_name, norm, rows)
                    to_resolve.append(
                        {
                            "role": role,
                            "field": field_name,
                            "source_column": plan.columns[role][field_name],
                            "allowed_actions": allowed_actions,
                            "observed_value": label,
                            "normalized_value": norm,
                            "distribution": {v[0]: v[1] for v in distribution.values()},
                            "missing": sum(1 for r in rows if r.get(field_name) in (None, "")),
                            "evidence": evidence,
                            "digest": digest,
                        }
                    )

        if not to_resolve:
            return VocabSyncResult(plan=vstore.apply_to_plan(plan, bundle), unresolved=unresolved_out, revision=bundle.revision)

        from . import planner  # imported lazily: avoids importing the Azure SDK when unused

        try:
            proposals = planner.resolve_vocabulary(to_resolve)
        except Exception:
            # Planner offline or failed: preserve the approved plan as-is, mark every
            # newly-detected value unresolved (keeping its evidence digest so we don't
            # retry until something actually changes), isolate only the affected units.
            for req in to_resolve:
                bundle.put(
                    req["role"], req["field"], req["normalized_value"],
                    {
                        "original_label": req["observed_value"], "classification": vstore.UNRESOLVED,
                        "canonical_value": None, "category": None,
                        "evidence": "planner unavailable", "confidence": 0.0, "source": "llm",
                        "last_seen_evidence_digest": req["digest"],
                    },
                )
                unresolved_out.append(
                    UnresolvedValue(
                        req["role"], req["field"], req["observed_value"],
                        _affected_properties(role_rows_cache[req["role"]], req["field"], req["normalized_value"]),
                    )
                )
            bundle.revision += 1
            vstore.save(bundle)
            return VocabSyncResult(
                plan=vstore.apply_to_plan(plan, bundle), llm_called=True, planner_unavailable=True, unresolved=unresolved_out,
                revision=bundle.revision,
            )

        newly_resolved: list[dict] = []
        requests_by_key = {(r["role"], r["field"], r["normalized_value"]): r for r in to_resolve}
        for proposal in proposals:
            key = (proposal["role"], proposal["field"], vstore.normalize_value(proposal["observed_value"]))
            req = requests_by_key.get(key)
            if req is None:
                continue  # the model proposed something we never asked about -- ignore it, never trust it blindly

            ok, reason = _validate_proposal(plan, data, proposal, req, role_rows_cache[req["role"]])
            classification = proposal["classification"] if ok else vstore.UNRESOLVED
            entry = {
                "original_label": req["observed_value"],
                "classification": classification,
                "canonical_value": proposal.get("canonical_value") if ok else None,
                "category": proposal.get("category") if ok else None,
                "evidence": proposal.get("evidence", "") if ok else f"rejected by validation: {reason}",
                "confidence": proposal.get("confidence", 0.0),
                "source": "llm",
                "last_seen_evidence_digest": req["digest"],
            }
            bundle.put(req["role"], req["field"], key[2], entry)
            if ok and classification != vstore.UNRESOLVED:
                newly_resolved.append({**req, **entry})
            else:
                unresolved_out.append(
                    UnresolvedValue(req["role"], req["field"], req["observed_value"], _affected_properties(role_rows_cache[req["role"]], req["field"], key[2]))
                )

        # Anything requested but never addressed by the model at all stays unresolved too.
        addressed = {(p["role"], p["field"], vstore.normalize_value(p["observed_value"])) for p in proposals}
        for req in to_resolve:
            key = (req["role"], req["field"], req["normalized_value"])
            if key in addressed:
                continue
            bundle.put(
                req["role"], req["field"], key[2],
                {
                    "original_label": req["observed_value"], "classification": vstore.UNRESOLVED,
                    "canonical_value": None, "category": None, "evidence": "not addressed by the planner response",
                    "confidence": 0.0, "source": "llm", "last_seen_evidence_digest": req["digest"],
                },
            )
            unresolved_out.append(
                UnresolvedValue(req["role"], req["field"], req["observed_value"], _affected_properties(role_rows_cache[req["role"]], req["field"], key[2]))
            )

        bundle.revision += 1
        vstore.save(bundle)
        return VocabSyncResult(plan=vstore.apply_to_plan(plan, bundle), llm_called=True, newly_resolved=newly_resolved, unresolved=unresolved_out, revision=bundle.revision)


def _validate_proposal(
    plan: Plan, data: dict, proposal: dict, request: dict, rows: list[dict] | None = None
) -> tuple[bool, str]:
    """An action mapping must put the observed rows in the promised category."""
    classification = proposal.get("classification")
    if classification not in vstore.CLASSIFICATIONS:
        return False, f"unknown classification '{classification}'"
    if classification == vstore.ACTION:
        category = proposal.get("category")
        if category not in plan.categories or not plan.categories[category].derivable:
            return False, f"category '{category}' is not a derivable category in this plan"
        canonical_value = proposal.get("canonical_value")
        if not canonical_value:
            return False, "action classification requires a canonical_value"
        rule = plan.categories[category]
        role, field = request["role"], request["field"]
        if role not in rule.sheets or rule.filter is None:
            return False, f"category {category} does not filter the source role {role}"
        allowed = vstore.filter_values_by_field(rule.filter).get(field, set())
        if executor.norm(canonical_value) not in {executor.norm(value) for value in allowed}:
            return False, f"category {category} does not match {field} to {canonical_value}"
        if rows is None:
            rows = executor.normalize_role(data, plan, role)
        observed = vstore.normalize_value(request["observed_value"])
        affected = [r for r in rows if vstore.normalize_value(r.get(field)) == observed]
        if not affected or not all(executor.match_filter(rule.filter, {**r, field: canonical_value}) for r in affected):
            return False, f"mapping does not put all affected rows in category {category}"
    if proposal.get("confidence", 0) < 0.5:
        return False, "confidence below the minimum threshold for an automatic decision"
    return True, ""
