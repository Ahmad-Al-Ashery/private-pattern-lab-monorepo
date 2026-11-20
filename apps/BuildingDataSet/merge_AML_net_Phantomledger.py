"""Merge df_1 and df_2 into one transactions dataset with unified column names.

The two sources are separate datasets (no shared txn_id), so they are stacked
into one schema rather than joined on a key. Everything runs lazily and is
streamed to the output in batches, so neither input is loaded into memory whole.

When accounts_labels.parquet (next to df_2) lists mules with a null onset_time,
those accounts are removed from that file and every df_2 row that uses one of
them as src_account or dst_account is removed. Both files are rewritten in place.

df_2 carries only a hashed ip_id, which cannot be reversed. ip_address is filled
with a plain IPv4 address instead, either:
  - the real IP from a provider-supplied lookup table (ip_id, ip), or
  - a synthetic public IPv4, one unique address per distinct ip_id.
The hash itself is not kept in the output.

Usage:
    python merge_transactions.py df_1.parquet df_2.parquet merged.parquet
    python merge_transactions.py df_1.parquet df_2.parquet merged.parquet --ip-lookup ip_map.parquet
"""

import argparse
import math
from pathlib import Path

import polars as pl

BATCH_ROWS = 250_000

SCHEMA = {
    "txn_id": pl.String,
    "txn_timestamp": pl.Datetime("ms", "UTC"),
    "transaction_amount_value": pl.Float64,
    "txn_type": pl.String,
    "category_purpose": pl.String,
    "transfer_type": pl.String,
    "channel": pl.String,
    "partner": pl.String,
    # "customer_id": pl.String,
    "account_id": pl.String,
    # "payer_account_number": pl.String,
    "payee_account_number": pl.String,
    "payee_account_type": pl.String,
    "device_id": pl.String,
    "device_type": pl.String,
    "ip_address": pl.String,
    "txn_status": pl.String,
    "transaction_amount_currency": pl.String,
}

# Synthetic IPs are drawn from 11.0.0.0 - 99.255.255.255: public unicast space
# with no private, loopback, CGNAT or multicast ranges inside it.
IP_BASE = 11 << 24
IP_SPAN = 89 << 24  # ~1.49 billion addresses
IP_STEP = 2_654_435_761  # spreads consecutive ids across the range


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


def scan(path: str) -> pl.LazyFrame:
    suffix = Path(path).suffix.lower()
    if suffix == ".parquet":
        return pl.scan_parquet(path)
    if suffix == ".csv":
        return pl.scan_csv(path, infer_schema_length=10_000)
    raise ValueError(f"unsupported input format: {path}")


def conform(lf: pl.LazyFrame, columns: dict[str, pl.Expr]) -> pl.LazyFrame:
    """Select the given columns, fill the rest with nulls, and apply SCHEMA types and order."""
    unknown = columns.keys() - SCHEMA.keys()
    if unknown:
        raise KeyError(f"columns not in SCHEMA: {sorted(unknown)}")
    return lf.select(
        columns.get(name, pl.lit(None)).cast(dtype).alias(name)
        for name, dtype in SCHEMA.items()
    )


def utc(lf: pl.LazyFrame, column: str) -> pl.Expr:
    """Parse a timestamp column to UTC whether it arrives as text or as a datetime."""
    dtype = lf.collect_schema()[column]
    if dtype == pl.String:
        return pl.col(column).str.to_datetime(time_zone="UTC")
    if isinstance(dtype, pl.Datetime) and dtype.time_zone is None:
        return pl.col(column).dt.replace_time_zone("UTC")
    return pl.col(column).dt.convert_time_zone("UTC")


# ---------------------------------------------------------------------------
# Source mappings
# ---------------------------------------------------------------------------


def from_df1(lf: pl.LazyFrame) -> pl.LazyFrame:
    """timestamp, txn_id, type, category, nameOrig, nameDest, amount."""
    orig = pl.col("nameOrig").cast(pl.String)
    dest = pl.col("nameDest").cast(pl.String)
    return conform(
        lf,
        {
            "txn_id": pl.col("txn_id"),
            "txn_timestamp": utc(lf, "timestamp"),
            "transaction_amount_value": pl.col("amount"),
            "txn_type": pl.col("type"),
            "category_purpose": pl.col("category"),
            "partner": pl.lit("AMLNET-2025"),
            # "customer_id": orig,
            "account_id": orig,
            # "payer_account_number": orig,
            "payee_account_number": dest,
            # M = merchant, C = customer
            "payee_account_type": pl.when(dest.str.starts_with("M"))
            .then(pl.lit("MERCHANT"))
            .when(dest.str.starts_with("C"))
            .then(pl.lit("CUSTOMER")),
            "txn_status": pl.lit("APPROVED"),
            "transaction_amount_currency": pl.lit("OMR"),
        },
    )


def mule_accounts_without_onset(df_2_path: str) -> pl.Series:
    """Account ids flagged mule with no onset time, from the labels beside df_2."""
    acc_path = Path(df_2_path).parent / "accounts_labels.parquet"
    accounts = pl.read_parquet(acc_path)
    return (
        accounts.filter((pl.col("is_mule") == True) & pl.col("onset_time").is_null())
        .get_column("account_id")
        .cast(pl.String)
    )


