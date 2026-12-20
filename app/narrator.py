"""Second LLM pass: hotel-specific narrative report writing, layered on top
of Python's authoritative classification, calculation and reconciliation
output.

Python stays authoritative for every number, date, category, priority and
responsible party -- this module never touches any of those. The LLM may
only contribute display *text*: a shortened penalty/legislation/task
description, a short observation per non-empty category or glance-callout
bucket, a rewritten banner, or a more specific action-list instruction.

label/legislation, the banner, category_notes, glance_callout_descriptions
and action_text are all content-validated against the already-computed
structured data before use (never the model's own say-so); anything that
doesn't check out is simply discarded, falling back to the existing
deterministic text for that field. Penalty text is a deliberate exception,
by product decision: its *content* is applied exactly as the model returns
it -- no length-vs-original check, no invented-number check -- trusting the
model's judgement on what detail to keep. What *is* still enforced in code,
unconditionally, is the final displayed length: no penalty shown to the
reader may exceed 100 characters, whether narration succeeds, partially
succeeds, or fails outright (see `_enforce_penalty_cap`). Where the model's
own attempt is missing or still over the limit, a short deterministic
truncation of whatever text is available is shown instead of the full raw
paragraph -- never a content judgement, purely a length guarantee. The
original value is always preserved alongside as `<field>_original` for
every overlay, so nothing is ever truly discarded.

A total LLM failure (offline, timeout, malformed response) falls back to
the fully deterministic report -- this module never raises to its caller
and never blocks a report on a narrative failure.

Disabled by default (`NARRATIVE_LLM=false`); when off, `generate()` returns
the deterministic `report.assemble()` output untouched, at zero extra cost.
Called only where a specific hotel's report is actually requested (the
property-summary route) -- never from the portfolio dashboard.
"""

from __future__ import annotations

import copy
import json
import logging
import re

from openai import AzureOpenAI

from . import report
from .cache import TTLCache
from .config import get_settings

logger = logging.getLogger("suraksha.narrator")

# Bump this whenever the prompt, schema, or merge/validation rules change --
# it's part of the cache key, so a prompt change invalidates old narratives
# instead of silently continuing to serve them.
PROMPT_VERSION = "v6"

_TOOL_NAME = "emit_hotel_report_narrative"
_MAX_RETRIES = 1

_cache = TTLCache(ttl_seconds=get_settings().cache_ttl_seconds)

_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text: str | None) -> set[str]:
    return {m.replace(",", "") for m in _NUMBER_RE.findall(text or "")}


def _no_invented_numbers(original: str, candidate: str) -> bool:
    """The model may choose to drop a secondary figure for brevity (a
    tiered rate, a lesser penalty clause) -- which detail is worth keeping
    is its judgement call. What it may never do is introduce a number that
    wasn't in the original: every number in the candidate must trace back
    to the source text. This is a mechanical, not semantic, check -- it
    can't verify "legal meaning" was preserved, but it reliably blocks the
    one failure mode that would actually be dangerous: a fabricated figure."""
    return _numbers(candidate) <= _numbers(original)


_PENALTY_DISPLAY_LIMIT = 100


def _concise_reference(text: str, limit: int = _PENALTY_DISPLAY_LIMIT) -> str:
    """Deterministic, guaranteed-under-`limit` fallback -- used only when the
    model didn't address an over-limit penalty at all, its attempt is still
    over the limit, or narration failed outright. A short truncation of
    whatever text it's given (the model's own attempt if there was one,
    otherwise the original), never the full raw multi-hundred-character
    legal paragraph. Cuts at a word boundary when one is reasonably close to
    the limit, so it doesn't end mid-word."""
    if len(text) <= limit:
        return text
    ellipsis = "\u2026"
    cut = text[: limit - len(ellipsis)]
    last_space = cut.rfind(" ")
    if last_space > limit * 0.6:
        cut = cut[:last_space]
    return cut.rstrip(" ,;.") + ellipsis


