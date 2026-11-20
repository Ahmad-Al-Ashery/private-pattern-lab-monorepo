"""Step 3: label PhantomLedger transactions and accounts, drop what is neither.

1. Prove the audit link: every event must have its audit row, with the same
   timestamp and amount. Labels are only as good as this join.
2. Decide each transaction from audit fraud_type + channel (first match wins):
     laundering fraud_type, mapped fraud_* channel  -> typology from the channel
     laundering fraud_type, other channel           -> kept, typology null (report)
     any other fraud_type (scams, card fraud)        -> drop: fraud, not laundering
     fraud_* channel with no fraud_type             -> drop: inconsistent row
     camouflage_* channel (ring cover traffic)      -> drop
     either side is a bank GL account               -> drop: fee/interest posting
     otherwise                                       -> normal
3. Accounts: is_mule and mule_ring_id from mt_Account. A mule's onset is its
   first laundering payment; a mule with none gets its first kept transaction
   instead (onset_imputed = True). No mule and none of its transactions is dropped.

Writes transaction staging tables, account labels straight to output, and
reports/phantomledger_label_counts.csv.
"""

import polars as pl

import config
from common.io import clear, write
from common.schema import (
    # ACCOUNT_FEATURES,
    ACCOUNT_LABELS,
    TXN_FEATURES,
    TXN_LABELS,
    conform,
    utc_from_ms,
)

AMOUNT_TOLERANCE = 1e-6  # PhantomLedger writes shortest round-trip doubles


def verify_audit_link(raw: pl.LazyFrame) -> None:
    counts = (
        raw.select(
            pl.len().alias("rows"),
            pl.col("audit_ts_ms").is_null().sum().alias("no_audit_row"),
            (pl.col("audit_ts_ms") != pl.col("event_ts_ms"))
            .sum()
            .alias("timestamp_mismatch"),
            (
                pl.col("amount_present")
                & ((pl.col("amount") - pl.col("audit_amount")).abs() > AMOUNT_TOLERANCE)
            )
            .sum()
            .alias("amount_mismatch"),
        )
        .collect()
        .row(0, named=True)
    )
    print(f"audit link: {counts}")
    if (
        counts["no_audit_row"]
        or counts["timestamp_mismatch"]
        or counts["amount_mismatch"]
    ):
        raise ValueError(
            "mule_temporal events do not line up with the audit ledger by row_seq; "
            "labels would be wrong. Was the audit table written by the same run?"
        )


def decide(raw: pl.LazyFrame, accounts: pl.DataFrame) -> pl.LazyFrame:
    fraud_type = pl.col("fraud_type")
    channel = pl.col("sim_channel")
    gl = pl.lit(config.GL_ACCOUNT_TYPE)
    camouflage = pl.any_horizontal(
        channel.str.starts_with(p) for p in config.DROP_CHANNEL_PREFIXES
    )
    launder = fraud_type.is_in(config.LAUNDER_FRAUD_TYPES)
    mapped = channel.replace_strict(
        config.TYPOLOGY_BY_CHANNEL, default=None, return_dtype=pl.String
    )
    # A lookup, not a join: a join against the 40M-row stream may hash the stream.
    ids, types = accounts.get_column("account_id"), accounts.get_column("account_type")

    def account_type(column: str) -> pl.Expr:
        return pl.col(column).replace_strict(
            ids, types, default=None, return_dtype=pl.String
        )

    return raw.with_columns(
        account_type("src_account").alias("src_type"),
        account_type("dst_account").alias("dst_type"),
        mapped.alias("typology"),
    ).with_columns(
        pl.when(launder & pl.col("typology").is_not_null())
        .then(pl.lit("laundering"))
        .when(launder)
        .then(pl.lit("laundering_unmapped_channel"))
        .when(fraud_type.is_not_null())
        .then(pl.lit("drop:non_laundering_fraud"))
        .when(channel.str.starts_with("fraud_"))
        .then(pl.lit("drop:fraud_channel_without_fraud_type"))
        .when(camouflage)
        .then(pl.lit("drop:camouflage"))
        .when((pl.col("src_type") == gl) | (pl.col("dst_type") == gl))
        .then(pl.lit("drop:gl_posting"))
        .otherwise(pl.lit("normal"))
        .alias("decision")
    )


def transaction_tables(kept: pl.LazyFrame) -> tuple[pl.LazyFrame, pl.LazyFrame]:
    laundering = pl.col("decision") != "normal"
    features = conform(
        kept,
        {
            "txn_id": pl.col("txn_id"),
            "partner": pl.lit(config.PL_PARTNER),
            "txn_timestamp": utc_from_ms("event_ts_ms"),
            # a missing amount was exported as 0.0 with amount_present False
            "transaction_amount_value": pl.when(pl.col("amount_present")).then(
                pl.col("amount") * config.USD_TO_OMR
            ),
            "transaction_amount_currency": pl.lit(config.CURRENCY),
            "txn_type": pl.col("kind"),
            "transfer_type": pl.col("rail"),
            "channel": pl.col("channel"),
            "account_id": pl.col("src_account"),
            "payee_account_number": pl.col("dst_account"),
            "payee_account_type": pl.col("dst_type"),
            "device_id": pl.col("device_id"),
            "device_type": pl.col("device_type").str.to_lowercase(),
            # still the hashed ip_id; resolve_ips swaps in an IPv4
            "ip_address": pl.col("ip_id"),
            "txn_status": pl.lit("APPROVED"),
        },
        TXN_FEATURES,
    )
    labels = conform(
        kept,
        {
            "txn_id": pl.col("txn_id"),
            "partner": pl.lit(config.PL_PARTNER),
            "is_laundering": laundering.cast(pl.Int8),
            "typology": pl.when(laundering)
            .then(pl.col("typology"))
            .otherwise(pl.lit("normal")),
            "typology_native": pl.when(laundering)
            .then(pl.lit("pl:") + pl.col("sim_channel"))
            .otherwise(pl.lit("normal")),
            "fraud_type": pl.col("fraud_type"),
            "launder_ring_id": pl.when(laundering).then(pl.col("ring_id")),
        },
        TXN_LABELS,
    )
    return features, labels


