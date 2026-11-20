"""Serialize and parse the model output object.

The trained sequence is JSON with `label`, a list of reason tags, and
`confidence`. `updates` is reconstructed from earlier same-entity AML triggers
and is omitted when empty.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Sequence
from typing import Any

from .constants import BENIGN_LABELS


def round_confidence(value: float) -> float:
    return round(float(value), 2)


def default_confidence(label: str) -> float:
    return 0.95 if label in BENIGN_LABELS else 0.9


def normalize_reason_tags(value: Any, allow_string: bool = False) -> tuple[str, ...]:
    if allow_string and isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("reason must be a list of tags")
    tags: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("reason tags must be non-empty strings")
        tag = item.strip()
        if tag not in seen:
            seen.add(tag)
            tags.append(tag)
    if not tags:
        raise ValueError("reason must contain at least one tag")
    return tuple(tags)


def model_output(
    label: str,
    reason: Sequence[str],
    confidence: float,
    updates: dict[str, float] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "label": label,
        "reason": list(reason),
        "confidence": round_confidence(confidence),
    }
    if updates:
        payload["updates"] = {
            str(trigger_id): round_confidence(score)
            for trigger_id, score in updates.items()
        }
    return payload


def target_text(label: str, reason: Sequence[str], confidence: float) -> str:
    return json.dumps(
        model_output(label, reason, confidence),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def build_updates(
    prior_aml_trigger_ids: list[str],
    label: str,
    confidence: float,
) -> dict[str, float] | None:
    if label in BENIGN_LABELS or not prior_aml_trigger_ids:
        return None
    score = round_confidence(confidence)
    return {trigger_id: score for trigger_id in prior_aml_trigger_ids}


def _extract_object_text(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("generated text does not contain an object")
    return text[start : end + 1]


def parse_generated_output(text: str) -> dict[str, Any]:
    snippet = _extract_object_text(text)
    try:
        parsed = json.loads(snippet)
    except json.JSONDecodeError:
        parsed = ast.literal_eval(snippet)
    if not isinstance(parsed, dict):
        raise ValueError("generated object is not a dictionary")
    label = parsed.get("label")
    reason = normalize_reason_tags(parsed.get("reason"), allow_string=True)
    confidence = parsed.get("confidence")
    if not isinstance(label, str) or not label:
        raise ValueError("generated label is missing")
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
        raise ValueError("generated confidence must be numeric")
    confidence = float(confidence)
    if not 0.0 <= confidence <= 1.0:
        raise ValueError("generated confidence is outside [0, 1]")
    updates = parsed.get("updates")
    parsed_updates: dict[str, float] | None = None
    if updates:
        if not isinstance(updates, dict):
            raise ValueError("generated updates must be an object")
        parsed_updates = {
            str(key): round_confidence(float(value)) for key, value in updates.items()
        }
    return model_output(label, reason, confidence, parsed_updates)