_STYLE_GUIDE = """
Match this house style exactly, drawn from the team's own revised report template:
- Legislation: compress to a short "<Act>, <Year> & <Rules/Regs short form>" pairing --
  e.g. "Electricity Act, 2003 & CEA Regulations, 2023", "FSS Act 2006 & Regs 2011",
  "CGST Act & Rules, 2017". Drop the full legal name if a well-known short form exists.
- Task/license names: a short label (a handful of words), dropping restating boilerplate --
  e.g. "Submit periodic inspection and testing reports of the installations" becomes
  "Electrical inspection and test reports"; "File audited accounts and reconciliation
  statement along with the annual return" becomes "Audited accounts and reconciliation
  statement".
- Penalty: rewrite as ONE short flowing clause -- never numbered points, never "or" as its own
  numbered item. "or Both" may be folded into the end of the sentence if the original had it
  (see worked examples below -- some keep it, some drop it; use judgement on whether it adds
  anything). Join the figures you keep with "or"/"and" directly.
  HARD LIMIT: a penalty you return must be at most 100 characters, no exceptions. If the
  original is longer than 100 characters, keep cutting (drop lower-priority detail per the
  rules below, in order) until what remains fits in 100 characters. A reply that still has the
  numbered points or the full legal boilerplate stripped out but still runs past 100 characters
  is not acceptable -- cut harder.
  Follow these rules, in order, on what to drop:
  1. ALWAYS drop the "offence by a company" / "every person who, at the time the offence was
     committed, was in charge of... shall be deemed guilty" director/manager/officer liability
     clause, wherever it appears. It is generic legal boilerplate repeated on almost every
     penalty in this workbook and never hotel-specific -- never keep any part of it.
  2. ALWAYS drop a "continuing contravention" / "additional fine for every day of continuing
     offence" escalation rider, unless it is the only figure the clause has at all.
  3. Prefer the first-offence fine + imprisonment terms over a "second/subsequent offence"
     repeat-offence escalation tier. Drop the repeat-offence tier if the first offence already
     gives you both a fine AND an imprisonment term (two figures is enough). Only keep the
     repeat-offence tier if the first offence gives you just one figure (e.g. only a fine, no
     imprisonment) and the repeat tier is the next distinct figure worth showing.
  4. Drop a parenthetical describing exactly which narrow scenario a fine/imprisonment applies
     to (e.g. "(in case of possession of wireless telegraphy apparatus...)") -- keep the figure,
     drop the scenario description.
  5. A cap/maximum is a judgement call: keep a concrete rupee cap if it is the main distinguishing
     number (e.g. "up to INR 5,000 for a year"); drop a vague percentage-of-something sub-cap
     (e.g. "subject to a maximum of 2/3rd of the amount of tax due").
  Worked examples (original -> what to produce):
  - "Fine of INR 200 and INR 50 for every day of continuing offence" -> "Fine of INR 200 and INR 50 for every day"
  - "1. Fine- up to INR 1,000; or\\n\\n2. Imprisonment- up to 1 month; or Both" -> "Fine- up to INR 1,000 or Imprisonment- up to 1 month"
  - "Fine equal to 2% per month of the amount of tax due subject to a maximum of 2/3rd of the amount of tax due." -> "Fine equal to 2% per month of the amount of tax"
  - "Fine- INR 5 for each day of delay in case of an employer, and INR 2 for each day of delay in case of any other person, up to INR 5,000 for a year." -> "Fine- INR 5 for each day of delay or up to INR 5,000 for a year"
  - "1. Fine- up to INR 50,000; or 2. Imprisonment- up to 3 months; or Both 3. In case of a continuing contravention an additional fine up to INR 1000 for every day of contravention." -> "Fine- up to INR 50,000 or Imprisonment- up to 3 months; or Both"
  - "1. Fine- up to INR 100 (in case of possession of wireless telegraphy apparatus (other than wireless transmitter) without license); or 2. Imprisonment up to 3 years; or Both (in case of possession of wireless transmitter without license)" -> "Fine- up to INR 100 or Imprisonment up to 3 years or Both"
  - "1. Fine- INR 2,000; or 2. Imprisonment- up to 3 months; or 3. For second or subsequent offence- Imprisonment up to 6 months or with fine of INR 4,000 or both 4. In case the offence is committed by a company, every person who..." -> "Fine- INR 2,000 or Imprisonment- up to 3 months"
  - "1. First offence with fine which may extend to INR 500 2. Second or subsequent offence with fine which may extend to INR 1500 3. Offences by companies...[boilerplate]" -> "fine may extend to INR 500 or subsequent offence with fine which may extend to INR 1500"
  - "1. General Penalties: (i) Penalty from INR 10,000 up to INR 15,00,000 (ii) additional penalty of INR 10,000 for every day... 2. Additional liability... 3. Offence by a company...[boilerplate]" -> "Penalty from INR 10,000 up to INR 15,00,000"
  Never invent a figure that wasn't in the original -- dropping detail is encouraged, inventing
  detail is never allowed.
- Penalty summarization is MANDATORY whenever the original penalty text is longer than 100
  characters -- you must always provide a `penalty` field for that item, never skip it just
  because it's hard to compress. The 100-character limit applies to what is actually shown to
  the reader, including if your first attempt doesn't fit -- keep cutting per the rules above
  until it does. If you genuinely cannot produce a shortened penalty within 100 characters
  without inventing an amount or changing its legal meaning, do not guess and do not return
  something over the limit -- omit the `penalty` field for that item instead; a deterministic
  fallback will show a short reference to the original rather than the full paragraph. Preserve
  the original penalty's meaning faithfully -- never invent an amount, and never state a penalty
  that isn't what the original actually says.
- action_text (if you provide it): a short second-person imperative instruction, NOT prefixed
  with "Update"/"Approve" + the long task name + "on the Suraksha tool" boilerplate, and NOT
  suffixed with "(Department)" -- e.g. "Record the professional tax payment due 30 November."
  or "Verify contractor ESI deductions and deposits with ESIC. Record the status." Use Record/
  Verify/Confirm/Update as the lead verb depending on what's actually needed.
- banner: the total action count plus the single most urgent fact, as a short paragraph of
  one to three sentences -- e.g. "A total of 7 statutory and licensing items require action.
  Five are already past due date. Two critical liquor licenses expire within 13 days
  (30 April 2026)."
- glance_callout_descriptions: one short sentence per bucket naming what's actually in it --
  e.g. for an overdue bucket: "The electrical inspection report is 35 days overdue. Two
  professional tax updates are 20 days overdue."; for a due-today bucket: "Finance must
  update four GST items, including GSTR-3B and reverse charge tax."
"""


