"""Step 7: behaviour profile of every native typology in both sources.

One row per (partner, typology_native): how many transactions and senders,
transactions per sender, fan-out and fan-in, and the amount distribution.
Use it to check config.TYPOLOGY_BY_CHANNEL: a PhantomLedger channel should map
to the AMLNet class it behaves like, not the one with the closest name.

Writes reports/typology_profile.csv.
"""

import polars as pl

import config
from common.io import scan


def main() -> None:
    rows = (
        scan(config.OUTPUT, config.TXN_LABELS)
        .filter(pl.col("is_laundering") == 1)
        .select("txn_id", "partner", "typology", "typology_native")
        .join(
            scan(config.OUTPUT, config.TXNS).select(
                "txn_id",
                "account_id",
                "payee_account_number",
                "transaction_amount_value",
            ),
            on="txn_id",
        )
    )
    keys = ["partner", "typology_native", "typology"]
    senders = rows.group_by(*keys, "account_id").agg(
        pl.len().alias("n"), pl.col("payee_account_number").n_unique().alias("fan_out")
    )
    receivers = rows.group_by(*keys, "payee_account_number").agg(
        pl.col("account_id").n_unique().alias("fan_in")
    )
    amount = pl.col("transaction_amount_value")
    profile = (
        rows.group_by(keys)
        .agg(
            pl.len().alias("txns"),
            pl.col("account_id").n_unique().alias("senders"),
            pl.col("payee_account_number").n_unique().alias("receivers"),
            amount.median().alias("amount_median"),
            amount.quantile(0.9).alias("amount_p90"),
            (amount.std() / amount.mean()).alias("amount_cv"),
        )
        .join(
            senders.group_by(keys).agg(
                pl.col("n").mean().alias("txns_per_sender"),
                pl.col("fan_out").mean().alias("fan_out_mean"),
                pl.col("fan_out").max().alias("fan_out_max"),
            ),
            on=keys,
        )
        .join(
            receivers.group_by(keys).agg(
                pl.col("fan_in").mean().alias("fan_in_mean"),
                pl.col("fan_in").max().alias("fan_in_max"),
            ),
            on=keys,
        )
        .sort("typology", "partner", "txns", descending=[False, False, True])
        .collect()
    )
    config.REPORTS.mkdir(parents=True, exist_ok=True)
    profile.write_csv(config.REPORTS / "typology_profile.csv")
    with pl.Config(tbl_rows=-1, tbl_cols=-1, tbl_width_chars=200, float_precision=2):
        print(profile)


if __name__ == "__main__":
    main()
