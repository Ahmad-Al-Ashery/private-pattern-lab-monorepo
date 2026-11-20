"""Account graph for the GNNs.

Nodes: every account (payer or payee). Features: ``account_features`` (signed
log1p + z-score) and a partner one-hot.
Edges: aggregated payer -> payee pairs, stored in both directions with a
``forward`` flag so layers can treat "who pays me" and "whom I pay" separately.
Edge attributes: forward flag, log count, log total, log max, active span (years),
and log(1 + reciprocal count) of the reverse pair.
"""

from __future__ import annotations

import numpy as np
import polars as pl
import torch
from torch_geometric.data import Data

from . import account_features
from .config import MS_PER_DAY
from .data import Store


def signed_log_standardize(x: np.ndarray, stats: tuple[np.ndarray, np.ndarray] | None = None):
    x = np.sign(x) * np.log1p(np.abs(x))
    if stats is None:
        mu = x.mean(0)
        sd = x.std(0)
        sd[sd < 1e-6] = 1.0
        stats = (mu, sd)
    x = (x - stats[0]) / stats[1]
    return np.clip(np.nan_to_num(x), -10, 10).astype(np.float32), stats


def node_matrix(store: Store) -> tuple[np.ndarray, list[str]]:
    df = account_features.cached(store)
    cols = [c for c in df.columns if c != "node"]
    x, _ = signed_log_standardize(df.select(cols).to_numpy().astype(np.float64))
    partner = store.nodes.with_columns(pl.col("partner").fill_null("NA"))["partner"].to_list()
    names = sorted(set(partner))
    onehot = np.zeros((len(partner), len(names)), dtype=np.float32)
    lookup = {n: i for i, n in enumerate(names)}
    onehot[np.arange(len(partner)), [lookup[p] for p in partner]] = 1.0
    return np.concatenate([x, onehot], 1), cols + [f"partner_{n}" for n in names]


def build_data(store: Store) -> Data:
    x, names = node_matrix(store)
    src = np.asarray(store.edge("src")).astype(np.int64)
    dst = np.asarray(store.edge("dst")).astype(np.int64)
    keep = src != dst
    src, dst = src[keep], dst[keep]
    count = np.asarray(store.edge("count"))[keep].astype(np.float64)
    total = np.asarray(store.edge("amount_sum"))[keep].astype(np.float64)
    amax = np.asarray(store.edge("amount_max"))[keep].astype(np.float64)
    span = (np.asarray(store.edge("last_ms"))[keep] - np.asarray(store.edge("first_ms"))[keep]) / (365 * MS_PER_DAY)

    # reverse-pair count (pairs are sorted by (src, dst))
    n = np.int64(store.n_nodes)
    key = src * n + dst
    rkey = dst * n + src
    loc = np.clip(np.searchsorted(key, rkey), 0, len(key) - 1)
    rev = np.where(key[loc] == rkey, count[loc], 0.0)

    base = np.column_stack(
        [np.log1p(count), np.log1p(total), np.log1p(amax), span, np.log1p(rev)]
    ).astype(np.float32)
    base = (base - base.mean(0)) / np.maximum(base.std(0), 1e-6)
    m = len(src)
    edge_index = np.concatenate([np.stack([src, dst]), np.stack([dst, src])], 1)
    forward = np.concatenate([np.ones(m, np.float32), np.zeros(m, np.float32)])
    edge_attr = np.column_stack([forward, np.concatenate([base, base])]).astype(np.float32)
    data = Data(
        x=torch.from_numpy(x),
        edge_index=torch.from_numpy(edge_index),
        edge_attr=torch.from_numpy(edge_attr),
        num_nodes=store.n_nodes,
    )
    data.feature_names = names
    return data