def drop_listed_accounts(lf: pl.LazyFrame, account_ids: pl.Series) -> pl.LazyFrame:
    """Drop rows where src_account or dst_account is one of account_ids."""
    banned = account_ids.implode()
    src = pl.col("src_account").cast(pl.String)
    dst = pl.col("dst_account").cast(pl.String)
    return lf.filter(~src.is_in(banned) & ~dst.is_in(banned))


def from_df2(lf: pl.LazyFrame) -> pl.LazyFrame:
    """txn_id, kind, event_ts_ms, event_seq, amount, rail, channel, src/dst_account,
    device_id, device_type, ip_id, src/dst_token, event_time.

    event_time duplicates event_ts_ms; event_seq and dst_token are not carried over.
    """
    src = pl.col("src_account").cast(pl.String)
    dst = pl.col("dst_account").cast(pl.String)
    return conform(
        lf,
        {
            "txn_id": pl.col("txn_id"),
            "txn_timestamp": pl.from_epoch(
                "event_ts_ms", time_unit="ms"
            ).dt.replace_time_zone("UTC"),
            "transaction_amount_value": pl.col("amount"),
            "txn_type": pl.col("kind"),
            "transfer_type": pl.col("rail"),
            "channel": pl.col("channel"),
            "partner": pl.lit("PhantomLedger"),
            "account_id": src,
            "payee_account_number": dst,
            "payee_account_type": pl.lit("ACCOUNT"),
            "device_id": pl.col("device_id"),
            "device_type": pl.col("device_type"),
            "ip_address": pl.col("ip_id"),
            "txn_status": pl.lit("APPROVED"),
            "transaction_amount_currency": pl.lit("OMR"),
        },
    )


def merge(df_1_path: str, df_2_path: str) -> pl.LazyFrame:
    banned = mule_accounts_without_onset(df_2_path)
    df_2 = drop_listed_accounts(scan(df_2_path), banned)
    print(f"excluding {banned.len()} mule accounts with no onset from df_2")
    return pl.concat([from_df1(scan(df_1_path)), from_df2(df_2)], how="vertical")


# ---------------------------------------------------------------------------
# IP resolution: ip_id -> IPv4
# ---------------------------------------------------------------------------


def _to_dotted(n: pl.Expr) -> pl.Expr:
    return pl.concat_str(
        [((n // (1 << shift)) % 256).cast(pl.String) for shift in (24, 16, 8, 0)],
        separator=".",
    )


def synthetic_ip_table(lf: pl.LazyFrame, column: str = "ip_address") -> pl.LazyFrame:
    """One synthetic public IPv4 per distinct id, never shared between ids.

    Ids are sorted and numbered, and each number is mapped to an address by
    (n * IP_STEP) mod IP_SPAN, which is one-to-one because IP_STEP and
    IP_SPAN share no factors. The result is identical on every run.
    """
    assert math.gcd(IP_STEP, IP_SPAN) == 1
    return (
        lf.select(pl.col(column).drop_nulls().unique())
        .sort(column)
        .with_row_index("n")
        .select(
            pl.col(column),
            _to_dotted(
                (pl.col("n").cast(pl.UInt64) * IP_STEP) % IP_SPAN + IP_BASE
            ).alias("ip"),
        )
    )


def resolve_ips(
    lf: pl.LazyFrame, lookup_path: str | None = None, column: str = "ip_address"
) -> pl.LazyFrame:
    """Replace hashed ids in `column` with IPv4 addresses and drop the hash."""
    if lookup_path:
        table = scan(lookup_path).select(
            pl.col("ip_id").alias(column), pl.col("ip").cast(pl.String)
        )
    else:
        table = synthetic_ip_table(lf, column)
    return (
        lf.join(table, on=column, how="left")
        .with_columns(pl.col("ip").alias(column))
        .drop("ip")
        .select(list(SCHEMA))
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--df_1",
        default="/home/hack/Downloads/raptorX/tiny-cpu-models/Datacollector/2-AMLNet/ETL/data/amlnet_features_thawani_list_reasons.parquet",
    )
    parser.add_argument(
        "--df_2",
        default="/mnt/hack/Desktop/raptorx/projects/mule-detection/data_csv/transactions.parquet",
    )
    parser.add_argument(
        "--out",
        help="output path (.parquet recommended, or .csv)",
        default="AML-PhantomLedger-txs.parquet",
    )
    parser.add_argument(
        "--ip-lookup",
        help="parquet/csv with columns ip_id, ip holding the real addresses; "
        "without it, synthetic public IPv4 addresses are generated",
    )
    args = parser.parse_args()

    pl.Config.set_streaming_chunk_size(BATCH_ROWS)
    merged = resolve_ips(merge(args.df_1, args.df_2), args.ip_lookup)

    if args.out.endswith(".csv"):
        merged.sink_csv(args.out)
    else:
        # merged.sink_parquet(args.out)
        merged.sink_parquet(
            pl.PartitionBy(
                "output/",
                max_rows_per_file=1_000_000,
            )
        )
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
