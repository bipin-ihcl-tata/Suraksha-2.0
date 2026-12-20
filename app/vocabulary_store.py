"""Per-layout vocabulary: the classification of status/approval_status
*values*, tracked and versioned separately from the structural `Plan`
(sheets, columns, header rows, category filters). A value's classification
can change (a new value appears, gets resolved, an old one needs no change
at all) far more often than the underlying sheet/column layout does, and
that must take effect without re-running the whole plan-generation pipeline.

Four classifications, and only four -- a value is never left ambiguous
between them:
- "action": a recognized value that means some action is needed; it maps to
  one of a category's existing canonical filter values.
- "non_action": a recognized value meaning no action is needed (e.g. "Valid").
- "excluded": a recognized value deliberately left out by a reasoned business
  decision (e.g. "SentBack"), never because it was merely unresolved once.
- "unresolved": genuinely new or ambiguous -- pending the planner or a human.
"""

from __future__ import annotations

import json
import threading
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import get_settings
from .plan_schema import Plan

ACTION = "action"
NON_ACTION = "non_action"
EXCLUDED = "excluded"
UNRESOLVED = "unresolved"
CLASSIFICATIONS = (ACTION, NON_ACTION, EXCLUDED, UNRESOLVED)

VOCAB_SCHEMA_VERSION = 1


def normalize_value(value) -> str:
    """Case/whitespace/harmless-Unicode-insensitive key for comparing a
    status value against the approved vocabulary. Never used for display --
    the original label is always preserved alongside it."""
    text = unicodedata.normalize("NFKC", str(value))
    return " ".join(text.strip().split()).casefold()


def field_key(role: str, field_name: str) -> str:
    return f"{role}:{field_name}"


@dataclass
class VocabularyBundle:
    fingerprint: str
    schema_version: int = VOCAB_SCHEMA_VERSION
    revision: int = 1
    # field_key(role, field) -> normalize_value(value) -> entry
    # entry: {original_label, classification, canonical_value, category,
    #         evidence, confidence, source, last_seen_evidence_digest}
    entries: dict[str, dict[str, dict]] = field(default_factory=dict)

    def get(self, role: str, field_name: str, normalized_value: str) -> dict | None:
        return self.entries.get(field_key(role, field_name), {}).get(normalized_value)

    def put(self, role: str, field_name: str, normalized_value: str, entry: dict) -> None:
        self.entries.setdefault(field_key(role, field_name), {})[normalized_value] = entry

    def known_values(self, role: str, field_name: str) -> set[str]:
        return set(self.entries.get(field_key(role, field_name), {}).keys())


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
    return _store_dir() / f"vocab_{fingerprint}.json"


def load(fingerprint: str) -> VocabularyBundle | None:
    path = _path_for(fingerprint)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != VOCAB_SCHEMA_VERSION:
        return None  # stale shape -- never trust a schema we don't recognize; re-bootstrap instead
    return VocabularyBundle(**data)


def save(bundle: VocabularyBundle) -> None:
    _path_for(bundle.fingerprint).write_text(json.dumps(asdict(bundle), indent=2), encoding="utf-8")


