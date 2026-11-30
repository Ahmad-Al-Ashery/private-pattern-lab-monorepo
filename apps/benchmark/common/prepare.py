"""Build the benchmark cache from the BuildingDataSet parquets.

    cd benchmark && python -m common.prepare

Writes (all under benchmark/cache):
  nodes.parquet          node, account_id, partner, is_mule, mule_ring_id, onset_ms
  vocab.json             code -> value for each small categorical column
  txn/*.npy              one array per column, rows sorted by (timestamp, txn_id)
  txn_ids.parquet        txn_idx -> txn_id (to join predictions back)
  events/*.npy           every txn seen from both sides, sorted by (account, time), CSR ``ptr``
  edges/*.npy            unique payer -> payee pairs with count / amount / time stats
"""

from __future__ import annotations

import json
import logging
import time

import numpy as np
import polars as pl

from .config import (
    ACCOUNT_LABELS_PATH,
    CACHE_DIR,
    CATEGORICAL_COLUMNS,
    EDGE_DIR,
    EVENT_DIR,
    ID_COLUMNS,
    TXN_DIR,
    TXN_LABELS_PATH,
    TXN_PATH,
)

log = logging.getLogger("prepare")


def _dense_ids(values: pl.Series) -> np.ndarray:
    """Dense int32 ids for a high-cardinality string column, -1 for null."""

    hashed = values.hash(seed=0).to_numpy()
    null = values.is_null().to_numpy()
    _, inverse = np.unique(hashed, return_inverse=True)
    out = inverse.astype(np.int32)
    out[null] = -1
    # Re-densify so codes stay contiguous after removing the null bucket.
    if null.any():
        keep = ~null
        _, inv2 = np.unique(out[keep], return_inverse=True)
        out[keep] = inv2.astype(np.int32)
    return out


def build_nodes() -> pl.DataFrame:
    t = pl.scan_parquet(TXN_PATH)
    acc = pl.read_parquet(ACCOUNT_LABELS_PATH)
    seen = (
        pl.concat(
            [
                t.select(pl.col("account_id"), pl.col("partner")),
                t.select(
                    pl.col("payee_account_number").alias("account_id"),
                    pl.col("partner"),
                ),
            ]
        )
        .unique(subset=["account_id"], keep="first")
        .collect()
    )
    labelled = acc.select("account_id", "partner")
    nodes = (
        pl.concat([seen, labelled])
        .unique(subset=["account_id"], keep="first")
        .sort("account_id")
        .with_row_index("node")
        .with_columns(pl.col("node").cast(pl.Int32))
    )
    nodes = nodes.join(
        acc.select(
            "account_id",
            pl.col("is_mule").cast(pl.Int8),
            pl.col("mule_ring_id").cast(pl.Int32),
            pl.col("onset_time").dt.epoch("ms").alias("onset_ms"),
        ),
        on="account_id",
        how="left",
    ).with_columns(
        # TODO: -1 is not as counterparties at all they are just nodes not mule and found in the AML
        # 1 / 0 for accounts in account_labels, -1 for accounts that only appear as counterparties.
        pl.col("is_mule").fill_null(-1)
    )
    return nodes.sort("node")


def build_transactions(nodes: pl.DataFrame) -> dict[str, np.ndarray]:
    t0 = time.time()
    t = pl.scan_parquet(TXN_PATH)
    lab = pl.scan_parquet(TXN_LABELS_PATH).select(
        "txn_id", "is_laundering", "typology", "launder_ring_id"
    )
    id_map = nodes.lazy().select("account_id", "node")
    df = (
        t.join(lab, on="txn_id", how="left")
        .join(
            id_map.rename({"node": "src"}),
            on="account_id",
            how="left",
        )
        .join(
            id_map.rename({"account_id": "payee_account_number", "node": "dst"}),
            on="payee_account_number",
            how="left",
        )
        .with_columns(pl.col("txn_timestamp").dt.epoch("ms").alias("ts_ms"))
        .sort(["ts_ms", "txn_id"])
        .collect()
    )
    log.info(f"joined {len(df):,} rows in {time.time() - t0:.0f}s")

    vocab: dict[str, list[str]] = {}
    arrays: dict[str, np.ndarray] = {
        "src": df["src"].to_numpy().astype(np.int32),
        "dst": df["dst"].to_numpy().astype(np.int32),
        "ts_ms": df["ts_ms"].to_numpy().astype(np.int64),
        "amount": df["transaction_amount_value"]
        .fill_null(0.0)
        .to_numpy()
        .astype(np.float32),
        "is_laundering": df["is_laundering"].fill_null(0).to_numpy().astype(np.int8),
        "ring": df["launder_ring_id"].fill_null(-1).to_numpy().astype(np.int32),
    }
    for col in CATEGORICAL_COLUMNS:
        values = df[col].fill_null("NA")
        uniq = sorted(values.unique().to_list())
        vocab[col] = uniq
        mapping = {v: i for i, v in enumerate(uniq)}
        arrays[col] = values.replace_strict(mapping, return_dtype=pl.Int16).to_numpy()
    for col in ID_COLUMNS:
        arrays[col] = _dense_ids(df[col])

    TXN_DIR.mkdir(parents=True, exist_ok=True)
    for name, arr in arrays.items():
        np.save(TXN_DIR / f"{name}.npy", arr)
    (CACHE_DIR / "vocab.json").write_text(json.dumps(vocab, indent=1))
    df.select(
        pl.int_range(pl.len(), dtype=pl.Int64).alias("txn_idx"), "txn_id"
    ).write_parquet(CACHE_DIR / "txn_ids.parquet")
    log.info("wrote txn cache in %.0fs", time.time() - t0)
    return arrays


