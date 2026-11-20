"""taxonomy.yaml must cover every label and code the four steps produce."""

from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import taxonomy  # noqa: E402
from motif.events import JOURNEYS  # noqa: E402

# The ETL sources ship in the patternlab-aml-etl / patternlab-mule-etl packages.
AML_ETL = Path(importlib.util.find_spec("patternlab.aml.etl").origin).parent
MULE_ETL = Path(importlib.util.find_spec("patternlab.mule.etl").origin).parent


def _tuple_of_strings(path: Path, name: str) -> list[str]:
    """Read a module-level tuple of strings without importing the module."""

    text = path.read_text(encoding="utf-8")
    block = re.search(rf"{name}[^=]*=\s*\((.*?)\)", text, re.S)
    assert block, f"{name} not found in {path}"
    return re.findall(r'"([^"]+)"', block.group(1))


class TaxonomyTest(unittest.TestCase):
    def setUp(self):
        self.data = taxonomy.load()

    def test_every_intent_model_label_maps(self):
        labels = json.loads((AML_ETL / "prompts/labels.json").read_text())["labels"]
        for label in labels:
            self.assertIsNotNone(taxonomy.intent_for_label(label), label)

    def test_old_spellings_still_map(self):
        for label in ("high_velocity_benign", "high-velocity benign", "benign normal"):
            self.assertEqual(
                taxonomy.intent_for_label(label),
                ("benign_merchant_like", "benign_business_activity"),
                label,
            )

    def test_intent_codes_match_the_vocabulary(self):
        spec = json.loads((AML_ETL / "prompts/reason_codes.json").read_text())
        ids = [code["id"] for code in spec["codes"]]
        self.assertEqual(ids, self.data["sources"]["intent"]["reason_codes"])

    def test_mule_codes_match_mark_order(self):
        marks = _tuple_of_strings(MULE_ETL / "config.py", "MARK_ORDER")
        self.assertEqual(marks, self.data["sources"]["mule"]["reason_codes"])

    def test_mule_call_maps(self):
        self.assertEqual(taxonomy.intent_for_mule_call("mule"), ("mule", "cashout"))
        self.assertEqual(taxonomy.intent_for_mule_call("not_mule"), (None, None))

    def test_sequence_codes_cover_the_eight_fields(self):
        fields = ("category", "amount", "hour", "day", "is_weekend", "time_delta", "country", "is_new_ben")
        codes = set(self.data["sources"]["sequence"]["reason_codes"])
        self.assertIn("sepagen_flagged", codes)
        for field in fields:
            self.assertIn(f"{field}_surprise", codes)

    def test_journeys_use_known_intents_and_stages(self):
        for _symbols, motif_id, intent, stage in JOURNEYS:
            self.assertIn(intent, self.data["intents"], motif_id)
            self.assertIn(stage, self.data["tactic_stages"], motif_id)

    def test_journey_symbols_have_a_stage(self):
        for symbols, motif_id, _intent, _stage in JOURNEYS:
            for symbol in symbols:
                self.assertIsNotNone(taxonomy.stage_for_symbol(symbol), f"{motif_id}: {symbol}")

    def test_ato_bands_match_the_model(self):
        text = (ROOT / "ato/inference/model.py").read_text(encoding="utf-8")
        found = re.findall(r'\(\s*([0-9.]+|math\.inf)\s*,\s*"(\w+)"\s*\)', text)
        model = {name: (math.inf if bound == "math.inf" else float(bound)) for bound, name in found}
        self.assertEqual(model, self.data["sources"]["ato"]["risk_bands"])


if __name__ == "__main__":
    unittest.main()