def account_tables(kept: pl.LazyFrame, accounts: pl.DataFrame) -> pl.DataFrame:
    # ) -> tuple[pl.DataFrame, pl.DataFrame]:
    laundering = pl.col("decision") != "normal"
    ends = (
        pl.concat(
            [
                kept.select(
                    pl.col("src_account").alias("account_id"),
                    "event_ts_ms",
                    laundering.alias("ml"),
                ),
                kept.select(
                    pl.col("dst_account").alias("account_id"),
                    "event_ts_ms",
                    laundering.alias("ml"),
                ),
            ]
        )
        .group_by("account_id")
        .agg(
            pl.col("event_ts_ms").min().alias("first_txn_ts_ms"),
            pl.col("ml").any().alias("in_laundering_txn"),
        )
        .collect()
    )
    df = accounts.join(ends, on="account_id", how="left")

    mule = pl.col("is_mule") == 1
    # The simulator's effective clock falls back to first observation for a
    # mule that never laundered; only a different value is a real onset.
    real_onset = pl.when(
        mule & (pl.col("mule_label_effective_seq") != pl.col("first_seen_seq"))
    ).then(pl.col("mule_label_effective_ts_ms"))
    df = df.with_columns(
        pl.coalesce(real_onset, pl.when(mule).then(pl.col("first_txn_ts_ms"))).alias(
            "onset_ts_ms"
        ),
        (mule & real_onset.is_null() & pl.col("first_txn_ts_ms").is_not_null()).alias(
            "onset_imputed"
        ),
    )

    # features = conform(
    #     df,
    #     {
    #         "account_id": pl.col("account_id"),
    #         "partner": pl.lit(config.PL_PARTNER),
    #         "account_type": pl.col("account_type"),
    #         "is_external": pl.col("is_external"),
    #         "first_seen_time": pl.when(pl.col("first_seen_ts_ms") > 0).then(
    #             utc_from_ms("first_seen_ts_ms")
    #         ),
    #     },
    #     ACCOUNT_FEATURES,
    # )
    labels = conform(
        df,
        {
            "account_id": pl.col("account_id"),
            "partner": pl.lit(config.PL_PARTNER),
            "is_mule": pl.col("is_mule"),
            "mule_ring_id": pl.when(mule & (pl.col("mule_ring_id") >= 0)).then(
                pl.col("mule_ring_id")
            ),
            "onset_time": utc_from_ms("onset_ts_ms"),
            "onset_imputed": pl.when(mule).then(pl.col("onset_imputed")),
            "in_laundering_txn": pl.col("in_laundering_txn").fill_null(False),
        },
        ACCOUNT_LABELS,
    )
    # return features, labels
    return labels


def main() -> None:
    raw = pl.scan_parquet(config.PL_RAW_TXNS / "*.parquet")
    accounts = pl.read_parquet(config.PL_RAW / config.ACCOUNTS)

    verify_audit_link(raw)
    decided = decide(raw, accounts)

    counts = (
        decided.group_by("decision", "fraud_type", "sim_channel", "typology")
        .agg(pl.len().alias("rows"))
        .sort("decision", "rows", descending=[False, True])
        .collect()
    )
    config.REPORTS.mkdir(parents=True, exist_ok=True)
    counts.write_csv(config.REPORTS / "phantomledger_label_counts.csv")
    with pl.Config(tbl_rows=-1, fmt_str_lengths=40):
        print(
            counts.group_by("decision")
            .agg(pl.col("rows").sum())
            .sort("rows", descending=True)
        )
    unmapped = counts.filter(pl.col("decision") == "laundering_unmapped_channel")
    if unmapped.height:
        print(
            "WARNING: laundering rows on channels with no typology mapping (typology = null):"
        )
        print(unmapped)

    def kept(lf: pl.LazyFrame) -> pl.LazyFrame:
        return decide(lf, accounts).filter(~pl.col("decision").str.starts_with("drop:"))

    # Transactions go part by part (folder of parts per table), which keeps
    # peak memory at one part instead of growing with the whole corpus.
    out = config.PL_STAGING
    for name in (config.TXNS, config.TXN_LABELS):
        clear(out / name)
    for part in sorted(config.PL_RAW_TXNS.glob("*.parquet")):
        txn_features, txn_labels = transaction_tables(kept(pl.scan_parquet(part)))
        write(txn_features, out / config.TXNS / part.name)
        write(txn_labels, out / config.TXN_LABELS / part.name)

    acc_labels = account_tables(kept(raw), accounts)
    # acc_features, acc_labels = account_tables(kept(raw), accounts)
    # write(acc_features, out / config.ACCOUNTS)
    write(acc_labels, config.OUTPUT / config.ACCOUNT_LABELS)

    mules = acc_labels.filter(pl.col("is_mule") == 1)
    print(
        f"mules: {mules.height:,}, onset imputed: {mules.get_column('onset_imputed').sum():,}, "
        f"no transactions at all: {mules.get_column('onset_time').null_count():,}"
    )


if __name__ == "__main__":
    main()
