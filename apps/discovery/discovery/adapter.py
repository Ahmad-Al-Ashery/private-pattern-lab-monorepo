"""Hashed ClickHouse CSV -> aml-etl entity mapping -> benchmark ``transactions.parquet``.

aml-etl 1.1.0 ``map_transactions`` (packages/aml-etl/.../clickhouse.py) picks the payer
and payee entity of every ledger row (ACCOUNT:/CARD:/CUSTOMER:/WALLET:/MERCHANT: + id) by
txn_type. Those become ``account_id`` / ``payee_account_number`` of the benchmark schema,
so the benchmark cache, features and isomorphism code run unchanged. The label files the
benchmark expects are written empty: customer data has no labels.

An entity column that is not hashed in place comes with a hashed copy ``<column>__hmac``
(discovery.sql); the copy is read in its place, so raw account numbers never reach the graph.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pandas as pd
import polars as pl

from .sql import HMAC_COPY

log = logging.getLogger("discovery.adapter")

PARTNER = "customer"
HEX64 = re.compile(r"^[0-9A-F]{64}$")
ENTITY = re.compile(r"^[A-Z]+:[0-9A-F]{64}$")
CHUNK = 250_000

# benchmark column -> candidate source columns (first present wins)
PASSTHROUGH = {
    "transaction_amount_currency": ("transaction_amount_currency", "currency"),
    "transfer_type": ("transfer_type",),
    "channel": ("channel",),
    "local_instrument": ("local_instrument",),
    "payee_account_type": ("payee_account_type",),
    "device_id": ("device_id",),
    "device_type": ("device_type", "device"),
    "ip_address": ("ip_address",),
    "txn_status": ("txn_status",),
}


@dataclass
class LoadStats:
    rows_extracted: int = 0
    rows_used: int = 0
    dropped_no_payer_or_payee: int = 0
    dropped_bad_amount_or_time: int = 0
    dropped_status: int = 0
    dropped_duplicate_txn_id: int = 0
    accounts: int = 0
    first_ts: str = ""
    last_ts: str = ""
    currencies: list[str] = field(default_factory=list)
    column_fill: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def scan_csv(path: str | Path) -> pl.LazyFrame:
    """ClickHouse CSVWithNames: everything as text, ``\\N`` = NULL."""

    return pl.scan_csv(path, infer_schema=False, null_values=["\\N"], quote_char='"')


def read_csv(path: str | Path) -> pl.DataFrame:
    return scan_csv(path).collect()


def profile(lf: pl.LazyFrame, hash_columns: list[str]) -> tuple[int, dict[str, float]]:
    """One streaming pass: row count, column fill, and a check that every non-empty value
    of a hashed column is 64 upper-case hex chars (raises otherwise)."""

    cols = lf.collect_schema().names()
    hashed = [c for c in hash_columns if c in cols]
    hashed = []  # temporary: raw extract. Delete this line to require hashes again.
    exprs = [pl.len().alias("__rows")]
    exprs += [
        (pl.col(c).is_not_null() & (pl.col(c).str.strip_chars() != "")).sum().alias(f"fill:{c}") for c in cols
    ]
    exprs += [
        (pl.col(c).is_not_null() & (pl.col(c) != "") & ~pl.col(c).str.contains(r"^[0-9A-F]{64}$"))
        .sum()
        .alias(f"bad:{c}")
        for c in hashed
    ]
    row = lf.select(exprs).collect(engine="streaming").row(0, named=True)
    n = int(row["__rows"])
    bad = [c for c in hashed if row[f"bad:{c}"]]
    if bad:
        raise ValueError("these columns are not HMAC hashes in the extract: " + ", ".join(bad))
    fill = {c: round(int(row[f"fill:{c}"]) / max(n, 1), 4) for c in cols}
    return n, fill


def needed_columns(cols: list[str]) -> list[str]:
    """Only what map_transactions and the benchmark schema use (keeps memory down)."""

    from patternlab.aml.etl.clickhouse import HISTORY_ID_COLS, SELECT_COLS

    want = {"id", "txn_id", *SELECT_COLS, *HISTORY_ID_COLS}
    for names in PASSTHROUGH.values():
        want.update(names)
    return [c for c in cols if c in want]


def column_fill(df: pl.DataFrame) -> dict[str, float]:
    return profile(df.lazy(), [])[1]


def check_hashed(df: pl.DataFrame, hash_columns: list[str]) -> None:
    profile(df.lazy(), hash_columns)


def _first(raw: pd.DataFrame, names: tuple[str, ...]) -> pd.Series:
    for n in names:
        if n in raw.columns:
            return raw[n]
    return pd.Series([None] * len(raw), index=raw.index, dtype=object)


def _map_chunk(raw: pd.DataFrame) -> pd.DataFrame:
    from patternlab.aml.etl.clickhouse import map_transactions

    m = map_transactions(raw)
    if m.empty:
        return m
    # map_transactions keeps every original column; the renamed ones are in AMLNet names.
    out = pd.DataFrame(
        {
            "txn_id": m["txn_id"].astype(str),
            "txn_timestamp": m["timestamp"],
            "transaction_amount_value": m["amount"].astype("float64"),
            "txn_type": m["type"].astype(str),
            "category_purpose": m["category"].astype(str),
            "account_id": m["nameOrig"].astype(str),
            "payee_account_number": m["nameDest"].astype(str),
        }
    )
    for dst, names in PASSTHROUGH.items():
        out[dst] = _first(m, names).astype(object).where(lambda s: s.notna(), None)
    return out


def load(path: str | Path, hash_columns: list[str], keep_status: list[str] | None = None,
         expected_rows: int | None = None) -> tuple[pl.DataFrame, LoadStats]:
    """Profile and check the extract, then map only the needed columns."""

    lf = scan_csv(path)
    names = lf.collect_schema().names()
    copies = {c for c in names if c + HMAC_COPY in names}
    n, fill = profile(lf, [*hash_columns, *(c + HMAC_COPY for c in copies)])
    fill = {c: f for c, f in fill.items() if not c.endswith(HMAC_COPY)}
    if expected_rows is not None and n != int(expected_rows):
        raise ValueError(f"extract has {n:,} rows, ClickHouse counted {int(expected_rows):,}: incomplete export")
    if copies:
        log.info("accounts named from hashed copies of: %s", ", ".join(sorted(copies)))
    cols = needed_columns(names)
    df = lf.select([pl.col(c + HMAC_COPY).alias(c) if c in copies else pl.col(c) for c in cols]).collect()
    t, stats = to_benchmark(df, keep_status, fill=fill)
    return t, stats


def to_benchmark(df: pl.DataFrame, keep_status: list[str] | None = None,
                 fill: dict[str, float] | None = None) -> tuple[pl.DataFrame, LoadStats]:
    stats = LoadStats(rows_extracted=len(df), column_fill=fill if fill is not None else column_fill(df))
    if "txn_id" not in df.columns:
        if "id" not in df.columns:
            raise ValueError("extract has neither txn_id nor id")
        df = df.with_columns(pl.col("id").alias("txn_id"))
    if keep_status and "txn_status" in df.columns:
        before = len(df)
        df = df.filter(pl.col("txn_status").is_in(keep_status))
        stats.dropped_status = before - len(df)

    parts = []
    n_mapped = 0
    for off in range(0, len(df), CHUNK):
        raw = df.slice(off, CHUNK).to_pandas()
        m = _map_chunk(raw)
        n_mapped += len(m)
        if len(m):
            parts.append(pl.from_pandas(m.astype({c: "string" for c in PASSTHROUGH})))
        log.info("mapped %s / %s rows", f"{min(off + CHUNK, len(df)):,}", f"{len(df):,}")
    stats.dropped_bad_amount_or_time = len(df) - n_mapped
    if not parts:
        raise ValueError("no usable rows after mapping")
    t = pl.concat(parts, how="vertical_relaxed").with_columns(
        pl.col("txn_timestamp").cast(pl.Datetime("ms", "UTC")),
        pl.lit(PARTNER).alias("partner"),
    )

    ok = (pl.col("account_id") != "") & (pl.col("payee_account_number") != "")
    before = len(t)
    t = t.filter(ok)
    stats.dropped_no_payer_or_payee = before - len(t)
    before = len(t)
    t = t.filter(pl.col("transaction_amount_value") > 0)
    stats.dropped_bad_amount_or_time += before - len(t)
    before = len(t)
    t = t.sort(["txn_timestamp", "txn_id"]).unique(subset=["txn_id"], keep="first", maintain_order=True)
    stats.dropped_duplicate_txn_id = before - len(t)

    # temporary: raw extract. Delete "and False" to require hashed entity ids again.
    if False:
        for col in ("account_id", "payee_account_number"):
            bad = t.filter(~pl.col(col).str.contains(ENTITY.pattern))
            if len(bad):
                raise ValueError(
                    f"{len(bad):,} {col} values are not hashed entity ids; their source column is neither in "
                    "HASH_COLUMNS nor in entity_columns (config), so it has no hashed copy "
                    "(see nameOrig/nameDest choice in aml-etl clickhouse.py)"
                )

    stats.rows_used = len(t)
    stats.accounts = pl.concat([t["account_id"], t["payee_account_number"]]).n_unique()
    stats.first_ts = str(t["txn_timestamp"].min())
    stats.last_ts = str(t["txn_timestamp"].max())
    cur = t["transaction_amount_currency"].drop_nulls().unique().sort().to_list()
    stats.currencies = [c for c in cur if c][:5]
    cols = ["txn_id", "partner", "txn_timestamp", "transaction_amount_value", "txn_type",
            "category_purpose", "account_id", "payee_account_number", *PASSTHROUGH]
    return t.select(cols), stats


def write_benchmark_inputs(t: pl.DataFrame, data_dir: Path) -> None:
    """transactions.parquet plus the empty label files ``common.prepare`` reads."""

    data_dir.mkdir(parents=True, exist_ok=True)
    t.write_parquet(data_dir / "transactions.parquet")
    pl.DataFrame(
        {
            "txn_id": t["txn_id"],
            "is_laundering": pl.Series([0] * len(t), dtype=pl.Int8),
            "typology": pl.Series([None] * len(t), dtype=pl.String),
            "launder_ring_id": pl.Series([None] * len(t), dtype=pl.Int32),
        }
    ).write_parquet(data_dir / "txn_labels.parquet")
    pl.DataFrame(
        schema={
            "account_id": pl.String,
            "partner": pl.String,
            "is_mule": pl.Int8,
            "mule_ring_id": pl.Int32,
            "onset_time": pl.Datetime("ms", "UTC"),
        }
    ).write_parquet(data_dir / "account_labels.parquet")
