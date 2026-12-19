"""LLM-driven compliance categorization and report generation.

Replaces the hardcoded category-to-sheet mapping that used to live in
compliance.py. The business rules (which sheets answer which category, risk
levels, grouping, output format) live in CLAUDE.md / the skill file and are
loaded here as the system prompt, not duplicated in Python.
"""

import json
import logging
import time
from datetime import date
from pathlib import Path

from openai import AzureOpenAI

from .cache import TTLCache
from .config import get_settings

logger = logging.getLogger("suraksha.llm_agent")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CLAUDE_MD = PROJECT_ROOT / "CLAUDE.md"
SKILL_MD = PROJECT_ROOT / ".claude" / "skills" / "suraksha-compliance-summary" / "SKILL.md"

TOOL_NAME = "emit_compliance_summary"

_result_cache = TTLCache(ttl_seconds=get_settings().cache_ttl_seconds)

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": "Emit the structured Project Suraksha compliance/license gap summary for one property.",
            "parameters": {
                "type": "object",
                "properties": {
                    "property": {"type": "string"},
                    "as_of": {"type": "string", "description": "ISO date the report was generated for."},
                    "categories": {
                        "type": "array",
                        "description": "Exactly the 5 fixed categories A-E, in order, including zero-count ones.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "count": {"type": "integer"},
                                "risk": {"type": "string", "description": "'High', 'Medium', or '–' for zero."},
                                "items": {
                                    "type": "array",
                                    "description": (
                                        "One entry per row backing this category's count. Only these "
                                        "display fields are needed — never echo back full source row "
                                        "dicts or long free-text (legal clause/description/penalty "
                                        "text); that duplicates tokens for no benefit since the "
                                        "report/UI only ever shows these fields."
                                    ),
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "label": {"type": "string", "description": "Short compliance/task or license name (e.g. the source 'Compliance' or 'License Header' value)."},
                                            "legislation": {"type": "string", "description": "Legislation/Act name, or empty if not applicable."},
                                            "status": {"type": "string", "description": "Current Status / license Status value."},
                                            "due_date": {"type": "string", "description": "ISO date, or empty if not set."},
                                            "owner": {"type": "string"},
                                            "approver": {"type": "string"},
                                            "penalty_type": {"type": "string", "description": "Or empty if not applicable."},
                                            "is_overdue": {"type": "boolean"},
                                        },
                                        "required": ["label", "status", "due_date", "owner", "approver", "is_overdue"],
                                    },
                                },
                            },
                            "required": ["name", "count", "risk", "items"],
                        },
                    },
                    "action_list": {
                        "type": "array",
                        "description": "Consolidated Action List, grouped by owner+deadline per CLAUDE.md's output conventions.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "number": {"type": "integer"},
                                "action": {"type": "string"},
                                "responsible": {"type": "string"},
                                "deadline": {"type": "string"},
                                "priority": {"type": "string", "description": "Critical, High, or Medium."},
                            },
                            "required": ["number", "action", "responsible", "deadline", "priority"],
                        },
                    },
                    "markdown_report": {
                        "type": "string",
                        "description": "The full chat-ready report text, following CLAUDE.md's 'Output conventions' section exactly.",
                    },
                },
                "required": ["property", "as_of", "categories", "action_list", "markdown_report"],
            },
        },
    }
]


def _system_prompt() -> str:
    parts = [
        "You are the Project Suraksha compliance analyst. You are given the full "
        "contents of a ComplianceStatus-*.xls workbook, already extracted to plain "
        "JSON (sheet name -> {hidden, headers, rows}) and filtered to a single "
        "property. Using the business rules below, work out the 5-category "
        f"compliance/license gap summary and the Consolidated Action List for that "
        f"property, then call the {TOOL_NAME} tool with the result. "
        "Ground every count and item strictly in the rows you were given — never "
        "estimate or invent a row. If the workbook structure doesn't match what the "
        "rules below assume, adapt using the same reasoning principles (e.g. the "
        "'Mandatory first step' workbook-profiling approach) rather than forcing a "
        "stale mapping onto different data.\n\n--- CLAUDE.md ---\n",
        CLAUDE_MD.read_text(encoding="utf-8"),
    ]
    if SKILL_MD.exists():
        parts.append("\n\n--- SKILL.md ---\n")
        parts.append(SKILL_MD.read_text(encoding="utf-8"))
    return "".join(parts)


def _call_llm(filtered_data: dict, property_string: str, today: date) -> dict:
    settings = get_settings()
    client = AzureOpenAI(
        azure_endpoint=settings.azure_openai_endpoint,
        api_key=settings.azure_openai_api_key,
        api_version=settings.azure_openai_api_version,
        max_retries=5,
    )

    user_message = (
        f"Property: {property_string}\n"
        f"Report as-of date: {today.isoformat()}\n\n"
        f"Workbook data (JSON, already filtered to this property; small reference "
        f"sheets without a Property column are passed through in full):\n"
        f"{json.dumps(filtered_data, ensure_ascii=False)}"
    )

    response = client.chat.completions.create(
        model=settings.azure_openai_deployment_name,
        temperature=0,
        messages=[
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": user_message},
        ],
        tools=_TOOLS,
        tool_choice={"type": "function", "function": {"name": TOOL_NAME}},
    )

    tool_calls = response.choices[0].message.tool_calls or []
    for call in tool_calls:
        if call.function.name == TOOL_NAME:
            return json.loads(call.function.arguments)

    raise RuntimeError(f"LLM response did not include the expected {TOOL_NAME} tool call.")


def generate_summary(filtered_data: dict, property_string: str, cache_key: str, today: date | None = None) -> dict:
    today = today or date.today()
    cached = _result_cache.get(cache_key)
    if cached is not None:
        logger.info("summary cache hit for %r", property_string)
        return cached

    payload_bytes = len(json.dumps(filtered_data))
    logger.info("calling Azure OpenAI deployment %r for %r (~%d bytes payload)...",
                get_settings().azure_openai_deployment_name, property_string, payload_bytes)
    started = time.monotonic()
    result = _call_llm(filtered_data, property_string, today)
    logger.info("Azure OpenAI call for %r finished in %.1fs", property_string, time.monotonic() - started)

    _result_cache.set(cache_key, result)
    return result
