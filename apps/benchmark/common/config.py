"""Paths, thresholds and split settings shared by every benchmark task.

Everything this package writes goes under ``benchmark/`` (``cache/`` and each
task's ``results/``). The parquet inputs in ``BuildingDataSet/OUTPUT`` are only read.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BENCH_DIR.parent
# Both can be pointed elsewhere (apps/discovery runs the same code on a customer extract).
# Read once at import, so set them before importing anything from common.
DATA_DIR = Path(os.environ.get("BENCHMARK_DATA_DIR") or REPO_DIR / "BuildingDataSet" / "OUTPUT")

TXN_PATH = DATA_DIR / "transactions.parquet"
TXN_LABELS_PATH = DATA_DIR / "txn_labels.parquet"
ACCOUNT_LABELS_PATH = DATA_DIR / "account_labels.parquet"

CACHE_DIR = Path(os.environ.get("BENCHMARK_CACHE_DIR") or BENCH_DIR / "cache")
TXN_DIR = CACHE_DIR / "txn"          # one .npy per column, rows sorted by time
EVENT_DIR = CACHE_DIR / "events"     # per-account event stream (CSR by account)
EDGE_DIR = CACHE_DIR / "edges"       # aggregated payer -> payee pairs
FEATURE_DIR = CACHE_DIR / "features"

MS_PER_HOUR = 3_600_000
MS_PER_DAY = 24 * MS_PER_HOUR

# Small categorical columns encoded to dense codes (vocab saved in cache/vocab.json).
CATEGORICAL_COLUMNS: tuple[str, ...] = (
    "partner",
    "txn_type",
    "category_purpose",
    "transfer_type",
    "channel",
    "local_instrument",
    "payee_account_type",
    "device_type",
    "typology",
)
# High-cardinality ids hashed to dense ints (-1 = missing).
ID_COLUMNS: tuple[str, ...] = ("device_id", "ip_address")


@dataclass(frozen=True)
class CashBands:
    """Reporting line and just-under split band, OMR (same numbers as training/*/ETL)."""

    reporting: float
    split_low: float
    split_high: float
    sequence_low: float


# training/AML/ETL/config.py: AUD bands * 0.27477, rounded to 10 OMR.
# training/Mule/ETL/config.py: USD bands * 384.49/1000.
CASH_BANDS: dict[str, CashBands] = {
    "AMLNET-2025": CashBands(reporting=2750.0, split_low=2340.0, split_high=2720.0, sequence_low=550.0),
    "PhantomLedger": CashBands(
        reporting=10_000 * 0.38449,
        split_low=8_500 * 0.38449,
        split_high=9_950 * 0.38449,
        sequence_low=2_000 * 0.38449,
    ),
}

# Same windows as training/AML/ETL/config.py (LOOKBACK_WINDOWS_DAYS) plus the 24h flow window.
LOOKBACK_DAYS: tuple[int, ...] = (7, 30, 90)
FLOW_DAYS: tuple[float, ...] = (1.0, 7.0, 30.0, 90.0)
# training/Mule/ETL/config.py SPANS.
ACCOUNT_SPANS: tuple[tuple[str, float], ...] = (("day", 1.0), ("week", 7.0), ("month", 30.0), ("quarter", 90.0))

BUSINESS_HOURS = (9, 17)


@dataclass
class SplitConfig:
    """Time split for transactions (per partner, by timestamp quantile)."""

    train_frac: float = 0.6
    val_frac: float = 0.2
    # Uniform negative samples per split; positives are always kept in full.
    neg_per_split: dict[str, int] = field(
        default_factory=lambda: {"train": 400_000, "val": 200_000, "test": 200_000}
    )
    seed: int = 7


@dataclass
class IsoConfig:
    """Isomorphism layer (He et al., IEEE Intelligent Systems 2021) settings."""

    # Local transaction window around the doubtful transaction / account.
    window_before_days: float = 14.0
    window_after_days: float = 7.0
    # Neighborhood caps (training/AML/ETL network_max_children = 5).
    hop1_children: int = 6
    hop2_children: int = 3
    max_nodes: int = 24
    # Connected induced subgraphs tried per template size.
    subsets_per_size: int = 96
    # Doubt gate: smallest validation threshold reaching this recall,
    # but never sending more than ``max_gate_frac`` of scored items to the layer.
    gate_recall: float = 0.95
    max_gate_frac: float = 0.05
    workers: int = 16
