"""Window math, account record shape, and onset labels."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from patternlab.mule.etl.config import ProfileConfig
from patternlab.mule.etl.extract import (
    Payment,
    extract_profiles,
    profile_account,
    scan_payments,
    select_account_ids,
)
from patternlab.mule.etl.jsonl import keep_index, profile_to_record
from patternlab.mule.etl.programmatic_reason import build_marks

import pandas as pd


def _ns(text: str) -> int:
    stamp = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return int(stamp.timestamp() * 1_000_000_000)


def _ms(text: str) -> int:
    return _ns(text) // 1_000_000


def _transaction(
    seq: int,
    source: str,
    destination: str,
    amount: float,
    ts: str,
    device_id: str | None = None,
    ip_id: str | None = None,
) -> dict:
    return {
        "event_seq": seq,
        "src_account": source,
        "dst_account": destination,
        "amount": amount,
        "event_ts_ms": _ms(ts),
        "device_id": device_id,
        "ip_id": ip_id,
    }


class ProfileTests(unittest.TestCase):
    def test_day_window_pass_through(self) -> None:
        account = "A0000000001"
        payments = [
            Payment(
                1,
                _ns("2024-01-09 12:00:00"),
                100.0,
                "A0000000002",
                False,
                "D1",
                "1.1.1.1",
            ),
            Payment(
                2, _ns("2024-01-09 18:00:00"), 80.0, "XO00000001", True, "D1", "1.1.1.1"
            ),
        ]
        devices = {"D1": {account, "A0000000009"}}
        profile = profile_account(
            account,
            "mule",
            payments,
            [("D1", 2)],
            [("1.1.1.1", 2)],
            devices,
            {"1.1.1.1": {account}},
            ProfileConfig(),
        )
        day = profile.activity["day"]
        self.assertEqual(day["inbound_payments"], 1)
        self.assertEqual(day["outbound_payments"], 1)
        self.assertAlmostEqual(day["money_in"], 100.0)
        self.assertAlmostEqual(day["money_out"], 80.0)
        self.assertAlmostEqual(day["pass_through"], 0.8)
        self.assertEqual(profile.endpoints["shared_device_accounts"], 1)
        marks = build_marks(profile)
        self.assertIn("pass_through", marks)
        self.assertIn("rapid_forward", marks)
        self.assertIn("shared_device", marks)
        self.assertNotIn("external_sink", marks)
        self.assertIn("short_history", marks)
        for mark in marks:
            self.assertNotRegex(mark, r"\d")

    def test_record_keys_are_account_schema(self) -> None:
        profile = profile_account("A1", "not_mule", [], [], [], {}, {}, ProfileConfig())
        record = profile_to_record(profile)
        self.assertEqual(
            set(record),
            {"origin", "account_id", "observed_through", "signals", "verdict"},
        )
        self.assertEqual(
            set(record["signals"]),
            {"span", "activity", "graph_stats", "endpoints", "neighborhood"},
        )
        self.assertEqual(
            set(record["signals"]["neighborhood"]),
            {"devices", "addresses", "accounts"},
        )
        self.assertEqual(set(record["verdict"]), {"call", "marks", "score"})
        self.assertEqual(record["verdict"]["call"], "not_mule")
        self.assertIn("no_pass_through", record["verdict"]["marks"])
        self.assertIn("unique_device", record["verdict"]["marks"])
        self.assertNotIn("input", record)
        self.assertNotIn("tx", record)

    def test_capped_sample_includes_both_calls(self) -> None:
        labels = pd.DataFrame(
            {
                "account_id": [f"A{i}" for i in range(10)],
                "is_mule": [1, 1, 1] + [0] * 7,
            }
        )
        chosen = select_account_ids(labels, 4, seed=3)
        flags = dict(zip(labels["account_id"], labels["is_mule"]))
        self.assertEqual(len(chosen), 4)
        self.assertEqual(sum(flags[item] == 0 for item in chosen), 1)
        self.assertGreaterEqual(sum(flags[item] == 1 for item in chosen), 1)

    def test_endpoints_follow_the_sender(self) -> None:
        rows = pd.DataFrame(
            [
                _transaction(1, "A1", "A2", 10.0, "2024-01-01 00:00:00", "D1", "I1"),
                _transaction(2, "A9", "A8", 5.0, "2024-01-02 00:00:00", "D1", "I1"),
                _transaction(3, "A2", "A1", 7.0, "2024-01-03 00:00:00", "D2", "I2"),
                _transaction(4, "A1", "A2", 3.0, "2024-01-04 00:00:00"),
            ]
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transactions.parquet"
            rows.to_parquet(path, index=False)
            payments, device_rows, ip_rows, device_accounts, ip_accounts = scan_payments(
                path, {"A1"}, chunk_size=10
            )
        self.assertEqual(len(payments["A1"]), 3)
        self.assertEqual(payments["A1"][0].ts_ns, _ns("2024-01-01 00:00:00"))
        self.assertEqual(payments["A1"][-1].device_id, "")
        self.assertEqual(sorted(device_rows["A1"]), [("D1", 1)])
        self.assertEqual(sorted(ip_rows["A1"]), [("I1", 1)])
        self.assertEqual(set(device_accounts["D1"]), {"A1", "A9"})
        self.assertEqual(set(ip_accounts["I1"]), {"A1", "A9"})
        self.assertEqual(device_accounts["D1"]["A9"], _ns("2024-01-02 00:00:00"))
        self.assertNotIn("A1", device_accounts["D2"])


class LinkedAccountTests(unittest.TestCase):
    def test_accounts_on_rare_endpoints_rank_first(self) -> None:
        # R1 alone shares the rare D2. N3 shares only a crowded IP.
        device_accounts = {"D1": {"A1", "R1", "N1", "N2"}, "D2": {"A1", "R1"}}
        ip_accounts = {"I1": {"A1", "R1", "N2"}, "I2": {"A1", "N3", "N4", "N5", "N6"}}
        profile = profile_account(
            "A1",
            "mule",
            [],
            [("D1", 3), ("D2", 1)],
            [("I1", 2), ("I2", 1)],
            device_accounts,
            ip_accounts,
            ProfileConfig(max_linked_accounts=2),
        )
        self.assertEqual(
            profile.accounts,
            [
                {"account_id": "R1", "via_devices": ["D1", "D2"], "via_addresses": ["I1"]},
                {"account_id": "N2", "via_devices": ["D1"], "via_addresses": ["I1"]},
            ],
        )
        self.assertEqual(profile.endpoints["multi_shared_accounts"], 2)
        self.assertEqual(profile.endpoints["shared_device_accounts"], 3)
        self.assertGreater(profile.graph_stats["cluster_score"], 0)
        self.assertLess(profile.graph_stats["bridge_score"], 1)


class OnsetTests(unittest.TestCase):
    def _profiles(self, undersample: int | None = None) -> list:
        labels = pd.DataFrame(
            {
                "account_id": ["M1", "M2", "M3", "N1", "X1"],
                "account_type": ["deposit", "deposit", "deposit", "deposit", "unknown"],
                "is_external": [False, False, False, False, True],
                "is_mule": [1, 1, 1, 0, 0],
                "mule_ring_id": [3, 3, 4, -1, -1],
                "onset_ts_ms": [
                    float(_ms("2024-03-01 00:00:00")),
                    float(_ms("2024-03-01 00:00:00")),
                    None,
                    None,
                    None,
                ],
            }
        )
        rows = pd.DataFrame(
            [
                # M1 is active on both sides of onset. M3 joins its device after onset.
                _transaction(1, "N1", "M1", 50.0, "2024-01-10 10:00:00", "DN", "IN"),
                _transaction(2, "M1", "X1", 20.0, "2024-02-20 10:00:00", "DM", "IM"),
                _transaction(3, "X1", "M1", 900.0, "2024-03-02 10:00:00"),
                _transaction(4, "M1", "X1", 880.0, "2024-03-02 12:00:00", "DM", "IM"),
                _transaction(7, "M3", "X1", 60.0, "2024-03-03 10:00:00", "DM", "IM"),
                # M2 is never active after onset.
                _transaction(5, "M2", "N1", 30.0, "2024-02-01 10:00:00"),
                # M3 has no onset.
                _transaction(6, "M3", "X1", 40.0, "2024-01-05 10:00:00"),
            ]
        )
        with tempfile.TemporaryDirectory() as folder:
            labels_path = Path(folder) / "accounts_labels.parquet"
            transactions_path = Path(folder) / "transactions.parquet"
            labels.to_parquet(labels_path, index=False)
            rows.to_parquet(transactions_path, index=False)
            return extract_profiles(labels_path, transactions_path, config=ProfileConfig())

    def test_pre_onset_history_is_not_mule(self) -> None:
        profiles = self._profiles()
        summary = [(item.account_id, item.call, item.pre_onset) for item in profiles]
        self.assertEqual(
            summary,
            [
                ("M1", "not_mule", True),
                ("M1", "mule", False),
                ("M2", "not_mule", False),
                ("M3", "mule", False),
                ("N1", "not_mule", False),
            ],
        )
        before, after = profiles[0], profiles[1]
        self.assertEqual(before.observed_through, "2024-02-20T10:00:00")
        self.assertEqual(before.activity["quarter"]["inbound_payments"], 1)
        self.assertEqual(before.activity["quarter"]["outbound_payments"], 1)
        self.assertEqual(after.observed_through, "2024-03-02T12:00:00")
        self.assertEqual(after.activity["quarter"]["inbound_payments"], 2)
        self.assertEqual(after.activity["quarter"]["outbound_payments"], 2)
        self.assertEqual(before.devices, [{"device_id": "DM", "payment_count": 1, "other_accounts": 0}])
        self.assertEqual(before.endpoints["shared_device_accounts"], 0)
        self.assertEqual(after.devices, [{"device_id": "DM", "payment_count": 2, "other_accounts": 1}])
        self.assertEqual(after.endpoints["shared_ip_accounts"], 1)
        self.assertIn("unique_device", build_marks(before))
        self.assertIn("shared_device", build_marks(after))
        self.assertEqual(before.accounts, [])
        self.assertEqual(
            after.accounts,
            [{"account_id": "M3", "via_devices": ["DM"], "via_addresses": ["IM"]}],
        )
        self.assertEqual(after.endpoints["multi_shared_accounts"], 1)
        self.assertGreater(after.graph_stats["cluster_score"], 0)

    def test_undersampling_keeps_pre_onset_snapshot(self) -> None:
        profiles = self._profiles()
        kept = keep_index(profiles, 0, seed=7)
        self.assertEqual(
            sorted((profiles[i].account_id, profiles[i].call) for i in kept),
            [("M1", "mule"), ("M1", "not_mule"), ("M3", "mule")],
        )


if __name__ == "__main__":
    unittest.main()
