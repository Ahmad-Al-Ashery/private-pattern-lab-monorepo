"""Load the cache written by ``common.prepare`` (memory-mapped where large)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property

import numpy as np
import polars as pl

from .config import CACHE_DIR, EDGE_DIR, EVENT_DIR, MS_PER_DAY, TXN_DIR, SplitConfig


def _load(path, mmap: bool = True) -> np.ndarray:
    return np.load(path, mmap_mode="r" if mmap else None)


@dataclass
class Store:
    mmap: bool = False

    # ---- transactions (rows sorted by time) -------------------------------
    def txn(self, name: str) -> np.ndarray:
        return _load(TXN_DIR / f"{name}.npy", self.mmap)

    @cached_property
    def src(self) -> np.ndarray:
        return self.txn("src")

    @cached_property
    def dst(self) -> np.ndarray:
        return self.txn("dst")

    @cached_property
    def ts(self) -> np.ndarray:
        return self.txn("ts_ms")

    @cached_property
    def amount(self) -> np.ndarray:
        return self.txn("amount")

    @cached_property
    def partner(self) -> np.ndarray:
        return self.txn("partner")

    @cached_property
    def y_txn(self) -> np.ndarray:
        return self.txn("is_laundering")

    @cached_property
    def vocab(self) -> dict[str, list[str]]:
        return json.loads((CACHE_DIR / "vocab.json").read_text())

    @property
    def n_txn(self) -> int:
        return len(self.src)

    # ---- nodes -------------------------------------------------------------
    @cached_property
    def nodes(self) -> pl.DataFrame:
        return pl.read_parquet(CACHE_DIR / "nodes.parquet")

    @property
    def n_nodes(self) -> int:
        return len(self.nodes)

    # ---- per-account event stream -----------------------------------------
    def ev(self, name: str) -> np.ndarray:
        return _load(EVENT_DIR / f"{name}.npy", self.mmap)

    @cached_property
    def ev_ptr(self) -> np.ndarray:
        return self.ev("ptr")

    @cached_property
    def ev_acc(self) -> np.ndarray:
        return self.ev("acc")

    @cached_property
    def ev_cp(self) -> np.ndarray:
        return self.ev("cp")

    @cached_property
    def ev_txn(self) -> np.ndarray:
        return self.ev("txn")

    @cached_property
    def ev_dir(self) -> np.ndarray:
        return self.ev("dir")

    @cached_property
    def ev_ts(self) -> np.ndarray:
        return self.ts[self.ev_txn]

    @cached_property
    def ev_amount(self) -> np.ndarray:
        return self.amount[self.ev_txn]

    # ---- aggregated pairs --------------------------------------------------
    def edge(self, name: str) -> np.ndarray:
        return _load(EDGE_DIR / f"{name}.npy", self.mmap)


def time_split(store: Store, cfg: SplitConfig) -> np.ndarray:
    """0 train / 1 val / 2 test for every txn, by per-partner timestamp quantile."""

    split = np.zeros(store.n_txn, dtype=np.int8)
    ts = store.ts
    partner = store.partner
    for code in np.unique(partner):
        mask = partner == code
        t = ts[mask]
        q1, q2 = np.quantile(t, [cfg.train_frac, cfg.train_frac + cfg.val_frac])
        s = np.zeros(len(t), dtype=np.int8)
        s[t > q1] = 1
        s[t > q2] = 2
        split[mask] = s
    return split


def sample_txn_targets(store: Store, cfg: SplitConfig) -> pl.DataFrame:
    """All laundering txns plus uniform negatives per split.

    ``weight`` = 1 / sampling rate, so weighted metrics estimate the full population.
    """

    rng = np.random.default_rng(cfg.seed)
    split = time_split(store, cfg)
    y = store.y_txn
    frames = []
    for code, name in enumerate(("train", "val", "test")):
        in_split = split == code
        pos = np.flatnonzero(in_split & (y == 1))
        neg_all = np.flatnonzero(in_split & (y == 0))
        k = min(cfg.neg_per_split[name], len(neg_all))
        neg = np.sort(rng.choice(neg_all, size=k, replace=False))
        w_neg = len(neg_all) / max(k, 1)
        frames.append(
            pl.DataFrame(
                {
                    "txn_idx": np.concatenate([pos, neg]).astype(np.int64),
                    "y": np.concatenate([np.ones(len(pos)), np.zeros(len(neg))]).astype(np.int8),
                    "split": name,
                    "weight": np.concatenate([np.ones(len(pos)), np.full(len(neg), w_neg)]),
                }
            )
        )
    return pl.concat(frames).sort("txn_idx")


def days(ms: np.ndarray | float) -> np.ndarray | float:
    return ms / MS_PER_DAY
