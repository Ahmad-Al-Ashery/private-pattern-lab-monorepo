"""Typed login frame -> a graph context directory in exactly the layout ``atognn.stages.context`` writes.

Production version of ``atognn/stages/context.py``. The steps are the same, line for line, but there
is no sample, fold or reorder. The analysed logins are the batch, and the "store" is the loaded frame.
The unchanged ``atognn.graph.GraphStore`` reads the result.

Differences from the training run, all deliberate:
  * rtt_log_mean / rtt_log_std, feature_mean / feature_std, embed_vocab, config and feature_names come
    from the training context (``context_meta.json`` of the model bundle), not from the batch.
  * browser / os / device keep their training codes for the top-k values that have an identity embedding.
    Every other value gets a code >= k, so it maps to the shared "other" slot as in training.
  * Vocabulary counts (node popularity) are counted over the loaded frame.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import polars as pl

from patternlab.ato.gnn.config import CODE_COLUMNS, ENTITY_TYPES
from patternlab.ato.gnn.context import TIME_BITS, ContextBuilder, ContextConfig, pair_key
from patternlab.ato.gnn.features import LOGIN_FEATURES, FeatureConfig, TabularFeatures, login_features
from patternlab.ato.gnn.store import VOCAB_DIR
from patternlab.ato.gnn.utils import timed, write_json

log = logging.getLogger(__name__)

CONTEXT_META = "context_meta.json"
CALIBRATION = "calibration.json"
SESSION_COLUMNS = ("user", "ts_ms", "rtt", "success", "attack_ip", "ato", *ENTITY_TYPES)


@dataclass
class Bundle:
    """Production model directory: checkpoint + training context meta + top-k vocab + calibration."""

    root: Path

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self.meta = json.loads((self.root / CONTEXT_META).read_text())
        calibration = self.root / CALIBRATION
        self.calibration = json.loads(calibration.read_text()) if calibration.exists() else None

    @property
    def context_config(self) -> ContextConfig:
        cfg = dict(self.meta["config"])
        cfg["link_types"] = tuple(cfg["link_types"])
        return ContextConfig(**cfg)

    @property
    def feature_config(self) -> FeatureConfig:
        return FeatureConfig(**self.meta["feature_config"])

    @property
    def history_days(self) -> tuple[float, float]:
        """(all-logins window, own-history window) the frame must cover, in days."""
        cfg, fcfg = self.meta["config"], self.meta["feature_config"]
        window = max(cfg["window_days"], fcfg["global_window_days"])
        # own history is the whole past (acc_n_prior, *_seen); 730 days = NEVER_HOURS and fits TIME_BITS
        return window, 730.0

    def embedded(self, name: str) -> pl.DataFrame:
        """Training (value, code) rows of the top-k vocabulary of ``name`` (code < k)."""
        k = int(self.meta["embed_vocab"][name])
        path = self.root / VOCAB_DIR / f"{name}.parquet"
        if k == 0 or not path.exists():
            return pl.DataFrame({"value": [], "code": []}, schema={"value": pl.String, "code": pl.Int32})
        vocab = pl.read_parquet(path, columns=["value", "code"])
        return vocab.filter(pl.col("code") < k).select(pl.col("value").cast(pl.String), pl.col("code").cast(pl.Int32))


def _counts(values: pl.Series) -> pl.DataFrame:
    return (
        values.drop_nulls().alias("value").to_frame()
        .group_by("value").agg(pl.len().alias("count"))
        .sort(["count", "value"], descending=[True, False])
    )


def encode(frame: pl.DataFrame, bundle: Bundle) -> tuple[pl.DataFrame, dict[str, pl.DataFrame]]:
    """Integer codes per CODE_COLUMN, as ``store.ingest`` assigns them (most frequent = 0, missing = -1)."""
    vocabs = {}
    for name in CODE_COLUMNS:
        counts = _counts(frame[name])
        reserved = bundle.embedded(name) if name in ENTITY_TYPES else None
        if reserved is None or reserved.is_empty():
            vocab = counts.with_row_index("code").with_columns(pl.col("code").cast(pl.Int32))
        else:
            k = int(bundle.meta["embed_vocab"][name])
            kept = reserved.join(counts, on="value", how="left", maintain_order="left").with_columns(pl.col("count").fill_null(0))
            rest = counts.join(reserved, on="value", how="anti").with_row_index("code", offset=k)
            vocab = pl.concat([kept.select("code", "value", pl.col("count").cast(pl.UInt32)),
                               rest.select(pl.col("code").cast(pl.Int32), "value", pl.col("count").cast(pl.UInt32))])
            # GraphStore indexes counts by code: one row per code 0..n-1, absent training values count 0
            full = pl.DataFrame({"code": np.arange(k + rest.height, dtype=np.int32)})
            vocab = full.join(vocab, on="code", how="left", maintain_order="left").with_columns(pl.col("count").fill_null(0))
        vocabs[name] = vocab.select("value", "count", "code").sort("code")
    codes = [
        frame.select(pl.col(name).alias("value"))
        .join(vocabs[name].select("value", "code"), on="value", how="left", maintain_order="left")["code"]
        .fill_null(-1)
        .cast(pl.Int32)
        .alias(name)
        for name in CODE_COLUMNS
    ]
    store = frame.select("ts_ms", "rtt", "success", "attack_ip").with_columns(
        pl.int_range(frame.height, dtype=pl.Int64).alias("row_id"),
        pl.lit(False).alias("ato"),
        *codes,
    )
    return store, vocabs


def build_context(batch: pd.DataFrame, frame: pd.DataFrame, bundle: Bundle, out: Path) -> pl.DataFrame:
    """Write the graph context of every batch login to ``out``; return one info row per analysed login."""
    cfg, feature_cfg, meta = bundle.context_config, bundle.feature_config, bundle.meta
    raw = pl.from_pandas(
        frame[["login_id", "ts_ms", "user_id", "rtt", "success", "attack_ip", *ENTITY_TYPES]]
        .rename(columns={"user_id": "user"})
        .astype({"rtt": "float32", "ts_ms": "int64", "success": "bool", "attack_ip": "bool"})
    ).with_columns(pl.col(t).cast(pl.String) for t in ("user", *ENTITY_TYPES))
    store_frame, vocabs = encode(raw, bundle)
    store_dir = out / "store"
    (store_dir / VOCAB_DIR).mkdir(parents=True, exist_ok=True)
    for name, vocab in vocabs.items():
        vocab.write_parquet(store_dir / VOCAB_DIR / f"{name}.parquet")

    login_ids = raw["login_id"].to_numpy()
    position = {lid: i for i, lid in enumerate(login_ids)}
    targets = np.array([position[lid] for lid in batch["login_id"]], dtype=np.int64)
    log.info("targets: %d  frame logins: %d", len(targets), store_frame.height)

    row_id = store_frame["row_id"].to_numpy()
    user = store_frame["user"].to_numpy()
    ts = store_frame["ts_ms"].to_numpy()
    ts_rel = ts - ts.min()
    if ts_rel.max() >= 1 << TIME_BITS:
        raise ValueError("time span does not fit in TIME_BITS")
    codes = {t: store_frame[t].to_numpy() for t in ENTITY_TYPES}
    success = store_frame["success"].to_numpy()
    attack = store_frame["attack_ip"].to_numpy()

    with timed(log, "build graph indexes"):
        builder = ContextBuilder(user, ts_rel, {t: codes[t] for t in cfg.link_types}, cfg)
    counts, rows = [], []
    with timed(log, "expand graphs"):
        for start in range(0, len(targets), cfg.chunk_size):
            c, r = builder.expand(targets[start : start + cfg.chunk_size])
            counts.append(c)
            rows.append(r)
    del builder
    counts = np.concatenate(counts)
    rows = np.concatenate(rows)
    ptr = np.r_[0, np.cumsum(counts)].astype(np.int64)
    uniq, local = np.unique(rows, return_inverse=True)

    graph_of = np.repeat(np.arange(len(targets)), counts)
    other = user[rows] != np.repeat(user[targets], counts)
    other_sessions = np.bincount(graph_of[other], minlength=len(targets))
    linked_accounts = np.bincount(np.unique(pair_key(graph_of[other], user[rows][other])) >> 32, minlength=len(targets))
    del rows, graph_of, other

    with timed(log, "tabular features"):
        columns = TabularFeatures(user, ts_rel, codes, success, attack, feature_cfg).compute(targets)

    sessions = store_frame.select(pl.col("row_id", *SESSION_COLUMNS).gather(uniq))
    if not np.array_equal(sessions["row_id"].to_numpy(), row_id[uniq]):
        raise ValueError("session table does not line up with the membership index")

    # training statistics, not the batch's: the features are standardised exactly as during training
    rtt_mean, rtt_std = meta["rtt_log_mean"], meta["rtt_log_std"]
    target_session = local[ptr[:-1]]
    login = login_features(sessions.select(pl.all().gather(target_session)), rtt_mean, rtt_std)
    for i, name in enumerate(LOGIN_FEATURES):
        columns[f"login_{name}"] = login[:, i]
    columns["graph_n_sessions"] = np.log1p(counts).astype(np.float32)
    columns["graph_n_other_sessions"] = np.log1p(other_sessions).astype(np.float32)
    columns["graph_n_linked_accounts"] = np.log1p(linked_accounts).astype(np.float32)
    names = list(columns)
    if names != list(meta["feature_names"]):
        raise ValueError("production features differ from the training feature names")
    features = np.column_stack([columns[n] for n in names]).astype(np.float32)
    del columns

    hard = (login[:, LOGIN_FEATURES.index("attack_ip")] > 0) | (features[:, names.index("country_seen")] == 0)
    n = len(targets)
    out_targets = pl.DataFrame({
        "row_id": row_id[targets],
        "user": user[targets],
        "label": np.zeros(n, dtype=np.int8),
        "fold": np.full(n, -1, dtype=np.int8),
        "inner_val": np.zeros(n, dtype=bool),
        "target": np.arange(n),
        "session": target_session.astype(np.int32),
        "n_sessions": counts.astype(np.int32),
        "n_other_sessions": other_sessions.astype(np.int32),
        "n_linked_accounts": linked_accounts.astype(np.int32),
        "hard": hard,
        "scenario": pl.Series([None] * n, dtype=pl.String),
    })

    out.mkdir(parents=True, exist_ok=True)
    out_targets.write_parquet(out / "targets.parquet")
    np.save(out / "target_features.npy", features)
    sessions.write_parquet(out / "sessions.parquet")
    np.savez(out / "members.npz", ptr=ptr, idx=local.astype(np.int32))
    write_json(
        out / "meta.json",
        {
            **meta,
            "store": str(store_dir.resolve()),
            "max_rows": 0,
            "reorder": None,
            "n_targets": n,
            "n_sessions": sessions.height,
        },
    )
    return out_targets.select("target", "n_sessions", "n_other_sessions", "n_linked_accounts").with_columns(
        pl.Series("login_id", login_ids[targets]),
        pl.Series("freeman_score", features[:, names.index("freeman_score")]),
    )
