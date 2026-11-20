import unittest
from pathlib import Path

from patternlab.aml.graphtoken.schema import LogicalEdge, SchemaError, _resolve_target, load_jsonl


class SchemaTest(unittest.TestCase):
    def test_closest_amount_resolves_rounded_directions(self) -> None:
        edge = LogicalEdge("C2048", "C3929", 0.0, 91.84, 91.85, 0)
        self.assertEqual(
            _resolve_target({}, "C2048", 91.841839, [edge]),
            (0, "C2048", "C3929"),
        )
        self.assertEqual(
            _resolve_target({}, "C2048", 91.848, [edge]),
            (0, "C3929", "C2048"),
        )

    def test_equal_bidirectional_amounts_prefer_entity_as_source(self) -> None:
        edge = LogicalEdge("C2048", "C3929", 0.0, 25.24, 25.24, 0)
        self.assertEqual(
            _resolve_target({}, "C2048", 25.235382, [edge]),
            (0, "C2048", "C3929"),
        )

    def test_equally_close_directions_remain_ambiguous(self) -> None:
        edge = LogicalEdge("A", "B", 0.0, 91.84, 91.85, 0)
        with self.assertRaises(SchemaError):
            _resolve_target({}, "A", 91.845, [edge])

    def test_closest_match_preserves_entity_preference(self) -> None:
        edges = [
            LogicalEdge("A", "B", 0.0, 91.84, 91.85, 0),
            LogicalEdge("C", "D", 0.0, 91.841839, 0.0, 0),
        ]
        self.assertEqual(
            _resolve_target({}, "A", 91.841839, edges), (0, "A", "B")
        )

    def test_amount_outside_tolerance_is_not_selected(self) -> None:
        edge = LogicalEdge("A", "B", 0.0, 90.0, 0.0, 0)
        with self.assertRaises(SchemaError):
            _resolve_target({}, "A", 91.841839, [edge])

    def test_mirrored_roots_become_one_target_edge(self) -> None:
        path = Path(__file__).resolve().parents[1] / "data" / "example.jsonl"
        if not path.exists():
            self.skipTest("data/example.jsonl is not present")
        example = load_jsonl(path)[0]
        self.assertEqual(example.nodes, ("C1882", "C348"))
        self.assertEqual(len(example.edges), 1)
        self.assertTrue(example.edges[0].is_target)
        self.assertEqual(example.target_source, "C348")
        self.assertEqual(example.target_destination, "C1882")

    def test_parses_reason_confidence_and_optional_updates(self) -> None:
        from patternlab.aml.graphtoken.schema import parse_record

        record = {
            "source": "AMLNet",
            "entity_id": "C1",
            "trigger_id": "t-current",
            "input": {
                "tx": {
                    "amount": 10.0,
                    "inflow_chain": [["C1", [["C2", 0, 10.0, 0.0, []]]]],
                },
                "trigger": {"type": "TRANSFER", "category": "Food"},
            },
            "output": {
                "label": "layering",
                "reason": ["same_day_passthrough", "inflow_chain_hop"],
                "confidence": 0.9,
                "updates": {"t-prior": 0.9},
            },
        }
        example = parse_record(record)
        self.assertEqual(example.label, "layering")
        self.assertEqual(example.reason, ("same_day_passthrough", "inflow_chain_hop"))
        self.assertEqual(example.confidence, 0.9)
        self.assertEqual(example.updates, {"t-prior": 0.9})

    def test_rejects_string_reason(self) -> None:
        from patternlab.aml.graphtoken.schema import parse_record

        record = {
            "entity_id": "C1",
            "trigger_id": "t-current",
            "input": {
                "tx": {
                    "amount": 10.0,
                    "inflow_chain": [["C1", [["C2", 0, 10.0, 0.0, []]]]],
                },
                "trigger": {"type": "TRANSFER", "category": "Food"},
            },
            "output": {
                "label": "layering",
                "reason": "Same-day inflow is OMR 0.",
                "confidence": 0.9,
            },
        }
        with self.assertRaises(SchemaError):
            parse_record(record)

    def test_updates_may_be_omitted(self) -> None:
        from patternlab.aml.graphtoken.schema import parse_record

        record = {
            "entity_id": "C1",
            "trigger_id": "t-current",
            "input": {
                "tx": {
                    "amount": 10.0,
                    "inflow_chain": [["C1", [["C2", 0, 10.0, 0.0, []]]]],
                },
                "trigger": {"type": "TRANSFER", "category": "Food"},
            },
            "output": {
                "label": "benign_normal",
                "reason": ["not_same_day_passthrough", "velocity_within_ceiling"],
                "confidence": 0.95,
            },
        }
        example = parse_record(record)
        self.assertIsNone(example.updates)
        self.assertEqual(example.label, "benign_normal")

    def test_ignores_removed_high_risk_category(self) -> None:
        from patternlab.aml.graphtoken.constants import FEATURE_NAMES
        from patternlab.aml.graphtoken.schema import parse_record

        self.assertNotIn("high_risk_category", FEATURE_NAMES)
        record = {
            "entity_id": "C1",
            "trigger_id": "t-current",
            "input": {
                "tx": {
                    "amount": 10.0,
                    "high_risk_category": 1.0,
                    "inflow_chain": [["C1", [["C2", 0, 10.0, 0.0, []]]]],
                },
                "trigger": {"type": "TRANSFER", "category": "Food"},
            },
            "output": {"label": "benign_normal"},
        }
        example = parse_record(record)
        self.assertNotIn("high_risk_category", example.tx_features)


if __name__ == "__main__":
    unittest.main()
