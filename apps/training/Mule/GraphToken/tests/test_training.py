"""Class weighting survives batches of two."""

from __future__ import annotations

import unittest

import torch

from patternlab.mule.graphtoken.training import weighted_call_loss


class WeightingTests(unittest.TestCase):
    def test_weights_are_not_renormalized_per_batch(self) -> None:
        weights = torch.tensor([10.0, 0.5])
        logits = torch.zeros(2, 2)
        mixed = weighted_call_loss(logits, torch.tensor([0, 1]), weights)
        benign = weighted_call_loss(logits, torch.tensor([1, 1]), weights)
        # A batch holding a mule must weigh far more than one without.
        self.assertGreater(float(mixed / benign), 10.0)


if __name__ == "__main__":
    unittest.main()
