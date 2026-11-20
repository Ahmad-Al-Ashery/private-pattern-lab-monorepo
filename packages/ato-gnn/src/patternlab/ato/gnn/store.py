"""CSV -> integer-coded Parquet store, and the loaders every later stage reads it through.

The 9 GB CSV is streamed once into a typed Parquet file, every categorical column is replaced by a dense
int32 code (most frequent value = 0, missing = -1) and the vocabularies are kept next to the store.
All graph work afterwards is integer-only numpy, which is what makes the 14-day neighbour search cheap.
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np
import polars as pl

from .config import CODE_COLUMNS, STORE_DIR
from .utils import read_json, timed, write_json

log = logging.getLogger(__name__)

STORE_FILE = "store.parquet"
VOCAB_DIR = "vocab"
META_FILE = "meta.json"

# Non-code columns of the store (codes are CODE_COLUMNS).
VALUE_COLUMNS = ("row_id", "ts_ms", "rtt", "success", "attack_ip", "ato")


def _category(name: str) -> pl.Expr:
    """Trimmed string column with the dataset's "-" / empty placeholders turned into nulls."""
    col = pl.col(name).str.strip_chars()
    return pl.when(col.is_in(["-", ""])).then(None).otherwise(col)


def _flag(name: str) -> pl.Expr:
    return pl.col(name).str.to_lowercase() == "true"


def _typed_csv(csv_path: Path, n_rows: int) -> pl.LazyFrame:
    lf = pl.scan_csv(csv_path, infer_schema=False, n_rows=n_rows or None)
    lf = lf.select(
        pl.col("index").cast(pl.Int64).alias("row_id"),
        pl.col("Login Timestamp")
        .str.to_datetime("%Y-%m-%d %H:%M:%S%.f", time_unit="ms")
        .dt.epoch("ms")
        .alias("ts_ms"),
        pl.col("User ID").cast(pl.Int64).alias("user"),
        pl.col("Round-Trip Time [ms]").cast(pl.Float32).alias("rtt"),
        _category("IP Address").alias("ip"),
        _category("Country").alias("country"),
        _category("Region").alias("region_name"),
        _category("City").alias("city_name"),
        pl.col("ASN").cast(pl.Int64).alias("asn"),
        _category("User Agent String").alias("ua"),
        _category("Browser Name and Version").alias("browser"),
        _category("OS Name and Version").alias("os"),
        _category("Device Type").alias("device"),
        _flag("Login Successful").alias("success"),
        _flag("Is Attack IP").alias("attack_ip"),
        _flag("Is Account Takeover").alias("ato"),
    )
    # Region / city names repeat across countries, so their node identity is the full geo path.
    country = pl.col("country").fill_null("?")
    return lf.with_columns(
        pl.when(pl.col("region_name").is_not_null())
        .then(pl.concat_str([country, pl.col("region_name")], separator="|"))
        .alias("region"),
        pl.when(pl.col("city_name").is_not_null())
        .then(pl.concat_str([country, pl.col("region_name").fill_null("?"), pl.col("city_name")], separator="|"))
        .alias("city"),
    ).drop("region_name", "city_name")


