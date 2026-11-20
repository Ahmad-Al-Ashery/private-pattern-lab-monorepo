"""Step 1: AMLNet CSV -> staging transactions, accounts and their labels.

Only whitelisted metadata fields are parsed: timestamp, location, device_info
and payment_method. The metadata of laundering rows also carries the answer
('layering', 'structuring', 'integration_info', 'sophistication' keys appear
only on those rows), and risk_indicators are AMLNet-only scores of unknown
provenance, so neither is read.

Amounts are converted to OMR unless the file is a Thawani export (already OMR).
AMLNet has no mule labels: every account gets is_mule = null (unknown), never 0.
"""

import polars as pl

import config
from common.io import write
from common.schema import (
    # ACCOUNT_FEATURES,
    # ACCOUNT_LABELS,
    TXN_FEATURES,
    TXN_LABELS,
    conform,
)

TIMESTAMP = (
    r"'timestamp': datetime\.datetime\((?P<y>\d+), (?P<mo>\d+), (?P<d>\d+), "
    r"(?P<h>\d+), (?P<mi>\d+)(?:, (?P<s>\d+))?(?:, (?P<us>\d+))?\)"
)
LOCATION = (
    r"'location': \{'city': '(?P<city>[^']*)', 'state': '(?P<state>[^']*)', "
    r"'country': '(?P<country>[^']*)', 'postcode': '(?P<postcode>[^']*)'\}"
)
DEVICE = (
    r"'device_info': \{'type': '(?P<device_type>[^']*)', 'os': '(?P<device_os>[^']*)', "
    r"'ip_address': '(?P<ip_address>[^']*)'\}"
)
PAYMENT_METHOD = r"'payment_method': '(?P<payment_method>[^']*)'"


def parse_metadata(lf: pl.LazyFrame) -> pl.LazyFrame:
    meta = pl.col("metadata")
    lf = lf.with_columns(
        meta.str.extract_groups(p).alias(f"_g{i}")
        for i, p in enumerate([TIMESTAMP, LOCATION, DEVICE, PAYMENT_METHOD])
    ).unnest("_g0", "_g1", "_g2", "_g3")
    part = lambda name: pl.col(name).cast(pl.Int32)
    return lf.with_columns(
        pl.datetime(
            part("y"),
            part("mo"),
            part("d"),
            part("h"),
            part("mi"),
            part("s").fill_null(0),
            part("us").fill_null(0),
            time_zone="UTC",
        ).alias("txn_timestamp")
    )


def account_type(name: pl.Expr) -> pl.Expr:
    # M = merchant, C = customer
    return (
        pl.when(name.str.starts_with("M"))
        .then(pl.lit("MERCHANT"))
        .when(name.str.starts_with("C"))
        .then(pl.lit("CUSTOMER"))
    )


def main() -> None:
    src = config.AMLNET_CSV
    rate = config.amlnet_to_omr(src)
    print(f"AMLNet: {src.name}, amount x {rate} -> {config.CURRENCY}")

    raw = pl.scan_csv(
        src,
        infer_schema_length=10_000,
        schema_overrides={
            "nameOrig": pl.String,
            "nameDest": pl.String,
            "txn_id": pl.String,
        },
    )
    df = parse_metadata(raw).collect()  # ~1M rows: small enough to hold once

    off = df.filter(
        (pl.col("txn_timestamp").dt.month() != pl.col("month"))
        | (pl.col("txn_timestamp").dt.day() != pl.col("day_of_month"))
        | (pl.col("txn_timestamp").dt.hour() != pl.col("hour"))
    ).height
    if off:
        raise ValueError(
            f"{off} rows: metadata timestamp disagrees with month/day/hour"
        )

    orig = pl.col("nameOrig")
    dest = pl.col("nameDest")
    typology = pl.col("laundering_typology")

    txns = conform(
        df,
        {
            "txn_id": pl.col("txn_id"),
            "partner": pl.lit(config.AMLNET_PARTNER),
            "txn_timestamp": pl.col("txn_timestamp"),
            "transaction_amount_value": pl.col("amount") * rate,
            "transaction_amount_currency": pl.lit(config.CURRENCY),
            "txn_type": pl.col("type"),
            "category_purpose": pl.col("category"),
            "local_instrument": pl.col("payment_method"),
            "account_id": orig,
            "payee_account_number": dest,
            "payee_account_type": account_type(dest),
            "device_type": pl.col("device_type").str.to_lowercase(),
            "ip_address": pl.col("ip_address"),
            "txn_status": pl.lit("APPROVED"),
        },
        TXN_FEATURES,
    )

    bad = df.filter(~typology.is_in(config.TYPOLOGIES)).height
    if bad:
        raise ValueError(
            f"{bad} rows with a laundering_typology outside {config.TYPOLOGIES}"
        )
    laundering = typology != "normal"
    labels = conform(
        df,
        {
            "txn_id": pl.col("txn_id"),
            "partner": pl.lit(config.AMLNET_PARTNER),
            "is_laundering": laundering.cast(pl.Int8),
            "typology": typology,
            "typology_native": pl.when(laundering)
            .then(pl.lit("amlnet:") + typology)
            .otherwise(pl.lit("normal")),
        },
        TXN_LABELS,
    )

    # # Every account seen on either side, with its first transaction and
    # # whether it took part in a laundering transaction.
    # ends = (
    #     pl.concat(
    #         [
    #             df.select(
    #                 orig.alias("account_id"), "txn_timestamp", laundering.alias("ml")
    #             ),
    #             df.select(
    #                 dest.alias("account_id"), "txn_timestamp", laundering.alias("ml")
    #             ),
    #         ]
    #     )
    #     .group_by("account_id")
    #     .agg(
    #         pl.col("txn_timestamp").min().alias("first_seen_time"),
    #         pl.col("ml").any().alias("in_laundering_txn"),
    #     )
    # )
    # accounts = conform(
    #     ends,
    #     {
    #         "account_id": pl.col("account_id"),
    #         "partner": pl.lit(config.AMLNET_PARTNER),
    #         "account_type": account_type(pl.col("account_id")),
    #         "first_seen_time": pl.col("first_seen_time"),
    #     },
    #     ACCOUNT_FEATURES,
    # )
    # account_labels = conform(
    #     ends,
    #     {
    #         "account_id": pl.col("account_id"),
    #         "partner": pl.lit(config.AMLNET_PARTNER),
    #         "in_laundering_txn": pl.col("in_laundering_txn"),
    #     },
    #     ACCOUNT_LABELS,
    # )

    out = config.AMLNET_STAGING
    write(txns, out / config.TXNS)
    write(labels, out / config.TXN_LABELS)
    # write(accounts, out / config.ACCOUNTS)
    # write(account_labels, out / config.ACCOUNT_LABELS)
    print(labels.group_by("typology").len().sort("len", descending=True))


if __name__ == "__main__":
    main()
