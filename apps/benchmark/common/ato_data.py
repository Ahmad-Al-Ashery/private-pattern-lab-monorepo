"""ATO (account takeover) data: the RBA login dataset as encoded by training/ATO.

Read only, never written:
  training/ATO/data/store/store.parquet       31.3M logins, integer-coded columns
  training/ATO/data/reorder/overrides.parquet ATO timestamp rewrite used by the training run
                                              (70% mid/end of history, 30% dormant first login)

Excluded on purpose, never loaded: Round-Trip Time (``rtt``), Country, Region,
City and Is Attack IP (``attack_ip``). IP addresses are used only as graph
nodes (who connects through them), never by value: ip codes are opaque ids
with no embedding and no address-derived feature. ASN is treated the same way.

Sampling and folds are a port of training/ATO/atognn/sampling.py (same seed,
so the same 2,000,117 analysed logins and the same user-grouped folds):
2M random successful logins + every successful ATO login; 5 folds grouped by
user; 10% of users per fold held out as inner validation.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from functools import cached_property

import numpy as np
import polars as pl

from .config import BENCH_DIR, CACHE_DIR, REPO_DIR

log = logging.getLogger("ato_data")

ATO_TRAIN_DIR = REPO_DIR / "training" / "ATO" / "data"
STORE_PATH = ATO_TRAIN_DIR / "store" / "store.parquet"
OVERRIDES_PATH = ATO_TRAIN_DIR / "reorder" / "overrides.parquet"
TRAIN_SAMPLE_PATH = ATO_TRAIN_DIR / "sample" / "sample.parquet"

ATO_CACHE = CACHE_DIR / "ato"
ATO_RESULTS = BENCH_DIR / "ATO" / "results"

EXCLUDED_COLUMNS = ("rtt", "country", "region", "city", "attack_ip")
USED_CODES = ("user", "ip", "asn", "ua", "browser", "os", "device")
SEED = 42
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS


@dataclass(frozen=True)
class SampleConfig:
    n_rows: int = 2_000_000
    folds: int = 5
    val_size: float = 0.1
    seed: int = SEED


# ---------------------------------------------------------------------------
# sampling (port of training/ATO/atognn/sampling.py)
# ---------------------------------------------------------------------------
def _rba_sample(labels, eligible, n_rows, rng):
    pool = np.flatnonzero(eligible)
    picked = pool if n_rows <= 0 or n_rows >= len(pool) else rng.choice(pool, size=n_rows, replace=False)
    return np.sort(np.union1d(picked, np.flatnonzero(labels & eligible)))


def _group_positive(labels, groups):
    uniq, inv = np.unique(groups, return_inverse=True)
    positive = np.zeros(len(uniq), dtype=bool)
    positive[inv[labels.astype(bool)]] = True
    return positive, inv


def _assign_folds(labels, groups, n_folds, rng):
    positive, inv = _group_positive(labels, groups)
    fold = np.zeros(len(positive), dtype=np.int8)
    offset = 0
    for cls in (True, False):
        ids = rng.permutation(np.flatnonzero(positive == cls))
        fold[ids] = (np.arange(len(ids)) + offset) % n_folds
        offset += len(ids)
    return fold[inv]


def _inner_validation(labels, groups, val_size, rng):
    positive, inv = _group_positive(labels, groups)
    flag = np.zeros(len(positive), dtype=bool)
    for cls in (True, False):
        ids = rng.permutation(np.flatnonzero(positive == cls))
        flag[ids[: int(round(len(ids) * val_size))]] = True
    return flag[inv]


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------
def prepare(reorder: bool = True, cfg: SampleConfig = SampleConfig()) -> None:
    """Write cache/ato/<variant>/: one .npy per column (rows in store order) + targets.parquet."""

    out = ATO_CACHE / ("reorder" if reorder else "original")
    if (out / "targets.parquet").exists():
        return
    t0 = time.time()
    cols = ["row_id", "ts_ms", "success", "ato", *USED_CODES]
    lf = pl.scan_parquet(STORE_PATH).select(cols)  # excluded columns are never read
    if reorder:
        new = pl.scan_parquet(OVERRIDES_PATH).select("row_id", "ts_ms_new")
        lf = lf.join(new, on="row_id", how="left").with_columns(pl.coalesce("ts_ms_new", "ts_ms").alias("ts_ms")).drop("ts_ms_new")
    df = lf.sort("row_id").collect()
    assert np.array_equal(df["row_id"].to_numpy(), np.arange(len(df))), "store row_id must be 0..n-1"
    out.mkdir(parents=True, exist_ok=True)
    ts = df["ts_ms"].to_numpy().astype(np.int64)
    np.save(out / "ts_rel.npy", ts - ts.min())
    np.save(out / "ts_min.npy", np.array([ts.min()], dtype=np.int64))
    np.save(out / "success.npy", df["success"].to_numpy().astype(bool))
    labels = df["ato"].to_numpy().astype(bool)
    np.save(out / "ato.npy", labels)
    for c in USED_CODES:
        np.save(out / f"{c}.npy", df[c].to_numpy().astype(np.int32))

    # same sample + folds as training/ATO (stage "sample", --targets success --split-by user)
    rng = np.random.default_rng(cfg.seed)
    eligible = df["success"].to_numpy()
    picked = _rba_sample(labels, eligible, cfg.n_rows, rng)
    y = labels[picked].astype(np.int8)
    groups = df["user"].to_numpy()[picked]
    fold = _assign_folds(y, groups, cfg.folds, rng)
    inner_val = _inner_validation(y, groups, cfg.val_size, rng)
    targets = pl.DataFrame({"row": picked.astype(np.int64), "user": groups, "label": y, "fold": fold, "inner_val": inner_val})
    targets.write_parquet(out / "targets.parquet")
    same = None
    if TRAIN_SAMPLE_PATH.exists():
        ref = pl.read_parquet(TRAIN_SAMPLE_PATH)
        same = bool(
            len(ref) == len(targets)
            and np.array_equal(ref["row_id"].to_numpy(), picked)
            and np.array_equal(ref["fold"].to_numpy(), fold)
            and np.array_equal(ref["inner_val"].to_numpy(), inner_val)
        )
    meta = {"reorder": reorder, "n_rows": len(df), "n_targets": len(targets), "n_ato_targets": int(y.sum()),
            "excluded_columns": EXCLUDED_COLUMNS, "identical_to_training_sample": same, **cfg.__dict__}
    (out / "meta.json").write_text(json.dumps(meta, indent=1))
    log.info("ATO cache %s: %s logins, %s targets (%s ATO), same folds as training: %s, %.0fs",
             out.name, f"{len(df):,}", f"{len(targets):,}", int(y.sum()), same, time.time() - t0)


@dataclass
class AtoStore:
    reorder: bool = True

    @property
    def dir(self):
        return ATO_CACHE / ("reorder" if self.reorder else "original")

    def col(self, name: str) -> np.ndarray:
        return np.load(self.dir / f"{name}.npy")

    @cached_property
    def ts(self) -> np.ndarray:
        return self.col("ts_rel")

    @cached_property
    def ts_min(self) -> int:
        return int(self.col("ts_min")[0])

    @cached_property
    def user(self) -> np.ndarray:
        return self.col("user")

    @cached_property
    def ip(self) -> np.ndarray:
        return self.col("ip")

    @cached_property
    def ua(self) -> np.ndarray:
        return self.col("ua")

    @cached_property
    def asn(self) -> np.ndarray:
        return self.col("asn")

    @cached_property
    def success(self) -> np.ndarray:
        return self.col("success")

    @cached_property
    def targets(self) -> pl.DataFrame:
        return pl.read_parquet(self.dir / "targets.parquet")

    @property
    def n(self) -> int:
        return len(self.ts)


class KeyIndex:
    """Rows grouped by an integer key (CSR, codes are dense 0..K-1), time-sorted inside each key."""

    def __init__(self, keys: np.ndarray, ts: np.ndarray):
        order = np.lexsort((ts, keys))
        self.rows = order.astype(np.int64)
        self.ts = ts[order]
        k = int(keys.max()) + 1
        self.ptr = np.zeros(k + 1, dtype=np.int64)
        np.cumsum(np.bincount(keys, minlength=k), out=self.ptr[1:])
        # composite key << 36 | ts (ts < 2**36 ms, keys < 2**27) for vectorised window searches
        self.comp = (keys[order].astype(np.int64) << 36) | self.ts

    def bounds(self, key: np.ndarray, t_end: np.ndarray, window: int | None = None):
        """Vectorised [lo, hi) positions of rows with key[j] and t_end[j]-window <= ts < t_end[j]."""

        base = np.asarray(key, dtype=np.int64) << 36
        hi = np.searchsorted(self.comp, base | t_end, side="left")
        start = base if window is None else base | np.maximum(t_end - window, 0)
        return np.searchsorted(self.comp, start, side="left"), hi

    def slice(self, key: int, t_lo: int, t_hi: int) -> np.ndarray:
        """Store rows of ``key`` with t_lo <= ts < t_hi (scalar version, for per-target loops)."""

        p0, p1 = self.ptr[key], self.ptr[key + 1]
        seg = self.ts[p0:p1]
        a = p0 + np.searchsorted(seg, t_lo, side="left")
        b = p0 + np.searchsorted(seg, t_hi, side="left")
        return self.rows[a:b]


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--no-reorder", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    prepare(reorder=not a.no_reorder)
