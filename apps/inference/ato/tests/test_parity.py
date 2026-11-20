"""The production context must match the training context of the ATO graphToken project.

The same synthetic logins are run through the training path (``patternlab.ato.gnn.store.ingest`` on an
RBA-style CSV, then ``patternlab.ato.gnn.stages.context``) and through ``ETL.clickhouse.map_logins`` +
``ETL.context.build_context``. Memberships, tabular features and every graph tensor must be identical.

Training and production import the same ``patternlab-ato-gnn`` package, so only the context step differs.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

import numpy as np
import pandas as pd

ATO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ATO))


def synthetic(n: int = 900, seed: int = 0) -> pd.DataFrame:
    """RBA-style logins: shared IPs / UAs across accounts, failures, missing values, >k device types."""
    rng = np.random.default_rng(seed)
    start = pd.Timestamp("2026-06-01")
    offsets = np.sort(rng.choice(60 * 24 * 3600 * 1000, size=n, replace=False))
    users = rng.integers(0, 40, n)
    countries = np.array(["NO", "US", "DE", "BR", "-"])
    country = countries[rng.integers(0, 5, n)]
    rows = []
    for i in range(n):
        ip_pool = rng.integers(0, 6) + users[i] if rng.random() < 0.8 else rng.integers(0, 120)
        rows.append({
            "index": i,
            "Login Timestamp": (start + pd.Timedelta(milliseconds=int(offsets[i]))).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "User ID": f"{users[i]:06d}",
            "Round-Trip Time [ms]": "" if rng.random() < 0.6 else f"{rng.integers(200, 2000)}",
            "IP Address": f"10.0.{ip_pool // 250}.{ip_pool % 250}",
            "Country": country[i],
            "Region": "-" if rng.random() < 0.1 else f"R{rng.integers(0, 4)}",
            "City": "-" if rng.random() < 0.1 else f"C{rng.integers(0, 6)}",
            "ASN": f"{100000 + rng.integers(0, 15)}",
            "User Agent String": f"Mozilla/5.0 UA{(users[i] + rng.integers(0, 3)) % 25}",
            "Browser Name and Version": f"Chrome {rng.integers(60, 70)}.0",
            "OS Name and Version": f"iOS {rng.integers(10, 14)}.1",
            "Device Type": f"dev{rng.integers(0, 10)}",
            "Login Successful": "True" if rng.random() < 0.7 else "False",
            "Is Attack IP": "True" if rng.random() < 0.05 else "False",
            "Is Account Takeover": "False",
        })
    return pd.DataFrame(rows)


def as_clickhouse(csv: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """The same logins as the ClickHouse login table returns them (snake_case, UUID4 ids)."""
    ids = [str(uuid.UUID(int=(int(i) + 1) << 64, version=4)) for i in csv["index"]]
    raw = pd.DataFrame({
        "id": ids,
        "login_timestamp": pd.to_datetime(csv["Login Timestamp"]).dt.tz_localize("UTC"),
        "user_id": csv["User ID"],
        "round_trip_time_ms": pd.to_numeric(csv["Round-Trip Time [ms]"], errors="coerce"),
        "ip_address": csv["IP Address"],
        "country": csv["Country"],
        "region": csv["Region"],
        "city": csv["City"],
        "asn": csv["ASN"].astype(int),
        "user_agent_string": csv["User Agent String"],
        "browser_name_and_version": csv["Browser Name and Version"],
        "os_name_and_version": csv["OS Name and Version"],
        "device_type": csv["Device Type"],
        "login_successful": csv["Login Successful"] == "True",
        "is_attack_ip": csv["Is Attack IP"] == "True",
    })
    return raw, {lid: int(i) for lid, i in zip(ids, csv["index"])}


class ParityTest(unittest.TestCase):
    def test_production_context_matches_training(self):
        import polars as pl
        import torch

        from patternlab.ato.gnn.graph import GraphStore
        from patternlab.ato.gnn.stages import context as training_context
        from patternlab.ato.gnn.store import ingest
        from ETL.clickhouse import map_logins
        from ETL.context import CONTEXT_META, Bundle, build_context

        csv = synthetic()
        raw, row_of = as_clickhouse(csv)
        n_targets = 300
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # ---- training path
            csv.to_csv(tmp / "rba.csv", index=False)
            ingest(tmp / "rba.csv", tmp / "store")
            target_rows = np.arange(len(csv) - n_targets, len(csv))
            (tmp / "sample").mkdir()
            pl.DataFrame({
                "row_id": target_rows, "user": np.zeros(n_targets, dtype=np.int32),
                "label": np.zeros(n_targets, dtype=np.int8), "fold": np.zeros(n_targets, dtype=np.int8),
                "inner_val": np.zeros(n_targets, dtype=bool),
            }).write_parquet(tmp / "sample" / "sample.parquet")
            (tmp / "sample" / "meta.json").write_text(json.dumps({"max_rows": 0, "folds": 1}))
            training_context.main(["--store", str(tmp / "store"), "--sample", str(tmp / "sample"),
                                   "--out", str(tmp / "train_ctx")])

            # ---- production path; the bundle is what tools/export_bundle.py writes
            bundle_dir = tmp / "bundle"
            (bundle_dir / "vocab").mkdir(parents=True)
            meta = json.loads((tmp / "train_ctx" / "meta.json").read_text())
            (bundle_dir / CONTEXT_META).write_text(json.dumps(meta))
            for name in ("browser", "os", "device"):
                pl.read_parquet(tmp / "store" / "vocab" / f"{name}.parquet").filter(
                    pl.col("code") < meta["embed_vocab"][name]
                ).write_parquet(bundle_dir / "vocab" / f"{name}.parquet")
            frame = map_logins(raw)
            batch = frame.iloc[-n_targets:].reset_index(drop=True)
            info = build_context(batch, frame, Bundle(bundle_dir), tmp / "prod_ctx")
            self.assertEqual([row_of[x] for x in info["login_id"]], list(target_rows))

            train = GraphStore(tmp / "train_ctx")
            prod = GraphStore(tmp / "prod_ctx")
            np.testing.assert_array_equal(
                np.load(tmp / "train_ctx" / "target_features.npy"), np.load(tmp / "prod_ctx" / "target_features.npy")
            )
            np.testing.assert_array_equal(train.tab, prod.tab)
            np.testing.assert_array_equal(train.ptr, prod.ptr)
            for t in range(n_targets):
                a, b = train.build(t), prod.build(t)
                for key in a.node_types:
                    torch.testing.assert_close(a[key].x, b[key].x, rtol=0, atol=0, msg=f"{t} {key}")
                    if "vocab" in a[key]:
                        torch.testing.assert_close(a[key].vocab, b[key].vocab, msg=f"{t} {key} vocab")
                for key in a.edge_types:
                    torch.testing.assert_close(a[key].edge_index, b[key].edge_index, msg=f"{t} {key}")
            # the device vocabulary has more values than embedding slots, so "other" was exercised
            self.assertLess(meta["embed_vocab"]["device"], len(csv["Device Type"].unique()))


class ReservedCodeTest(unittest.TestCase):
    def test_embedded_values_keep_their_training_code_whatever_the_batch_frequency(self):
        import polars as pl

        from ETL.context import CONTEXT_META, Bundle, encode

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "vocab").mkdir()
            embed = {t: 0 for t in ("ip", "asn", "country", "region", "city", "ua", "browser", "os")}
            (root / CONTEXT_META).write_text(json.dumps({"embed_vocab": {**embed, "device": 2}}))
            pl.DataFrame({"value": ["desktop", "mobile"], "count": [9, 5], "code": [0, 1]}).with_columns(
                pl.col("code").cast(pl.Int32)
            ).write_parquet(root / "vocab" / "device.parquet")
            devices = ["mobile"] * 5 + ["tablet"] * 3 + ["bot"] * 2 + [None]
            frame = pl.DataFrame({
                "ts_ms": np.arange(len(devices)), "rtt": [None] * len(devices),
                "success": [True] * len(devices), "attack_ip": [False] * len(devices),
                "user": ["u"] * len(devices),
                **{t: [None] * len(devices) for t in embed}, "device": devices,
            }, schema_overrides={t: pl.String for t in (*embed, "device", "user")} | {"rtt": pl.Float32})
            store, vocabs = encode(frame, Bundle(root))
            # training codes for the embedded values, batch frequency for the rest (>= k = 2), -1 missing
            self.assertEqual(store["device"].to_list(), [1] * 5 + [2] * 3 + [3] * 2 + [-1])
            self.assertEqual(vocabs["device"]["code"].to_list(), [0, 1, 2, 3])
            self.assertEqual(vocabs["device"]["count"].to_list(), [0, 5, 3, 2])


if __name__ == "__main__":
    unittest.main()
