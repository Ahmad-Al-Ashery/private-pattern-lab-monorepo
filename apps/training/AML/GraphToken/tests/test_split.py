import unittest

from tools.split_jsonl import allocate_counts, split_records, stratum_for_labels


class SplitJsonlTest(unittest.TestCase):
    def test_stratum_uses_rarest_label(self) -> None:
        self.assertEqual(
            stratum_for_labels({"benign_normal", "integration", "layering"}),
            "integration",
        )
        self.assertEqual(stratum_for_labels({"benign_normal"}), "benign_normal")

    def test_allocate_keeps_train_examples(self) -> None:
        counts = allocate_counts(54, 0.1, 0.1)
        self.assertEqual(sum(counts.values()), 54)
        self.assertGreater(counts["train"], 0)
        self.assertGreater(counts["validation"], 0)
        self.assertGreater(counts["test"], 0)

    def test_entities_stay_in_one_split_and_labels_appear(self) -> None:
        records = []
        for index in range(20):
            records.append(
                {
                    "entity_id": f"E{index}",
                    "output": {"label": "benign_normal"},
                }
            )
        for index in range(10):
            records.append(
                {
                    "entity_id": f"I{index}",
                    "output": {"label": "integration"},
                }
            )
            records.append(
                {
                    "entity_id": f"I{index}",
                    "output": {"label": "benign_normal"},
                }
            )
        splits = split_records(records, 0.2, 0.2, seed=42)
        entity_to_split = {}
        for split, rows in splits.items():
            for record in rows:
                entity_id = record["entity_id"]
                if entity_id in entity_to_split:
                    self.assertEqual(entity_to_split[entity_id], split)
                entity_to_split[entity_id] = split
        for split, rows in splits.items():
            labels = {record["output"]["label"] for record in rows}
            self.assertIn("integration", labels)
            self.assertIn("benign_normal", labels)


if __name__ == "__main__":
    unittest.main()
