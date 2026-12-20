"""The only place an LLM is called in the summary pipeline — once per new
workbook layout, to produce a `Plan` (sheet/column/value mapping) from a
`profiler.build_profile()` profile. Never sees full row data. Executor and
report are pure Python and never call this module.
"""

from __future__ import annotations

import json
import logging

from openai import AzureOpenAI
from pydantic import ValidationError

from . import profiler, vocabulary_store
from .config import get_settings
from .plan_schema import Plan

logger = logging.getLogger("suraksha.planner")

TOOL_NAME = "emit_compliance_plan"
MAX_RETRIES = 2

_CATEGORY_RULES = """
Produce a Plan that answers exactly these 5 fixed categories for a Project Suraksha
compliance/license workbook:

A. Statutory Compliance - Not Updated on Tool
   Rows from the "due compliances" and "overdue compliances" sheets whose status means
   "not updated yet". Union both sheets, dedupe by instance_id.
B. Statutory Compliance - Pending Approver Review
   Compliance rows where the owner has updated the row but the approver has not yet
   reviewed it. Only mark this derivable=true if the profile shows real evidence of such
   a state (e.g. a status value other than "not updated", or a dedicated sheet). If the
   compliance sheets only ever show one status value, set derivable=false and explain why
   in `reason` - do not guess or invent a rule.
C. Licenses - Renewal Due / Work In Progress
   License rows whose status means "renewal due" or "work in progress".
D. Licenses - Pending Approver Action on Tool
   License rows whose approval-status means "pending approval".
E. Licenses - Expired / Not Obtained / Not Updated
   License rows whose status means "expired", "not obtained" or "not updated".

Rules you must follow:
1. Use only sheet names, column names and values that literally appear in the profile
   you were given. Never invent a sheet, column or value.
2. If the profile has no evidence for a category, set its `derivable` to false and give a
   concrete `reason` citing what you looked for and didn't find.
3. Map the file's actual wording to canonical meanings via `value_maps` (e.g. if a status
   column uses "Due for Renewal" instead of "Renewal Due", add that mapping and use the
   canonical value "Renewal Due" in the category filter). For every distinct value you see
   in a status/approval_status column, place it in exactly one of three buckets: a category
   filter (it means some action is needed), `recognized_non_action_values` (it's a known
   value meaning no action is needed, e.g. "Valid", "Approved"), or `unmapped_values` (you
   cannot confidently place it). Never leave a value in none of the three - an unplaced
   value could silently hide a real action in a later export that reuses this plan.
4. Categories are independent - never exclude a row from one category because it already
   appears in another.
5. For every category, write one sentence of `evidence` citing actual values/counts you
   saw in the profile that justify the rule (or the absence of one for B).
6. Only canonical field names from this fixed list may be used as `field` values or as
   keys under `columns.<role>`: property, area, title, legislation, due_date,
   application_date, status, approval_status, owner, approver, penalty, instance_id,
   occurrence_id, owner_updated_on.
7. `instance_id` identifies a recurring task/licence and MAY legitimately repeat across
   reporting periods (e.g. a monthly filing) - it must NEVER be used, by itself, as category
   A's `dedupe_by`: doing so would silently collapse genuinely distinct periods of the same
   recurring task into one. If the profile shows a separate column that identifies one
   specific period's record (distinct even when instance_id repeats - look for something
   like "Compliance Status Id"), map it to `occurrence_id` and set category A's `dedupe_by`
   to `occurrence_id`. If no such per-period column exists, leave `dedupe_by` unset entirely
   - the executor always falls back to a safe composite (unit, task, department, due period)
   match on its own and will never be told to key on `instance_id` alone.
8. If the license role has a column recording when the owner last updated the record (e.g.
   "Owner Updated On"), map it to `owner_updated_on`. This is purely informational ageing
   display for categories B/D -- never use it to change a filter, risk level or priority.
9. Only these role names may be used as sheet keys / category `sheets` entries:
   compliance_due, compliance_overdue, license, license_pending_owner,
   license_pending_approver. The last two are optional, used for cross-checks only.
10. Give an overall `confidence` between 0 and 1 reflecting how certain you are the plan
    is correct, not just schema-valid.
"""


def _system_prompt() -> str:
    return (
        "You are the Project Suraksha plan generator. You are given a restricted PROFILE of a "
        "ComplianceStatus-*.xls/.xlsx workbook: sheet names, header row positions, column names, "
        "date ranges, id-like column names, missing-value counts, and distinct values for "
        "approved categorical fields only (statuses/classifications). You are never given raw "
        "sample rows, and never given values from owner/approver/email/comment/penalty/"
        "property/legislation/document-reference/individual-id columns. "
        f"Call the {TOOL_NAME} tool once with a Plan that a separate, deterministic Python "
        "executor will apply exactly as written, with no further judgement calls.\n\n"
        + _CATEGORY_RULES
    )


