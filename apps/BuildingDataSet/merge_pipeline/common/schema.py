"""Column contracts for the four tables each source produces.

Features and labels live in separate files joined on txn_id / account_id, so a
label can never slip into a feature matrix by accident. Ring ids are labels.
"""

import polars as pl

UTC_MS = pl.Datetime("ms", "UTC")

TXN_FEATURES = {
    "txn_id": pl.String,
    "partner": pl.String,
    "txn_timestamp": UTC_MS,
    "transaction_amount_value": pl.Float64,
    "transaction_amount_currency": pl.String,
    "txn_type": pl.String,
    "category_purpose": pl.String,
    "transfer_type": pl.String,
    "channel": pl.String,
    "local_instrument": pl.String,
    "account_id": pl.String,
    "payee_account_number": pl.String,
    "payee_account_type": pl.String,
    "device_id": pl.String,
    "device_type": pl.String,
    "ip_address": pl.String,
    "txn_status": pl.String,
}

TXN_LABELS = {
    "txn_id": pl.String,
    "partner": pl.String,
    "is_laundering": pl.Int8,
    # normal / layering / structuring / integration (null: laundering whose
    # channel has no mapping yet, see reports/phantomledger_label_counts.csv)
    "typology": pl.String,
    # the source's own label, e.g. amlnet:structuring, pl:fraud_funnel_out
    "typology_native": pl.String,
    "fraud_type": pl.String,
    "launder_ring_id": pl.Int64,
}

ACCOUNT_FEATURES = {
    "account_id": pl.String,
    "partner": pl.String,
    "account_type": pl.String,
    "is_external": pl.Boolean,
    "first_seen_time": UTC_MS,
}

ACCOUNT_LABELS = {
    "account_id": pl.String,
    "partner": pl.String,
    # 1/0 for PhantomLedger; null (unknown) for AMLNet, which has no mule labels
    "is_mule": pl.Int8,
    "mule_ring_id": pl.Int32,
    "onset_time": UTC_MS,
    # True when the simulator gave no laundering onset and the account's first
    # transaction was used instead
    "onset_imputed": pl.Boolean,
    "in_laundering_txn": pl.Boolean,
}


def conform(frame, columns: dict[str, pl.Expr], schema: dict):
    """Select the given columns, fill the rest with nulls, and apply schema types and order."""
    unknown = columns.keys() - schema.keys()
    if unknown:
        raise KeyError(f"columns not in schema: {sorted(unknown)}")
    return frame.select(
        columns.get(name, pl.lit(None)).cast(dtype).alias(name)
        for name, dtype in schema.items()
    )


def utc_from_ms(column: str) -> pl.Expr:
    return pl.from_epoch(column, time_unit="ms").dt.replace_time_zone("UTC")