def _system_prompt() -> str:
    return (
        "You are writing a focused, hotel-specific compliance summary for senior hotel "
        "leadership and operations, from already-verified structured data for exactly one "
        "hotel. Follow these instructions:\n"
        "- Highlight only findings relevant to this hotel.\n"
        "- Clearly communicate risks, observations, gaps and non-compliances, supported by "
        "the source data you were given -- never anything else.\n"
        "- Translate findings into specific, actionable instructions for hotel leadership "
        "and operations where you provide action_text.\n"
        "- Rewrite penalty descriptions into one short flowing clause of at most 100 characters, "
        "following the detailed penalty rules and worked examples below exactly -- they are not "
        "optional guidance, they are the house style. Never invent a figure, date or name not in "
        "the source data.\n"
        "- Shorten legislation and task descriptions aggressively -- brevity is the priority "
        "here, even for already-short text.\n"
        "- Write a concise, meaningful summary banner highlighting the most urgent findings.\n"
        "- Use direct, practical, senior-management-friendly language.\n"
        "- Do not invent or use any priority/risk label yourself -- priority, risk level and "
        "all counts are decided elsewhere and are not yours to set; just write clear text.\n"
        + _STYLE_GUIDE
        + "- Never invent information, figures, dates, names or facts not present in the "
        "supplied data. Every piece of text you return must be fully supported by it.\n"
        "- Every field is optional, with one exception: a `penalty` for any item whose original "
        "penalty text is longer than 100 characters is mandatory (see the detailed rule below) "
        "-- you may still omit it if you cannot do it safely, but never skip it just because "
        "it's inconvenient. For every other field, only return it where you are actually "
        "improving on the deterministic text supplied as reference; omit anything you are not "
        "confident about rather than guessing.\n"
        f"Call the {_TOOL_NAME} tool once with your output."
    )