_PLAN_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "fingerprint": {"type": "string"},
        "schema_version": {"type": "integer"},
        "sheets": {"type": "object", "additionalProperties": {"type": "string"}},
        "header_rows": {"type": "object", "additionalProperties": {"type": "integer"}},
        "columns": {"type": "object", "additionalProperties": {"type": "object", "additionalProperties": {"type": "string"}}},
        "value_maps": {"type": "object", "additionalProperties": {"type": "object", "additionalProperties": {"type": "string"}}},
        "categories": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "derivable": {"type": "boolean"},
                    "reason": {"type": "string"},
                    "sheets": {"type": "array", "items": {"type": "string"}},
                    "filter": {"type": "object"},
                    "dedupe_by": {"type": "string"},
                },
                "required": ["derivable"],
            },
        },
        "unmapped_values": {"type": "array", "items": {"type": "string"}},
        "recognized_non_action_values": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "string"}}},
        "confidence": {"type": "number"},
        "evidence": {"type": "object", "additionalProperties": {"type": "string"}},
    },
    "required": ["fingerprint", "sheets", "columns", "categories"],
}

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": "Emit the Project Suraksha sheet/column/value mapping Plan for this workbook layout.",
            "parameters": _PLAN_JSON_SCHEMA,
        },
    }
]


def _call_llm(profile: dict, feedback: str | None = None) -> dict:
    settings = get_settings()
    client = AzureOpenAI(
        azure_endpoint=settings.azure_openai_endpoint,
        api_key=settings.azure_openai_api_key,
        api_version=settings.azure_openai_api_version,
        max_retries=5,
    )

    payload = profiler.to_planner_payload(profile)
    user_parts = [
        f"fingerprint: {payload['fingerprint']}",
        f"Workbook profile (JSON):\n{json.dumps(payload['sheets'], ensure_ascii=False)}",
    ]
    if feedback:
        user_parts.append(f"\nYour previous response was invalid: {feedback}\nFix it and try again.")

    response = client.chat.completions.create(
        model=settings.azure_openai_deployment_name,
        temperature=0,
        messages=[
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ],
        tools=_TOOLS,
        tool_choice={"type": "function", "function": {"name": TOOL_NAME}},
    )

    for call in response.choices[0].message.tool_calls or []:
        if call.function.name == TOOL_NAME:
            return json.loads(call.function.arguments)
    raise RuntimeError(f"Planner LLM response did not include the expected {TOOL_NAME} tool call.")


_VOCAB_TOOL_NAME = "resolve_vocabulary"
_VOCAB_MAX_RETRIES = 2

_VOCAB_RULES = """
You are classifying newly observed status/approval_status values for a Project Suraksha
compliance/license workbook, using the compact evidence you are given -- never raw rows,
IDs, names, or free text.

Classify each value into exactly one of four buckets:
- "action": it means some action is needed, and corresponds to an existing canonical value
  already used by one of the five fixed categories (A-E). You must give `canonical_value`
  (one of that category's existing filter values, e.g. "Renewal Due", "Work In Progress",
  "Pending for Approval", "Expired", "Not Obtained", "Not Updated") and `category` (A-E).
- "non_action": a recognized value meaning no action is needed (e.g. a clean/valid/approved
  state). Leave canonical_value and category unset.
- "excluded": you are confident this value should be deliberately left out of every category
  for a specific, defensible reason (state it in `evidence`). Leave canonical_value/category unset.
- "unresolved": the evidence is contradictory, mixed, or insufficient to decide confidently.
  Do not force a value into any category just to avoid this bucket.

Field-specific rules:
- For a license "status" value: a clear synonym for "renewal in progress with the authority"
  maps to action/"Work In Progress"/C. A clear synonym for "Expired" maps to action/"Expired"/E.
  A recognized clean/valid state is non_action, even if the *approval_status* field separately
  triggers category D for the same records - these are independent fields, never conflate them.
- For a license "approval_status" value: if the evidence (approval_status_counts and/or
  pending_approver_sheet_matches) establishes the owner has submitted it for approver sign-off,
  classify action/"Pending for Approval"/D. Do not rewrite the license's physical status to
  force this. A license can legitimately belong to both C and D at once - propose each field's
  classification independently and let both stand.
- For a statutory compliance "status" value: category A means the owner must still update the
  record; category B means an explicit, verified pending-approver-review state. The mere
  presence of "Approval Required = Yes" does NOT by itself establish B - only use B if the
  evidence clearly shows a distinct in-review state.
- If evidence is contradictory, mixed, or simply not enough to be confident, classify
  "unresolved" - never guess, and never invent a category or a canonical_value that doesn't
  already exist in this plan.
- For action proposals choose only a category and value listed in allowed_actions for
  this exact source role and field. If none fits, return unresolved.

Give one sentence of `evidence` per value citing the actual counts you were given, and a
`confidence` between 0 and 1. A confidence below 0.5 will be treated as unresolved regardless
of the classification you chose.
"""

