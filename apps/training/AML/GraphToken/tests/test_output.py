import unittest

from patternlab.aml.graphtoken.output import (
    build_updates,
    model_output,
    parse_generated_output,
    target_text,
)


class OutputFormatTest(unittest.TestCase):
    def test_omits_empty_updates(self) -> None:
        payload = model_output(
            "layering",
            ["same_day_passthrough", "inflow_chain_hop"],
            0.9,
        )
        self.assertEqual(
            payload,
            {
                "label": "layering",
                "reason": ["same_day_passthrough", "inflow_chain_hop"],
                "confidence": 0.9,
            },
        )
        self.assertNotIn("updates", payload)

    def test_keeps_nonempty_updates(self) -> None:
        payload = model_output(
            "layering",
            ["same_day_passthrough"],
            0.9,
            {"ef1f29ea-2b8f-4720-b73a-97700c799b8a": 0.9},
        )
        self.assertEqual(
            payload["updates"],
            {"ef1f29ea-2b8f-4720-b73a-97700c799b8a": 0.9},
        )

    def test_parses_python_dict_text(self) -> None:
        text = (
            "{'label': 'layering', "
            "'reason': ['same_day_passthrough', 'inflow_chain_hop'], "
            "'confidence': 0.9}"
        )
        parsed = parse_generated_output(text)
        self.assertEqual(parsed["label"], "layering")
        self.assertEqual(parsed["reason"], ["same_day_passthrough", "inflow_chain_hop"])
        self.assertEqual(parsed["confidence"], 0.9)

    def test_parses_json_target_text(self) -> None:
        text = target_text(
            "structuring",
            ["amount_in_split_band", "structuring_indicator_raised"],
            0.7,
        )
        parsed = parse_generated_output(text)
        self.assertEqual(parsed["label"], "structuring")
        self.assertEqual(
            parsed["reason"],
            ["amount_in_split_band", "structuring_indicator_raised"],
        )
        self.assertEqual(parsed["confidence"], 0.7)
        self.assertNotIn("updates", parsed)

    def test_rebuilds_prior_aml_updates(self) -> None:
        self.assertIsNone(build_updates(["t1"], "benign_normal", 0.95))
        self.assertEqual(
            build_updates(["t1", "t2"], "layering", 0.9),
            {"t1": 0.9, "t2": 0.9},
        )


if __name__ == "__main__":
    unittest.main()