_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": _TOOL_NAME,
            "description": "Hotel-specific narrative text overlays for a Project Suraksha compliance report.",
            "parameters": {
                "type": "object",
                "properties": {
                    "banner": {"type": "string", "description": "Replacement for the reference banner."},
                    "category_notes": {
                        "type": "object",
                        "description": "key (A-E) -> a short observation paragraph for that category.",
                        "additionalProperties": {"type": "string"},
                    },
                    "glance_callout_descriptions": {
                        "type": "array",
                        "description": "One short description string per At-a-Glance callout bucket, in the same order as glance_callouts was given.",
                        "items": {"type": "string"},
                    },
                    "item_text": {
                        "type": "object",
                        "description": "occurrence_key -> shortened label/legislation/penalty for that one item.",
                        "additionalProperties": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string"},
                                "legislation": {"type": "string"},
                                "penalty": {"type": "string"},
                            },
                        },
                    },
                    "action_text": {
                        "type": "object",
                        "description": "occurrence_key -> a more specific action-list instruction for that row.",
                        "additionalProperties": {"type": "string"},
                    },
                },
            },
        },
    }
]


def _build_payload(summary: dict) -> dict:
    items_payload = []
    for cat in summary["categories"]:
        if not cat["derivable"]:
            continue
        for item in cat["items"]:
            fields = {k: item[k] for k in ("label", "legislation", "penalty_type") if item.get(k)}
            if not fields:
                continue
            items_payload.append(
                {
                    "occurrence_key": item.get("occurrence_key"),
                    "category": cat["key"],
                    "area": item.get("area"),
                    "is_overdue": bool(item.get("is_overdue")),
                    "label": fields.get("label"),
                    "legislation": fields.get("legislation"),
                    "penalty": fields.get("penalty_type"),
                }
            )

    action_list_payload = [
        {"occurrence_key": row.get("occurrence_key"), "action": row.get("action"), "priority": row.get("priority")}
        for row in summary.get("action_list", [])
    ]

    glance_callouts = [
        {"label": c["label"], "kind": c["kind"]} for c in summary.get("glance_callouts", [])
    ]

    return {
        "hotel_name": summary.get("hotel_name"),
        "hotel_code": summary.get("hotel_code"),
        "reference_banner": summary.get("banner"),
        "category_counts": {c["key"]: c["count"] for c in summary["categories"] if c["derivable"]},
        "items": items_payload,
        "action_list": action_list_payload,
        "glance_callouts": glance_callouts,
    }


def _call_llm(payload: dict) -> dict:
    settings = get_settings()
    client = AzureOpenAI(
        azure_endpoint=settings.azure_openai_endpoint,
        api_key=settings.azure_openai_api_key,
        api_version=settings.azure_openai_api_version,
        max_retries=5,
    )
    response = client.chat.completions.create(
        model=settings.azure_openai_deployment_name,
        temperature=0.2,
        messages=[
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": f"Verified structured data (JSON):\n{json.dumps(payload, ensure_ascii=False)}"},
        ],
        tools=_TOOLS,
        tool_choice={"type": "function", "function": {"name": _TOOL_NAME}},
    )
    for call in response.choices[0].message.tool_calls or []:
        if call.function.name == _TOOL_NAME:
            return json.loads(call.function.arguments)
    raise RuntimeError(f"Narrator LLM response did not include the expected {_TOOL_NAME} tool call.")