_VOCAB_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": _VOCAB_TOOL_NAME,
            "description": "Classify each newly observed status/approval_status value.",
            "parameters": {
                "type": "object",
                "properties": {
                    "proposals": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string"},
                                "field": {"type": "string"},
                                "observed_value": {"type": "string"},
                                "classification": {"type": "string", "enum": list(vocabulary_store.CLASSIFICATIONS)},
                                "canonical_value": {"type": "string"},
                                "category": {"type": "string"},
                                "evidence": {"type": "string"},
                                "confidence": {"type": "number"},
                            },
                            "required": ["role", "field", "observed_value", "classification", "evidence", "confidence"],
                        },
                    }
                },
                "required": ["proposals"],
            },
        },
    }
]


def _call_vocab_llm(requests: list[dict], feedback: str | None = None) -> list[dict]:
    settings = get_settings()
    client = AzureOpenAI(
        azure_endpoint=settings.azure_openai_endpoint,
        api_key=settings.azure_openai_api_key,
        api_version=settings.azure_openai_api_version,
        max_retries=5,
    )

    # Only counts/evidence per request -- never the row-level digest/normalized_value used
    # internally for caching.
    safe_requests = [
        {
            "role": r["role"], "field": r["field"], "source_column": r["source_column"],
            "observed_value": r["observed_value"], "distribution": r["distribution"],
            "allowed_actions": r["allowed_actions"],
            "missing": r["missing"], "evidence_for_new_value": {r["observed_value"]: r["evidence"]},
        }
        for r in requests
    ]
    user_parts = [f"New vocabulary to classify (JSON):\n{json.dumps(safe_requests, ensure_ascii=False)}"]
    if feedback:
        user_parts.append(f"\nYour previous response was invalid: {feedback}\nFix it and try again.")

    response = client.chat.completions.create(
        model=settings.azure_openai_deployment_name,
        temperature=0,
        messages=[
            {"role": "system", "content": _VOCAB_RULES},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ],
        tools=_VOCAB_TOOLS,
        tool_choice={"type": "function", "function": {"name": _VOCAB_TOOL_NAME}},
    )

    for call in response.choices[0].message.tool_calls or []:
        if call.function.name == _VOCAB_TOOL_NAME:
            return json.loads(call.function.arguments)["proposals"]
    raise RuntimeError(f"Planner LLM response did not include the expected {_VOCAB_TOOL_NAME} tool call.")


def resolve_vocabulary(requests: list[dict]) -> list[dict]:
    """One batched call covering every newly-observed value across the whole
    file (never one call per hotel). Synchronous; callers on the event loop
    must run this via a threadpool."""
    feedback = None
    last_error: Exception | None = None
    for attempt in range(1 + _VOCAB_MAX_RETRIES):
        try:
            return _call_vocab_llm(requests, feedback)
        except Exception as exc:
            last_error = exc
            feedback = str(exc)
            logger.warning("Vocabulary resolution attempt %d failed: %s", attempt + 1, exc)
    raise RuntimeError(f"Planner LLM failed to resolve vocabulary after {_VOCAB_MAX_RETRIES + 1} attempts: {last_error}")


def generate_plan(profile: dict) -> Plan:
    """Synchronous; callers on the event loop must run this via a threadpool."""
    feedback = None
    last_error: Exception | None = None
    for attempt in range(1 + MAX_RETRIES):
        raw = _call_llm(profile, feedback)
        raw.setdefault("fingerprint", profile["fingerprint"])
        try:
            return Plan.model_validate(raw)
        except ValidationError as exc:
            last_error = exc
            feedback = str(exc)
            logger.warning("Planner produced an invalid plan (attempt %d): %s", attempt + 1, exc)
    raise RuntimeError(f"Planner LLM failed to produce a valid plan after {MAX_RETRIES + 1} attempts: {last_error}")