def ingest(csv_path: Path, out_dir: Path = STORE_DIR, n_rows: int = 0, keep_raw: bool = False) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    vocab_dir = out_dir / VOCAB_DIR
    vocab_dir.mkdir(exist_ok=True)
    raw = out_dir / "raw.parquet"

    with timed(log, f"stream {csv_path.name} -> typed parquet"):
        _typed_csv(csv_path, n_rows).sink_parquet(raw, compression="zstd")

    vocab_sizes = {}
    vocabs = {}
    for name in CODE_COLUMNS:
        with timed(log, f"vocabulary {name}"):
            vocab = (
                pl.scan_parquet(raw)
                .select(pl.col(name).alias("value"))
                .drop_nulls()
                .group_by("value")
                .agg(pl.len().alias("count"))
                .sort(["count", "value"], descending=[True, False])
                .with_row_index("code")
                .with_columns(pl.col("code").cast(pl.Int32))
                .collect(engine="streaming")
            )
        vocab.write_parquet(vocab_dir / f"{name}.parquet")
        vocab_sizes[name] = vocab.height
        vocabs[name] = vocab
        log.info("  %-8s %12d distinct values", name, vocab.height)

    lf = pl.scan_parquet(raw)
    for name, vocab in vocabs.items():
        lf = lf.join(
            vocab.lazy().select(pl.col("value").alias(name), pl.col("code").alias(f"{name}__code")),
            on=name,
            how="left",
        )
    lf = lf.select(
        *VALUE_COLUMNS,
        *[pl.col(f"{name}__code").fill_null(-1).alias(name) for name in CODE_COLUMNS],
    )
    store = out_dir / STORE_FILE
    with timed(log, "encode categoricals -> store.parquet"):
        lf.sink_parquet(store, compression="zstd", row_group_size=1_000_000)
    if not keep_raw:
        raw.unlink()

    stats = (
        pl.scan_parquet(store)
        .select(
            pl.len().alias("n_rows"),
            pl.col("ts_ms").min().alias("ts_min"),
            pl.col("ts_ms").max().alias("ts_max"),
            pl.col("ato").sum().alias("n_ato"),
            pl.col("attack_ip").sum().alias("n_attack_ip"),
            pl.col("row_id").max().alias("max_row_id"),
        )
        .collect()
        .row(0, named=True)
    )
    meta = {"csv": str(csv_path), "n_rows_limit": n_rows, **stats, "vocab_sizes": vocab_sizes}
    write_json(out_dir / META_FILE, meta)
    log.info("store: %s", {k: v for k, v in meta.items() if k != "vocab_sizes"})
    return meta


def store_meta(store_dir: Path = STORE_DIR) -> dict:
    return read_json(store_dir / META_FILE)


def load_store(
    columns: list[str] | tuple[str, ...],
    *,
    store_dir: Path = STORE_DIR,
    max_rows: int = 0,
    overrides: Path | None = None,
    row_ids: np.ndarray | None = None,
) -> pl.DataFrame:
    """Load store columns sorted by ``row_id``.

    max_rows   keep only rows with row_id < max_rows (the CSV is chronological, so this is a time prefix)
    overrides  reorder output; its ``ts_ms_new`` replaces ``ts_ms`` for the rows it lists
    row_ids    keep only these rows
    """
    cols = list(dict.fromkeys(["row_id", *columns]))
    lf = pl.scan_parquet(store_dir / STORE_FILE)
    if max_rows:
        lf = lf.filter(pl.col("row_id") < max_rows)
    if row_ids is not None:
        lf = lf.join(pl.LazyFrame({"row_id": np.asarray(row_ids, dtype=np.int64)}), on="row_id", how="semi")
    lf = lf.select(cols)
    if overrides is not None and "ts_ms" in cols:
        new = pl.scan_parquet(overrides).select("row_id", "ts_ms_new")
        lf = (
            lf.join(new, on="row_id", how="left")
            .with_columns(pl.coalesce("ts_ms_new", "ts_ms").alias("ts_ms"))
            .drop("ts_ms_new")
        )
    return lf.collect(engine="streaming").sort("row_id")


def lookup_vocab(name: str, codes: np.ndarray, store_dir: Path = STORE_DIR) -> pl.DataFrame:
    """code -> original value for the given codes (used for human-readable inspection)."""
    codes = np.unique(codes[codes >= 0]).astype(np.int32)
    return (
        pl.scan_parquet(store_dir / VOCAB_DIR / f"{name}.parquet")
        .join(pl.LazyFrame({"code": codes}), on="code", how="semi")
        .select("code", pl.col("value").cast(pl.String))
        .collect()
    )
