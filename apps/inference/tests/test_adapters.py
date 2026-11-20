"""Adapters that do not need ClickHouse or Postgres."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from motif.compile import build_rows
from mule.score import parse_verdict
from sequence.score import (
    _score_outbound,
    assign_novelty,
    country_type,
    events_from_frame,
    prepare,
    remittance_category,
)


class NoveltyTest(unittest.TestCase):
    def test_first_counterparty_is_novel_and_the_repeat_is_not(self):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        frame = pd.DataFrame(
            [
                {
                    "nameOrig": "ACCOUNT:1",
                    "nameDest": "ACCOUNT:9",
                    "timestamp": start,
                    "amount": 10,
                    "txn_id": "a",
                    "channel": "IMPS",
                    "type": "IMPS",
                },
                {
                    "nameOrig": "ACCOUNT:1",
                    "nameDest": "ACCOUNT:9",
                    "timestamp": start + timedelta(hours=1),
                    "amount": 20,
                    "txn_id": "b",
                    "channel": "IMPS",
                    "type": "IMPS",
                },
                {
                    "nameOrig": "ACCOUNT:1",
                    "nameDest": "",
                    "timestamp": start + timedelta(hours=2),
                    "amount": 5,
                    "txn_id": "c",
                    "channel": "UPI",
                    "type": "UPI",
                },
            ]
        )
        prepared = assign_novelty(events_from_frame(frame))
        outbound = prepared[prepared["direction"] == "out"].sort_values("ts")
        self.assertEqual(outbound["novelty"].tolist(), [1, 0, 2])


class SepagenMapTest(unittest.TestCase):
    def test_rails_and_categories_match_the_tokeniser(self):
        self.assertEqual(country_type("IMPS", "IMPS"), "domestic")
        self.assertEqual(country_type("SEPA", "CT"), "eu_cross_border")
        self.assertEqual(country_type("SWIFT", "WIRE"), "non_eu")
        self.assertEqual(remittance_category("SALA", "PACS"), "salary")
        self.assertEqual(remittance_category("", "IMPS"), "other")

    def test_checkpoint_scores_one_outbound_after_twenty_priors(self):
        try:
            import torch  # noqa: F401
        except ImportError:
            self.skipTest("torch is not installed")
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        rows = []
        for index in range(21):
            rows.append(
                {
                    "nameOrig": "ACCOUNT:1",
                    "nameDest": "ACCOUNT:9",
                    "timestamp": start + timedelta(days=index),
                    "amount": 40.0 + index,
                    "txn_id": f"t{index}",
                    "channel": "IMPS",
                    "type": "IMPS",
                    "category": "grocery",
                }
            )
        events = prepare(events_from_frame(pd.DataFrame(rows)))
        scored = _score_outbound(events, {"t20"})
        self.assertEqual(len(scored), 1)
        feature = next(iter(scored.values()))
        self.assertTrue(math.isfinite(feature["sequence_likelihood_score"]))
        self.assertAlmostEqual(
            feature["sequence_anomaly_score"],
            -feature["sequence_likelihood_score"],
        )
        self.assertIsInstance(feature["sequence_reason_codes"], list)


class MotifJoinTest(unittest.TestCase):
    def test_build_rows_uses_first_time_counterparty_and_step_outputs(self):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        rows = []
        for hour in range(5):
            rows.append(
                {
                    "nameOrig": "ACCOUNT:1",
                    "nameDest": "ACCOUNT:payroll",
                    "timestamp": start + timedelta(hours=hour),
                    "amount": 1000.0,
                    "txn_id": f"h{hour}",
                    "channel": "IMPS",
                    "type": "IMPS",
                    "txn_status": "SUCCESS",
                    "response_code": "00",
                }
            )
        rows.extend(
            [
                {
                    "nameOrig": "ACCOUNT:1",
                    "nameDest": "ACCOUNT:new",
                    "timestamp": start + timedelta(hours=6),
                    "amount": 20.0,
                    "txn_id": "t",
                    "channel": "IMPS",
                    "type": "IMPS",
                    "txn_status": "SUCCESS",
                    "response_code": "00",
                },
                {
                    "nameOrig": "ACCOUNT:1",
                    "nameDest": "ACCOUNT:new",
                    "timestamp": start + timedelta(hours=7),
                    "amount": 20000.0,
                    "txn_id": "L",
                    "channel": "IMPS",
                    "type": "IMPS",
                    "txn_status": "SUCCESS",
                    "response_code": "00",
                },
                {
                    "nameOrig": "ACCOUNT:payer",
                    "nameDest": "ACCOUNT:1",
                    "timestamp": start + timedelta(hours=7.5),
                    "amount": 18000.0,
                    "txn_id": "in",
                    "channel": "IMPS",
                    "type": "IMPS",
                    "txn_status": "SUCCESS",
                    "response_code": "00",
                },
                {
                    "nameOrig": "ACCOUNT:1",
                    "nameDest": "ACCOUNT:new",
                    "timestamp": start + timedelta(hours=8),
                    "amount": 16000.0,
                    "txn_id": "drain",
                    "channel": "IMPS",
                    "type": "IMPS",
                    "txn_status": "SUCCESS",
                    "response_code": "00",
                },
            ]
        )
        frame = pd.DataFrame(rows)
        batch = frame[frame["txn_id"].isin(["t", "L", "in", "drain"])]
        built = build_rows(
            batch,
            frame,
            labels={"drain": "mule"},
            mules={"ACCOUNT:1": {"call": "mule", "score": 0.8, "marks": ["fan_in"]}},
            sequences={
                "ACCOUNT:1": {
                    "sequence_anomaly_score": 1.5,
                    "sequence_likelihood_score": 0.2,
                    "reason_codes": ["new_or_unknown_counterparty"],
                }
            },
        )
        own = [row for row in built if row["entity_id"] == "ACCOUNT:1"]
        self.assertTrue(own)
        matched = [row for row in own if row["motif_id"] == "NEW_BENEFICIARY_TEST_THEN_DRAIN"]
        self.assertEqual(len(matched), 1)
        row = matched[0]
        self.assertEqual(row["intent_label"], "mule")
        self.assertEqual(row["tactic_stage"], "cashout")
        self.assertIn("new_beneficiary_then_drain", row["reason_codes"])
        self.assertIn("fan_in", row["reason_codes"])
        self.assertIn("new_or_unknown_counterparty", row["reason_codes"])
        self.assertEqual(row["start_event"], "new_beneficiary_payment")
        self.assertEqual(row["evidence"]["mule_score"], 0.8)


class MuleVerdictTest(unittest.TestCase):
    def test_parse_verdict_accepts_the_llama_json(self):
        text = '```json\n{"call":"mule","marks":["fan_in","not_a_mark"],"score":0.8}\n```'
        verdict = parse_verdict(text)
        self.assertEqual(verdict["call"], "mule")
        self.assertEqual(verdict["marks"], ["fan_in"])
        self.assertEqual(verdict["score"], 0.8)

    def test_parse_verdict_rejects_a_non_call(self):
        self.assertIsNone(parse_verdict('{"call":"unknown","marks":[],"score":0.2}'))


class CpuPredictTest(unittest.TestCase):
    def test_predict_without_cuda_keeps_the_programmatic_verdict(self):
        predict = ROOT / "mule" / "GraphToken" / "predict.py"
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / "in.jsonl"
            output = folder / "out.jsonl"
            source.write_text(
                json.dumps(
                    {
                        "account_id": "ACCOUNT:1",
                        "verdict": {"call": "unknown", "marks": ["fan_in"], "score": 0.4},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            env = {
                "PATH": "/usr/bin:/bin",
                "CUDA_VISIBLE_DEVICES": "",
            }
            completed = subprocess.run(
                [sys.executable, str(predict), "--input", str(source), "--output", str(output)],
                check=False,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            row = json.loads(output.read_text(encoding="utf-8"))
            self.assertFalse(row["model_scored"])
            self.assertEqual(row["verdict"]["marks"], ["fan_in"])
            self.assertEqual(row["verdict"]["call"], "unknown")


if __name__ == "__main__":
    unittest.main()
