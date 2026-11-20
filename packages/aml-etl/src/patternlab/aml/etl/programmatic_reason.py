"""Gold reason codes from INPUT features. No LLM, no prose."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import FeatureConfig

_CODES_FILE = "reason_codes.json"
_AML_LABELS = frozenset({"structuring", "layering", "integration"})
_MIN_SUPPORT = 2
_EMPTY_TEXT = frozenset({"", "nan", "none", "null"})


def build_reason(record: dict[str, Any], **_unused: Any) -> list[str]:
    """Return reason-code ids that support the gold label. Does not call an API."""

    inp = record.get("input") or {}
    tx = dict(inp.get("tx") or {})
    trigger = dict(inp.get("trigger") or {})
    label = str((record.get("output") or {}).get("label") or "benign_normal")
    fired = supported_code_ids({"tx": tx, "trigger": trigger})
    chosen = _for_label(fired, label)
    if label in _AML_LABELS and len(chosen) < _MIN_SUPPORT:
        fallback = (
            "benign_high_velocity"
            if "velocity_above_ceiling" in set(fired)
            else "benign_normal"
        )
        chosen = _for_label(fired, fallback)
    return chosen


def supported_code_ids(inp: dict[str, Any]) -> list[str]:
    """Vocabulary ids whose predicates are true on this input, in file order."""

    tx = dict(inp.get("tx") or {})
    trigger = dict(inp.get("trigger") or {})
    spec = _load_spec()
    cfg = FeatureConfig()
    minimum = float(spec["passthrough_ratio_min"])
    fired: list[str] = []
    for code in spec["codes"]:
        if _holds(code["predicate"], tx, trigger, cfg, minimum):
            fired.append(str(code["id"]))
    return fired


def vocabulary_ids() -> tuple[str, ...]:
    return tuple(str(code["id"]) for code in _load_spec()["codes"])


def reason_codes_prompt() -> str:
    lines = []
    for code in _load_spec()["codes"]:
        lines.append(f"- {code['id']}: {code['summary']}")
    return "\n".join(lines)


def _for_label(fired: list[str], label: str) -> list[str]:
    allowed = {
        str(code["id"])
        for code in _load_spec()["codes"]
        if label in (code.get("labels") or [])
    }
    return [code_id for code_id in fired if code_id in allowed]


@lru_cache(maxsize=1)
def _load_spec() -> dict[str, Any]:
    path = Path(__file__).resolve().parent / "prompts" / _CODES_FILE
    spec = json.loads(path.read_text(encoding="utf-8"))
    if not spec.get("codes"):
        raise ValueError(f"{path} has no codes")
    return spec


def _holds(
    predicate: dict[str, Any],
    tx: dict[str, Any],
    trigger: dict[str, Any],
    cfg: FeatureConfig,
    passthrough_min: float,
) -> bool:
    op = str(predicate.get("op") or "")
    if op == "between":
        value = _num(tx.get(predicate["field"]))
        low = _bound(predicate.get("low"), tx, cfg)
        high = _bound(predicate.get("high"), tx, cfg)
        if value is None or low is None or high is None:
            return False
        return low <= value <= high
    if op == "gt":
        value = _num(tx.get(predicate["field"]))
        bound = _bound(predicate.get("value"), tx, cfg)
        return value is not None and bound is not None and value > bound
    if op == "gte":
        value = _num(tx.get(predicate["field"]))
        bound = _bound(predicate.get("value"), tx, cfg)
        return value is not None and bound is not None and value >= bound
    if op == "lte":
        value = _num(tx.get(predicate["field"]))
        if value is None:
            value = 0.0
        bound = _bound(predicate.get("value"), tx, cfg)
        return bound is not None and value <= bound
    if op == "gt_field":
        value = _num(tx.get(predicate["field"]))
        other = _num(tx.get(predicate["other"]))
        return value is not None and other is not None and value > other
    if op == "lte_field":
        value = _num(tx.get(predicate["field"]))
        other = _num(tx.get(predicate["other"]))
        if value is None:
            value = 0.0
        return other is not None and value <= other
    if op == "any_gt":
        bound = _bound(predicate.get("value"), tx, cfg)
        if bound is None:
            return False
        for name in predicate.get("fields") or []:
            value = _num(tx.get(name))
            if value is not None and value > bound:
                return True
        return False
    if op == "passthrough":
        return _passthrough(tx, passthrough_min)
    if op == "not_passthrough":
        return not _passthrough(tx, passthrough_min)
    if op == "chain_hop":
        return _has_chain_hop(tx.get("inflow_chain"))
    if op == "nonempty":
        return bool(_text(trigger.get(predicate["field"])))
    return False


def _passthrough(tx: dict[str, Any], minimum: float) -> bool:
    total_in = _num(tx.get("total_in"))
    ratio = _num(tx.get("forwarding_ratio"))
    if total_in is None:
        total_in = 0.0
    if ratio is None:
        ratio = 0.0
    return total_in > 0.0 and ratio >= minimum


def _has_chain_hop(forest: Any) -> bool:
    if isinstance(forest, str):
        text = forest.strip()
        if not text or text in {"[]", "{}"}:
            return False
        try:
            forest = json.loads(text)
        except json.JSONDecodeError:
            return False
    if not isinstance(forest, list):
        return False
    for tree in forest:
        if not isinstance(tree, (list, tuple)) or len(tree) < 2:
            continue
        children = tree[1]
        if not isinstance(children, list):
            continue
        for child in children:
            if not isinstance(child, (list, tuple)) or len(child) < 3:
                continue
            amount = _num(child[2])
            if amount is not None and amount > 0.0:
                return True
    return False


def _bound(spec: Any, tx: dict[str, Any], cfg: FeatureConfig) -> float | None:
    if isinstance(spec, (int, float)) and not isinstance(spec, bool):
        return float(spec)
    if isinstance(spec, str):
        if hasattr(cfg, spec):
            return float(getattr(cfg, spec))
        return _num(tx.get(spec))
    return None


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


def _text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in _EMPTY_TEXT:
        return ""
    return text
