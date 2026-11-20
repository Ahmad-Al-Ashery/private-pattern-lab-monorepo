"""Account JSON contract, verdict text, and stratified splits."""

from __future__ import annotations

import math
import unittest

from patternlab.mule.graphtoken.constants import (
    ACTIVITY_KEYS,
    EDGE_FEATURE_DIM,
    FEATURE_NAMES,
    FEATURE_WINDOWS,
    NODE_FEATURE_DIM,
    SPANS,
)
from patternlab.mule.graphtoken.graph import build_pyg_graph
from patternlab.mule.graphtoken.output import model_output, parse_generated_output, target_text
from patternlab.mule.graphtoken.schema import SchemaError, parse_record
from patternlab.mule.graphtoken.split import split_records


def _window() -> dict[str, float]:
    return {key: 0.0 for key in ACTIVITY_KEYS}


def _record(account_id: str, call: str) -> dict:
    return {
        "origin": "PhantomLedger",
        "account_id": account_id,
        "observed_through": "2024-01-09T18:00:00",
        "signals": {
            "span": list(SPANS),
            "activity": {span: _window() for span in SPANS},
            "graph_stats": {
                "neighbor_degree": 1,
                "bridge_score": 0.0,
                "cluster_score": 0.0,
            },
            "endpoints": {
                "device_count": 1,
                "ip_count": 1,
                "shared_device_accounts": 0,
                "shared_ip_accounts": 0,
                "multi_shared_accounts": 0,
            },
            "neighborhood": {
                "devices": [
                    {"device_id": "D1", "payment_count": 1, "other_accounts": 0}
                ],
                "addresses": [
                    {"ip": "1.1.1.1", "payment_count": 1, "other_accounts": 0}
                ],
                "accounts": [],
            },
        },
        "verdict": {
            "call": call,
            "marks": ["no_pass_through", "unique_device"],
            "score": 0.95,
        },
    }


class SchemaTests(unittest.TestCase):
    def test_parses_account_record(self) -> None:
        example = parse_record(_record("A1", "not_mule"))
        self.assertEqual(example.account_id, "A1")
        self.assertEqual(example.call, "not_mule")
        self.assertEqual(example.marks, ("no_pass_through", "unique_device"))
        self.assertEqual(len(example.signals), len(FEATURE_NAMES))
        self.assertEqual(
            FEATURE_WINDOWS, ("day", "week", "month", "quarter", "endpoints")
        )

    def test_rejects_digit_mark(self) -> None:
        record = _record("A1", "mule")
        record["verdict"]["marks"] = ["pass_through", "amount_10"]
        with self.assertRaises(SchemaError):
            parse_record(record)


class GraphTests(unittest.TestCase):
    def _linked_record(self) -> dict:
        record = _record("A1", "mule")
        neighborhood = record["signals"]["neighborhood"]
        neighborhood["devices"][0]["other_accounts"] = 2
        neighborhood["addresses"][0]["other_accounts"] = 1
        neighborhood["accounts"] = [
            {"account_id": "A2", "via_devices": ["D1"], "via_addresses": ["1.1.1.1"]},
            {"account_id": "A3", "via_devices": ["D1"], "via_addresses": []},
        ]
        return record

    def test_linked_accounts_close_cycles(self) -> None:
        graph = build_pyg_graph(parse_record(self._linked_record()))
        # Subject, D1, 1.1.1.1, A2, A3.
        self.assertEqual(graph.num_nodes, 5)
        self.assertEqual(graph.x.shape[1], NODE_FEATURE_DIM)
        self.assertEqual(graph.edge_attr.shape[1], EDGE_FEATURE_DIM)
        # Two subject edges and three second-hop edges, both directions each.
        self.assertEqual(graph.edge_index.shape[1], 10)
        self.assertEqual(int(graph.edge_attr[:, 2].sum()), 6)
        self.assertEqual(graph.x[:, 1].tolist(), [0.0, 0.0, 0.0, 1.0, 1.0])
        self.assertAlmostEqual(float(graph.x[3, 5]), math.log1p(2), places=5)
        self.assertAlmostEqual(float(graph.x[1, 4]), math.log1p(2), places=5)

    def test_empty_neighborhood_is_a_self_loop(self) -> None:
        record = _record("A1", "not_mule")
        record["signals"]["neighborhood"] = {"devices": [], "addresses": [], "accounts": []}
        graph = build_pyg_graph(parse_record(record))
        self.assertEqual(graph.num_nodes, 1)
        self.assertEqual(graph.edge_index.tolist(), [[0], [0]])

    def test_rejects_link_through_unknown_endpoint(self) -> None:
        record = self._linked_record()
        record["signals"]["neighborhood"]["accounts"][1]["via_devices"] = ["D9"]
        with self.assertRaises(SchemaError):
            parse_record(record)


class OutputTests(unittest.TestCase):
    def test_target_is_call_marks_score(self) -> None:
        text = target_text("mule", ["fan_in", "shared_device"], 0.9)
        parsed = parse_generated_output(text)
        self.assertEqual(parsed["call"], "mule")
        self.assertEqual(parsed["marks"], ["fan_in", "shared_device"])
        self.assertEqual(set(parsed), {"call", "marks", "score"})

    def test_digit_marks_are_dropped(self) -> None:
        cleaned = model_output("mule", ["fan_in", "velocity_30"], 0.5)
        self.assertEqual(cleaned["marks"], ["fan_in"])


class SplitTests(unittest.TestCase):
    def test_each_account_lands_in_one_split(self) -> None:
        records = [_record(f"M{i}", "mule") for i in range(6)]
        records += [_record(f"N{i}", "not_mule") for i in range(20)]
        grouped = split_records(
            records, validation_fraction=0.2, test_fraction=0.2, seed=1
        )
        seen = []
        for rows in grouped.values():
            seen.extend(row["account_id"] for row in rows)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(sum(len(rows) for rows in grouped.values()), len(records))
        mule_splits = {
            row["account_id"]: name
            for name, rows in grouped.items()
            for row in rows
            if row["verdict"]["call"] == "mule"
        }
        self.assertEqual(len(mule_splits), 6)

    def test_pre_onset_snapshot_follows_its_mule(self) -> None:
        records = [_record(f"M{i}", "mule") for i in range(6)]
        records += [_record(f"M{i}", "not_mule") for i in range(6)]
        records += [_record(f"N{i}", "not_mule") for i in range(20)]
        grouped = split_records(
            records, validation_fraction=0.2, test_fraction=0.2, seed=1
        )
        splits_by_account: dict[str, set[str]] = {}
        for name, rows in grouped.items():
            for row in rows:
                splits_by_account.setdefault(row["account_id"], set()).add(name)
        self.assertTrue(all(len(names) == 1 for names in splits_by_account.values()))
        self.assertEqual(sum(len(rows) for rows in grouped.values()), len(records))
        mule_test = [row for row in grouped["test"] if row["account_id"].startswith("M")]
        self.assertEqual(len(mule_test), 2)


if __name__ == "__main__":
    unittest.main()