def _generate_with_retries(payload: dict) -> dict:
    last_error: Exception | None = None
    for attempt in range(1 + _MAX_RETRIES):
        try:
            return _call_llm(payload)
        except Exception as exc:
            last_error = exc
            logger.warning("Narrator LLM attempt %d failed: %s", attempt + 1, exc)
    raise RuntimeError(f"Narrator LLM failed after {_MAX_RETRIES + 1} attempts: {last_error}")


_ITEM_FIELD_MAP = (("label", "label"), ("legislation", "legislation"), ("penalty", "penalty_type"))


def _merge_items(summary: dict, raw: dict) -> dict:
    """In-place: `label`/`legislation`/`penalty_type` optionally replaced by a
    validated, shortened version, keyed by the executor's own
    `occurrence_key` -- never a new item, never a field the model wasn't
    explicitly offered. The original value is always preserved alongside as
    `<field>_original`, never discarded. Returns a counter dict (accepted vs
    rejected, by reason) purely for observability -- logged by `generate()`
    so a silent "nothing changed" has a concrete, inspectable cause."""
    stats = {"accepted": 0, "rejected_too_long": 0, "rejected_invented_number": 0, "unknown_occurrence_key": 0}
    item_text = raw.get("item_text")
    if not isinstance(item_text, dict) or not item_text:
        return stats

    by_key = {item.get("occurrence_key"): item for cat in summary["categories"] for item in cat["items"]}
    for occurrence_key, fields in item_text.items():
        item = by_key.get(occurrence_key)
        if item is None or not isinstance(fields, dict):
            stats["unknown_occurrence_key"] += 1
            continue  # unknown occurrence_key -- never invent a target for it
        for narrator_field, canonical_field in _ITEM_FIELD_MAP:
            candidate = fields.get(narrator_field)
            if not candidate or not isinstance(candidate, str):
                continue
            original_value = item.get(canonical_field)
            if not isinstance(original_value, str) or not original_value:
                continue
            candidate = candidate.strip()
            if narrator_field != "penalty":
                # label/legislation keep the plain "must not grow, never invent a number" rules.
                if len(candidate) > len(original_value):
                    stats["rejected_too_long"] += 1
                    continue  # not actually a shortening -- reject, keep the deterministic text
                if not _no_invented_numbers(original_value, candidate):
                    stats["rejected_invented_number"] += 1
                    continue  # would introduce a figure not present in the original -- reject
            # Penalty: no Python validation -- applied as returned, by product decision. The
            # 100-char limit and "never invent a figure" are prompt-only instructions here, not
            # enforced in code; the deterministic original stays recoverable via `_original`.
            item[f"{canonical_field}_original"] = original_value
            item[canonical_field] = candidate
            stats["accepted"] += 1
    return stats


def _merge_top_level(summary: dict, raw: dict, known_numbers: set[str]) -> None:
    """In-place: overlays `banner`/`category_notes`/per-bucket callout
    descriptions/per-row `action` text, each validated against the
    summary's own computed numbers so the model can't quietly introduce a
    figure the structured data doesn't support."""
    banner = raw.get("banner")
    if isinstance(banner, str) and banner.strip() and _numbers(banner) <= known_numbers:
        summary["banner_original"] = summary.get("banner")
        summary["banner"] = banner.strip()

    notes = raw.get("category_notes")
    if isinstance(notes, dict):
        by_key = {c["key"]: c for c in summary["categories"]}
        cleaned: dict[str, str] = {}
        for key, text in notes.items():
            cat = by_key.get(key)
            if not cat or not cat["derivable"] or cat["count"] == 0:
                continue  # never attach a note to an empty or non-derivable category
            if not isinstance(text, str) or not text.strip() or not _numbers(text) <= known_numbers:
                continue  # rejects an invented figure (e.g. a made-up penalty amount)
            cleaned[key] = text.strip()
        if cleaned:
            summary["category_notes"] = cleaned

    descriptions = raw.get("glance_callout_descriptions")
    callouts = summary.get("glance_callouts") or []
    if isinstance(descriptions, list):
        for bucket, text in zip(callouts, descriptions):
            if isinstance(text, str) and text.strip() and _numbers(text) <= known_numbers:
                bucket["description"] = text.strip()

    action_text = raw.get("action_text")
    if isinstance(action_text, dict) and action_text:
        by_occurrence = {row.get("occurrence_key"): row for row in summary.get("action_list", [])}
        for occurrence_key, text in action_text.items():
            row = by_occurrence.get(occurrence_key)
            if row is None or not isinstance(text, str) or not text.strip() or not _numbers(text) <= known_numbers:
                continue  # unknown occurrence_key, or an invented figure -- never applied
            row["action_original"] = row["action"]
            row["action"] = text.strip()