def build_events(arrays: dict[str, np.ndarray], n_nodes: int) -> None:
    """Both sides of each txn, sorted by (account, time). dir=1 outbound, 0 inbound."""

    t0 = time.time()
    src, dst = arrays["src"], arrays["dst"]
    n = len(src)
    txn = np.arange(n, dtype=np.int32)
    not_self = src != dst
    acc = np.concatenate([src, dst[not_self]])
    cp = np.concatenate([dst, src[not_self]])
    tx = np.concatenate([txn, txn[not_self]])
    direction = np.concatenate(
        [np.ones(n, np.int8), np.zeros(int(not_self.sum()), np.int8)]
    )
    # txn index is already time-ordered, so sorting by (acc, txn) == (acc, time).
    order = np.lexsort((tx, acc))
    acc, cp, tx, direction = acc[order], cp[order], tx[order], direction[order]
    ptr = np.zeros(n_nodes + 1, dtype=np.int64)
    np.cumsum(np.bincount(acc, minlength=n_nodes), out=ptr[1:])

    EVENT_DIR.mkdir(parents=True, exist_ok=True)
    np.save(EVENT_DIR / "ptr.npy", ptr)
    np.save(EVENT_DIR / "acc.npy", acc.astype(np.int32))
    np.save(EVENT_DIR / "cp.npy", cp.astype(np.int32))
    np.save(EVENT_DIR / "txn.npy", tx.astype(np.int32))
    np.save(EVENT_DIR / "dir.npy", direction)
    # Event position of each txn on the sender side / receiver side.
    pos_out = np.full(n, -1, dtype=np.int64)
    pos_in = np.full(n, -1, dtype=np.int64)
    idx = np.arange(len(tx), dtype=np.int64)
    out_mask = direction == 1
    pos_out[tx[out_mask]] = idx[out_mask]
    pos_in[tx[~out_mask]] = idx[~out_mask]
    np.save(EVENT_DIR / "pos_out.npy", pos_out)
    np.save(EVENT_DIR / "pos_in.npy", pos_in)
    log.info("events: %s rows in %.0fs", f"{len(tx):,}", time.time() - t0)


def build_edges(arrays: dict[str, np.ndarray]) -> None:
    t0 = time.time()
    df = pl.DataFrame(
        {
            "src": arrays["src"],
            "dst": arrays["dst"],
            "ts_ms": arrays["ts_ms"],
            "amount": arrays["amount"],
        }
    )
    agg = (
        df.group_by("src", "dst")
        .agg(
            pl.len().alias("count"),
            pl.col("amount").sum().alias("amount_sum"),
            pl.col("amount").max().alias("amount_max"),
            pl.col("ts_ms").min().alias("first_ms"),
            pl.col("ts_ms").max().alias("last_ms"),
        )
        .sort("src", "dst")
    )
    EDGE_DIR.mkdir(parents=True, exist_ok=True)
    for col in agg.columns:
        np.save(EDGE_DIR / f"{col}.npy", agg[col].to_numpy())
    log.info("edges: %s pairs in %.0fs", f"{len(agg):,}", time.time() - t0)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    nodes = build_nodes()
    nodes.write_parquet(CACHE_DIR / "nodes.parquet")
    log.info(
        "nodes: %s (%s labelled mule)",
        f"{len(nodes):,}",
        int((nodes["is_mule"] == 1).sum()),
    )
    arrays = build_transactions(nodes)
    build_events(arrays, len(nodes))
    build_edges(arrays)
    log.info("cache ready at %s", CACHE_DIR)


if __name__ == "__main__":
    main()
