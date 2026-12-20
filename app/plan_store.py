"""Persists plans by layout fingerprint. JSON-on-disk by default; the
`get`/`save`/`approve` interface is the only thing callers depend on, so the
backend can move to blob storage later without touching callers. App Service
local disk can be ephemeral — plan to move `PLAN_STORE_DIR` to a mounted/blob
path in production.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from . import plan_validator
from .config import get_settings
from .plan_schema import SCHEMA_VERSION, Plan

logger = logging.getLogger("suraksha.plan_store")

Source = Literal["llm", "default", "manual"]


class PlanRejected(Exception):
    """Raised when a plan needs human review before it can be used."""

    def __init__(self, plan: Plan, validation: plan_validator.ValidationResult):
        self.plan = plan
        self.validation = validation
        super().__init__(f"Plan {plan.fingerprint} needs review: {validation.errors or validation.warnings}")


class PlanUnavailable(Exception):
    """Raised when no usable plan exists and the planner LLM can't produce one."""


@dataclass
class StoredPlan:
    plan: dict
    validation_status: str
    created_at: str
    approved: bool
    source: Source


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(fingerprint: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(fingerprint, threading.Lock())


def _store_dir() -> Path:
    path = Path(get_settings().plan_store_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _path_for(fingerprint: str) -> Path:
    return _store_dir() / f"{fingerprint}.json"


def get(fingerprint: str) -> StoredPlan | None:
    path = _path_for(fingerprint)
    if not path.exists():
        return None
    return StoredPlan(**json.loads(path.read_text(encoding="utf-8")))


def save(stored: StoredPlan) -> None:
    fingerprint = stored.plan["fingerprint"]
    _path_for(fingerprint).write_text(json.dumps(asdict(stored), indent=2), encoding="utf-8")


def approve(fingerprint: str) -> StoredPlan:
    stored = get(fingerprint)
    if stored is None:
        raise LookupError(f"No stored plan for fingerprint {fingerprint}.")
    stored.approved = True
    stored.validation_status = "ok"
    save(stored)
    return stored


def _default_plan_if_matches(fingerprint: str) -> Plan | None:
    default_path = Path(__file__).resolve().parent / "default_plan.json"
    if not default_path.exists():
        return None
    data = json.loads(default_path.read_text(encoding="utf-8"))
    if data.get("fingerprint") != fingerprint:
        return None
    return Plan.model_validate(data)


def get_or_create(fingerprint: str, data: dict, build_profile) -> Plan:
    """Resolve a usable plan for this workbook's layout: a previously-approved
    stored plan, else the built-in default (if it matches and validates), else
    a new planner LLM call. Raises `PlanRejected` (-> HTTP 422) or
    `PlanUnavailable` (-> HTTP 503) rather than ever guessing.

    `build_profile` is a zero-arg callable that produces the full (expensive)
    profiler output, invoked only on the cold path where the planner LLM must
    actually run -- every other path (cache hit, default plan match) never
    pays for per-column sampling/stats, since only `fingerprint` is needed to
    look those up."""
    with _lock_for(fingerprint):
        stored = get(fingerprint)
        if stored is not None and stored.approved and stored.plan.get("schema_version") == SCHEMA_VERSION:
            logger.info("plan cache hit: fingerprint=%s source=%s", fingerprint, stored.source)
            return Plan.model_validate(stored.plan)
        if stored is not None and stored.approved:
            # A previously-approved plan from an older schema (e.g. one written
            # before `occurrence_id` existed) is stale, not wrong -- it just can't
            # carry fields it didn't know about. Never silently keep using it;
            # fall through to re-derive (default plan, then planner) against the
            # current schema so new fields get populated where the data supports them.
            logger.info(
                "stored plan is schema_version=%s, current=%s: revalidating rather than reusing: fingerprint=%s",
                stored.plan.get("schema_version"), SCHEMA_VERSION, fingerprint,
            )
            stored = None

        default_plan = _default_plan_if_matches(fingerprint)
        if default_plan is not None:
            validation = plan_validator.validate(default_plan, data)
            logger.info("default plan validation: fingerprint=%s status=%s", fingerprint, validation.status)
            if validation.status == "ok":
                save(
                    StoredPlan(
                        plan=default_plan.model_dump(),
                        validation_status="ok",
                        created_at=_now(),
                        approved=True,
                        source="default",
                    )
                )
                return default_plan

        from . import planner  # imported lazily: avoids importing the Azure SDK when unused

        logger.info("new workbook layout, calling planner LLM: fingerprint=%s", fingerprint)
        try:
            new_plan = planner.generate_plan(build_profile())
        except Exception as exc:
            logger.warning("planner LLM failed: fingerprint=%s error=%s", fingerprint, exc)
            if stored is not None:
                raise PlanRejected(Plan.model_validate(stored.plan), plan_validator.validate(Plan.model_validate(stored.plan), data)) from exc
            raise PlanUnavailable(
                f"No approved plan exists for this workbook layout and the planner LLM is unavailable: {exc}"
            ) from exc

        validation = plan_validator.validate(new_plan, data)
        settings = get_settings()
        auto_accept = validation.status == "ok" and new_plan.confidence >= settings.plan_confidence_min
        logger.info(
            "planner produced a plan: fingerprint=%s validation=%s confidence=%.2f auto_accept=%s",
            fingerprint, validation.status, new_plan.confidence, auto_accept,
        )

        save(
            StoredPlan(
                plan=new_plan.model_dump(),
                validation_status=validation.status,
                created_at=_now(),
                approved=auto_accept,
                source="llm",
            )
        )

        if not auto_accept:
            raise PlanRejected(new_plan, validation)
        return new_plan


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
