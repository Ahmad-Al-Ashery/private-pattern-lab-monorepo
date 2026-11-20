"""Check one intent output against the contract.

    from contract.validate import validate
    out = validate(model_output)          # dict or raw JSON string
    if not out["json_valid"]:
        out = validate(call_model_again())  # the caller retries once

``validate`` always returns an object that passes the output schema. It sets
``json_valid`` and ``confidence_band``. If the input does not pass, it returns
``unknown_insufficient_evidence`` with the ``model_output_invalid`` reason code.

The enums in schemas/intent_output.schema.json come from actions.yaml and
reason_codes.yaml. After editing either YAML, run:

    python -m contract.validate --write-schema
"""

from __future__ import annotations

import argparse
import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import yaml
from jsonschema import Draft202012Validator

HERE = Path(__file__).resolve().parent
SCHEMAS = HERE / "schemas"
OUTPUT_SCHEMA = SCHEMAS / "intent_output.schema.json"
INPUT_SCHEMA = SCHEMAS / "intent_input.schema.json"

UNKNOWN_INTENT = "unknown_insufficient_evidence"
INVALID_CODE = "model_output_invalid"

# high >= 0.80, medium 0.50 to 0.79, low below 0.50
HIGH = 0.80
MEDIUM = 0.50


def band(confidence: float) -> str:
    if confidence >= HIGH:
        return "high"
    if confidence >= MEDIUM:
        return "medium"
    return "low"


@lru_cache(maxsize=1)
def actions() -> dict[str, Any]:
    return yaml.safe_load((HERE / "actions.yaml").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def reason_codes() -> dict[str, Any]:
    return yaml.safe_load((HERE / "reason_codes.yaml").read_text(encoding="utf-8"))["codes"]


def action_for(intent: str | None, stage: str | None, confidence_band: str) -> str:
    """First rule in actions.yaml that matches; ``*`` matches anything."""

    for rule in actions()["rules"]:
        if (
            rule["intent"] in ("*", intent)
            and rule["stage"] in ("*", stage)
            and rule["band"] in ("*", confidence_band)
        ):
            return rule["action"]
    raise ValueError("actions.yaml has no catch-all rule")


def output_schema() -> dict[str, Any]:
    """The output schema with its enums filled from the YAMLs."""

    schema = json.loads(OUTPUT_SCHEMA.read_text(encoding="utf-8"))
    acts = actions()
    props = schema["properties"]
    props["intent_label"]["enum"] = list(acts["intents"])
    props["intent_stage"]["enum"] = list(acts["stages"]) + [None]
    props["confidence_band"]["enum"] = list(acts["bands"])
    props["recommended_action"]["enum"] = list(acts["actions"])
    props["reason_codes"]["items"]["enum"] = list(reason_codes())
    return schema


@lru_cache(maxsize=1)
def _output_validator() -> Draft202012Validator:
    return Draft202012Validator(output_schema())


@lru_cache(maxsize=1)
def _input_validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads(INPUT_SCHEMA.read_text(encoding="utf-8")))


def input_errors(obj: Any) -> list[str]:
    return [_message(error) for error in _input_validator().iter_errors(obj)]


def output_errors(obj: Any) -> list[str]:
    return [_message(error) for error in _output_validator().iter_errors(obj)]


def _message(error) -> str:
    where = "/".join(str(part) for part in error.absolute_path) or "(root)"
    return f"{where}: {error.message}"


def _invalid(original: Any, errors: list[str]) -> dict[str, Any]:
    src = original if isinstance(original, dict) else {}
    types = output_schema()["properties"]["entity_type"]["enum"]

    def text(key: str, default: str) -> str:
        value = src.get(key)
        return value if isinstance(value, str) and value else default

    entity_type = src.get("entity_type")
    return {
        "entity_id": text("entity_id", "unknown"),
        "entity_type": entity_type if entity_type in types else "unknown",
        "intent_label": UNKNOWN_INTENT,
        "intent_stage": None,
        "intent_confidence": 0.0,
        "confidence_band": "low",
        "predicted_next_tactic": None,
        "recommended_action": action_for(UNKNOWN_INTENT, None, "low"),
        "reason_codes": [INVALID_CODE],
        "evidence": [{"source": "validate", "field": "errors", "value": errors}],
        "analyst_summary": "Model output did not match the output contract; no intent assigned.",
        "json_valid": False,
        "model_name": text("model_name", "unknown"),
        "model_version": text("model_version", "unknown"),
    }


def validate(obj: dict[str, Any] | str) -> dict[str, Any]:
    """Return ``obj`` with ``json_valid`` and ``confidence_band`` set, or the
    ``unknown_insufficient_evidence`` fallback if it does not pass."""

    if isinstance(obj, (str, bytes)):
        try:
            obj = json.loads(obj)
        except (TypeError, ValueError) as exc:
            return _invalid({}, [f"(root): not JSON: {exc}"])
    if not isinstance(obj, dict):
        return _invalid({}, ["(root): not a JSON object"])

    out = copy.deepcopy(obj)
    confidence = out.get("intent_confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        out["confidence_band"] = band(float(confidence))
    out["json_valid"] = True

    errors = output_errors(out)
    if errors:
        return _invalid(obj, errors)
    return out


def validate_with_retry(call: Callable[[], dict[str, Any] | str]) -> dict[str, Any]:
    """Call the model, validate, and call it once more if the output was invalid."""

    out = validate(call())
    if out["json_valid"]:
        return out
    return validate(call())


def _write_schema() -> None:
    OUTPUT_SCHEMA.write_text(json.dumps(output_schema(), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--write-schema", action="store_true", help="refresh enums in the output schema")
    parser.add_argument("file", nargs="?", help="JSON file to validate")
    args = parser.parse_args()
    if args.write_schema:
        _write_schema()
    if args.file:
        print(json.dumps(validate(Path(args.file).read_text(encoding="utf-8")), indent=2))
