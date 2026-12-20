"""Pydantic models for the Plan — the contract between `planner.py` (LLM, run
once per new workbook layout) and `executor.py` (pure Python, run every
request).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = 3

CATEGORY_KEYS: tuple[str, ...] = ("A", "B", "C", "D", "E")

CANONICAL_FIELDS = (
    "property", "area", "title", "legislation", "due_date", "application_date",
    "status", "approval_status", "owner", "approver", "penalty", "instance_id",
    "occurrence_id", "owner_updated_on",
)
CanonicalField = Literal[
    "property", "area", "title", "legislation", "due_date", "application_date",
    "status", "approval_status", "owner", "approver", "penalty", "instance_id",
    "occurrence_id", "owner_updated_on",
]
"""`instance_id` identifies a recurring task/licence; the same `instance_id` can
legitimately repeat across periods (e.g. a monthly filing). `occurrence_id`
identifies one specific period's record of that task (maps to 'Compliance
Status Id' for compliance roles, when present) -- this is what category A's
Due/Overdue merge must dedupe by, never `instance_id` alone. `owner_updated_on`
is used only for the "days since owner update" ageing shown on B/D items --
whether it actually represents the approval *submission* time is an open
business question, so it must never drive risk or priority."""

ROLES = (
    "compliance_due", "compliance_overdue", "license",
    "license_pending_owner", "license_pending_approver",
)
Role = Literal[
    "compliance_due", "compliance_overdue", "license",
    "license_pending_owner", "license_pending_approver",
]

FilterOp = Literal["in", "equals", "not_empty", "contains", "all_of", "any_of"]


class Filter(BaseModel):
    """A single condition, or an `all_of`/`any_of` combinator over sub-filters."""

    model_config = ConfigDict(extra="forbid")

    op: FilterOp
    field: CanonicalField | None = None
    value: str | None = None
    values: list[str] | None = None
    of: list["Filter"] | None = None


class CategoryRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    derivable: bool
    reason: str | None = None
    sheets: list[Role] = Field(default_factory=list)
    filter: Filter | None = None
    dedupe_by: CanonicalField | None = None


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fingerprint: str
    schema_version: int = SCHEMA_VERSION
    sheets: dict[Role, str]
    header_rows: dict[str, int] = Field(default_factory=dict)
    columns: dict[Role, dict[CanonicalField, str]]
    value_maps: dict[str, dict[str, str]] = Field(default_factory=dict)
    categories: dict[str, CategoryRule]
    unmapped_values: list[str] = Field(default_factory=list)
    # Per canonical field (e.g. 'status', 'approval_status'): values that are known
    # and mean "no action needed" (e.g. 'Valid', 'Approved') -- distinct from a
    # category's own filter values (recognized *action* values) and from
    # `unmapped_values` (explicitly excluded). Anything observed in the data that's
    # in none of these three buckets is new and unexplained (SURAKSHA_V1_CLAUDE_
    # CODE_PLAN.md §2, bullet 2).
    recognized_non_action_values: dict[str, list[str]] = Field(default_factory=dict)
    confidence: float = 1.0
    evidence: dict[str, str] = Field(default_factory=dict)