def _bootstrap_from_plan(plan: Plan) -> VocabularyBundle:
    """A plan's `value_maps` / `recognized_non_action_values` / `unmapped_values`
    already encode an initial classification (from `default_plan.json` or a
    prior full planner run) -- used as the starting vocabulary so nothing
    already decided needs to be re-asked."""
    bundle = VocabularyBundle(fingerprint=plan.fingerprint)

    # Values a category filter already recognizes as actionable, per field.
    action_values: dict[str, set[str]] = {}
    category_for_value: dict[str, dict[str, str]] = {}
    for cat_key, rule in plan.categories.items():
        if not rule.derivable or rule.filter is None:
            continue
        for field_name, values in _filter_values_by_field(rule.filter).items():
            action_values.setdefault(field_name, set()).update(values)
            for v in values:
                category_for_value.setdefault(field_name, {})[normalize_value(v)] = cat_key

    for field_name in ("status", "approval_status"):
        for role in plan.columns:
            if field_name not in plan.columns[role]:
                continue
            for value in action_values.get(field_name, set()):
                norm = normalize_value(value)
                bundle.put(
                    role, field_name, norm,
                    {
                        "original_label": value, "classification": ACTION,
                        "canonical_value": value, "category": category_for_value.get(field_name, {}).get(norm),
                        "evidence": "bootstrapped from the plan's category filter", "confidence": 1.0,
                        "source": "builtin", "last_seen_evidence_digest": None,
                    },
                )
            for raw, mapped in plan.value_maps.get(field_name, {}).items():
                norm = normalize_value(raw)
                bundle.put(
                    role, field_name, norm,
                    {
                        "original_label": raw, "classification": ACTION,
                        "canonical_value": mapped, "category": category_for_value.get(field_name, {}).get(normalize_value(mapped)),
                        "evidence": "bootstrapped from the plan's value_maps", "confidence": 1.0,
                        "source": "builtin", "last_seen_evidence_digest": None,
                    },
                )
            for value in plan.recognized_non_action_values.get(field_name, []):
                norm = normalize_value(value)
                bundle.put(
                    role, field_name, norm,
                    {
                        "original_label": value, "classification": NON_ACTION,
                        "canonical_value": None, "category": None,
                        "evidence": "bootstrapped from the plan's recognized_non_action_values", "confidence": 1.0,
                        "source": "builtin", "last_seen_evidence_digest": None,
                    },
                )
            for value in plan.unmapped_values:
                norm = normalize_value(value)
                bundle.put(
                    role, field_name, norm,
                    {
                        "original_label": value, "classification": EXCLUDED,
                        "canonical_value": None, "category": None,
                        "evidence": "bootstrapped from the plan's unmapped_values (a prior deliberate exclusion)",
                        "confidence": 1.0, "source": "builtin", "last_seen_evidence_digest": None,
                    },
                )
    return bundle


def _filter_values_by_field(f) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    if f.field is not None:
        values = set(f.values or [])
        if f.value:
            values.add(f.value)
        if values:
            out.setdefault(f.field, set()).update(values)
    for sub in f.of or []:
        for k, v in _filter_values_by_field(sub).items():
            out.setdefault(k, set()).update(v)
    return out


def apply_to_plan(plan: Plan, bundle: VocabularyBundle) -> Plan:
    """A copy of `plan` whose `value_maps` / `recognized_non_action_values` /
    `unmapped_values` reflect the current approved vocabulary. The vocabulary
    bundle is the source of truth for these three fields; the structural
    plan is just where `executor.py`/`reconcile.py` already read them from,
    so this is the only integration point needed -- no executor changes."""
    value_maps: dict[str, dict[str, str]] = {}
    non_action: dict[str, list[str]] = {}
    excluded: list[str] = []
    seen_excluded: set[str] = set()

    for key, entries in bundle.entries.items():
        _, field_name = key.split(":", 1)
        for norm, entry in entries.items():
            label = entry["original_label"]
            classification = entry["classification"]
            if classification == ACTION:
                canonical = entry.get("canonical_value")
                if canonical and normalize_value(canonical) != norm:
                    value_maps.setdefault(field_name, {})[label] = canonical
            elif classification == NON_ACTION:
                bucket = non_action.setdefault(field_name, [])
                if label not in bucket:
                    bucket.append(label)
            elif classification == EXCLUDED:
                if norm not in seen_excluded:
                    seen_excluded.add(norm)
                    excluded.append(label)
            # UNRESOLVED values are deliberately left out of all three -- they must
            # keep showing up as unexplained until a decision is actually made.

    return plan.model_copy(
        update={
            "value_maps": value_maps,
            "recognized_non_action_values": non_action,
            "unmapped_values": excluded,
        }
    )


def get_or_bootstrap(plan: Plan) -> VocabularyBundle:
    with _lock_for(plan.fingerprint):
        existing = load(plan.fingerprint)
        if existing is not None:
            return existing
        bundle = _bootstrap_from_plan(plan)
        save(bundle)
        return bundle
