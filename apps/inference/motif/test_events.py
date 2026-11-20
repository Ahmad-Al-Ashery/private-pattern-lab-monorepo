"""Journey rules, including first-time counterparty as the new beneficiary."""

from datetime import datetime, timedelta, timezone

import unittest

from motif.events import Payment, match_journey, symbolize


def _at(hours: float, amount: float, direction: str, counterparty: str, **kwargs) -> Payment:
    return Payment(
        ts=datetime(2026, 9, 1, tzinfo=timezone.utc) + timedelta(hours=hours),
        amount=amount,
        direction=direction,
        counterparty_id=counterparty,
        **kwargs,
    )


class SymbolizeTest(unittest.TestCase):
    def test_first_counterparty_is_new_beneficiary_and_the_repeat_is_not(self):
        payments = [
            _at(0, 1000, "out", "ACCOUNT:known"),
            _at(1, 40, "out", "ACCOUNT:fresh"),
            _at(2, 40, "out", "ACCOUNT:fresh"),
        ]
        episodes = symbolize(payments)
        self.assertEqual(len(episodes), 1)
        sequence = episodes[0].sequence
        self.assertEqual(sequence.count("new_beneficiary_payment"), 2)
        self.assertEqual(sequence[0], "new_beneficiary_payment")
        self.assertEqual(sequence[1], "new_beneficiary_payment")
        self.assertNotIn("new_beneficiary_payment", sequence[2:])

    def test_test_then_drain_matches_the_known_motif(self):
        history = [_at(hour, 1000, "out", "ACCOUNT:payroll") for hour in range(0, 5)]
        payments = history + [
            _at(6, 20, "out", "ACCOUNT:new"),
            _at(7, 20000, "out", "ACCOUNT:new"),
            _at(7.5, 18000, "in", "ACCOUNT:payer"),
            _at(8, 16000, "out", "ACCOUNT:new"),
        ]
        episodes = symbolize(payments)
        sequence = episodes[-1].sequence
        self.assertIn("new_beneficiary_payment", sequence)
        self.assertIn("small_test_transfer", sequence)
        self.assertIn("large_transfer", sequence)
        self.assertIn("account_drain", sequence)
        motif_id, intent, stage = match_journey(sequence)
        self.assertEqual(motif_id, "NEW_BENEFICIARY_TEST_THEN_DRAIN")
        self.assertEqual(intent, "mule")
        self.assertEqual(stage, "cashout")

    def test_gap_over_72_hours_starts_a_new_episode(self):
        payments = [
            _at(0, 10, "out", "ACCOUNT:a"),
            _at(80, 10, "out", "ACCOUNT:b"),
        ]
        episodes = symbolize(payments)
        self.assertEqual(len(episodes), 2)
        self.assertEqual(episodes[1].sequence, ["new_beneficiary_payment"])


if __name__ == "__main__":
    unittest.main()
