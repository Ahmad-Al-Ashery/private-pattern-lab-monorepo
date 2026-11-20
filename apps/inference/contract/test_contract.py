"""pytest contract/ : one valid and one invalid example per schema, plus the YAMLs."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from contract import validate as v  # noqa: E402

EXAMPLES = HERE / "examples"
OPS = {"eq", "gte", "in", "contains"}


def _example(name: str):
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


# --- input schema ----------------------------------------------------------

def test_input_valid_example_passes():
    assert v.input_errors(_example("input_valid.json")) == []


def test_input_invalid_example_fails():
    errors = v.input_errors(_example("input_invalid.json"))
    assert errors
    joined = "\n".join(errors)
    for field in ("entity_type", "confidence_score", "features", "active_triggers"):
        assert field in joined


# --- output schema ---------------------------------------------------------

def test_output_valid_example_passes():
    out = v.validate(_example("output_valid.json"))
    assert out["json_valid"] is True
    assert out["intent_label"] == "mule"
    assert out["confidence_band"] == "high"
    assert v.output_errors(out) == []


def test_output_invalid_example_falls_back():
    out = v.validate(_example("output_invalid.json"))
    assert out["json_valid"] is False
    assert out["intent_label"] == v.UNKNOWN_INTENT
    assert out["reason_codes"] == [v.INVALID_CODE]
    assert out["recommended_action"] == "monitor"
    assert out["entity_id"] == "ACCOUNT:100245"
    assert v.output_errors(out) == []


def test_raw_string_and_garbage():
    good = (EXAMPLES / "output_valid.json").read_text(encoding="utf-8")
    assert v.validate(good)["json_valid"] is True
    bad = v.validate("{not json")
    assert bad["json_valid"] is False
    assert v.output_errors(bad) == []
    assert v.validate([1, 2])["json_valid"] is False


def test_band_is_set_from_confidence():
    obj = _example("output_valid.json")
    for confidence, expected in ((0.80, "high"), (0.79, "medium"), (0.50, "medium"), (0.49, "low")):
        obj["intent_confidence"] = confidence
        obj["confidence_band"] = "high"  # wrong on purpose; validate overwrites it
        assert v.validate(obj)["confidence_band"] == expected, confidence


def test_retry_calls_model_once_more():
    calls = []
    answers = [_example("output_invalid.json"), _example("output_valid.json")]

    def model():
        calls.append(1)
        return answers[len(calls) - 1]

    assert v.validate_with_retry(model)["json_valid"] is True
    assert len(calls) == 2


# --- YAMLs and the schema file agree ---------------------------------------

def test_schema_file_enums_match_yamls():
    on_disk = json.loads(v.OUTPUT_SCHEMA.read_text(encoding="utf-8"))
    assert on_disk == v.output_schema(), "run: python -m contract.validate --write-schema"


def test_action_rules_use_known_values():
    acts = v.actions()
    for rule in acts["rules"]:
        assert rule["intent"] == "*" or rule["intent"] in acts["intents"], rule
        assert rule["stage"] == "*" or rule["stage"] in acts["stages"], rule
        assert rule["band"] == "*" or rule["band"] in acts["bands"], rule
        assert rule["action"] in acts["actions"], rule
    last = acts["rules"][-1]
    assert (last["intent"], last["stage"], last["band"], last["action"]) == ("*", "*", "*", "monitor")


def test_action_lookup():
    assert v.action_for("mule", "cashout", "high") == "hold_or_review_high_risk_outbound_transfer"
    assert v.action_for("ato", "credential_testing", "medium") == "step_up_verification"
    assert v.action_for("benign_merchant_like", "benign_business_activity", "low") == "no_action"
    assert v.action_for("mule", "cashout", "low") == "monitor"


def test_reason_codes_are_well_formed():
    for code, spec in v.reason_codes().items():
        assert set(spec) == {"source", "field", "op", "threshold", "text"}, code
        assert spec["op"] in OPS, code
        assert spec["text"], code


def test_reason_codes_cover_mule_marks():
    config = Path(importlib.util.find_spec("patternlab.mule.etl").origin).parent / "config.py"
    text = config.read_text(encoding="utf-8")
    block = re.search(r"MARK_ORDER[^=]*=\s*\((.*?)\)", text, re.S).group(1)
    marks = re.findall(r'"([^"]+)"', block)
    mapped = {s["threshold"] for s in v.reason_codes().values() if s["source"] == "mule_result"}
    assert set(marks) == mapped


def test_reason_codes_cover_sequence_fields():
    fields = ("category", "amount", "hour", "day", "is_weekend", "time_delta", "country", "is_new_ben")
    mapped = {s["threshold"] for s in v.reason_codes().values() if s["source"] == "sequence_result"}
    assert {"sepagen_flagged"} | {f"{f}_surprise" for f in fields} == mapped


def test_reason_codes_cover_motif_codes():
    text = (ROOT / "motif/compile.py").read_text(encoding="utf-8")
    body = text[text.index("def _reason_codes"):text.index("def build_rows")]
    emitted = set(re.findall(r'codes\.append\("([^"]+)"\)', body))
    mapped = {s["threshold"] for s in v.reason_codes().values() if s["source"] == "motif"}
    assert emitted == mapped