def _enforce_penalty_cap(summary: dict) -> int:
    """Final guarantee, independent of which branch of `generate()` produced
    `summary`: once narration is enabled, no displayed penalty may exceed
    `_PENALTY_DISPLAY_LIMIT` characters -- whether the model never addressed
    this item, its attempt was itself still over the limit, or the whole LLM
    call failed outright. Applies a concise truncated reference, never the
    full raw paragraph. Returns how many items this touched, for logging."""
    touched = 0
    for cat in summary["categories"]:
        for item in cat["items"]:
            value = item.get("penalty_type")
            if isinstance(value, str) and len(value) > _PENALTY_DISPLAY_LIMIT:
                item.setdefault("penalty_type_original", value)
                item["penalty_type"] = _concise_reference(value)
                touched += 1
    return touched


def generate(executor_result: dict, property_string: str, today, data: dict | None, version_key: str) -> dict:
    """Returns what `report.assemble()` would produce, optionally
    narrative-enhanced. When the feature flag is off, the LLM call fails, or
    nothing it returns survives validation, this is exactly the
    deterministic computation -- this function never raises."""
    summary = report.assemble(property_string, today, executor_result, data)
    settings = get_settings()
    if not settings.narrative_llm:
        return summary

    cache_key = f"{property_string}:{version_key}:{today.isoformat()}:{PROMPT_VERSION}"
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached

    result = summary
    try:
        payload = _build_payload(summary)
        if payload["items"] or summary.get("banner"):
            raw = _generate_with_retries(payload)
            logger.info(
                "Narrator LLM response for %s: offered %d item(s); model returned item_text for %d, "
                "banner=%s, category_notes for %s, glance_callout_descriptions=%d, action_text for %d",
                property_string, len(payload["items"]), len(raw.get("item_text") or {}),
                bool(raw.get("banner")), list((raw.get("category_notes") or {}).keys()),
                len(raw.get("glance_callout_descriptions") or []), len(raw.get("action_text") or {}),
            )
            overlaid = copy.deepcopy(summary)
            known_numbers = _numbers(overlaid.get("banner"))
            known_numbers |= {str(c["count"]) for c in overlaid["categories"] if c["derivable"]}
            known_numbers.add(str(overlaid.get("unique_item_count")))
            known_numbers.add(str(overlaid.get("overdue_count")))
            item_stats = _merge_items(overlaid, raw)
            logger.info("Narrator item_text validation for %s: %s", property_string, item_stats)
            _merge_top_level(overlaid, raw, known_numbers)
            result = overlaid
        else:
            logger.info("Narrator skipped for %s: nothing to narrate (no items, no banner).", property_string)
    except Exception as exc:
        logger.warning("Narrator LLM failed for %s, falling back to the deterministic report: %s", property_string, exc)
        result = summary

    # Applies regardless of which branch above ran: once narration is enabled, no displayed
    # penalty may exceed the limit, even where the model never addressed this item, its
    # attempt was itself still too long, or the whole call failed above.
    capped = _enforce_penalty_cap(result)
    if capped:
        logger.info("Narrator penalty-cap fallback applied to %d item(s) for %s", capped, property_string)

    _cache.set(cache_key, result)
    return result
