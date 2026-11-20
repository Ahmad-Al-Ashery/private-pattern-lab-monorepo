"""Step 6: validate the merged output. Exits 1 if any hard check fails.

Hard checks: transaction keys unique and features/labels 1:1, account labels
unique and PhantomLedger-only, no IP shared between sources, label values
valid, no label-like column among the transaction features.
Warnings: laundering rows with no typology, and mule labels that disagree with
the laundering transactions they took part in.
"""

import sys

import polars as pl

import config
from common.io import scan

LABEL_WORDS = ["mule", "ring", "fraud", "launder", "typology", "label", "onset"]

failures: list[str] = []
warnings: list[str] = []


def check(ok: bool, message: str) -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {message}")
    if not ok:
        failures.append(message)


def warn(ok: bool, message: str) -> None:
    print(f"  [{'ok' if ok else 'warn'}] {message}")
    if not ok:
        warnings.append(message)


def one_to_one(
    features: pl.LazyFrame, labels: pl.LazyFrame, key: str, what: str
) -> None:
    f = features.select(pl.len(), pl.col(key).n_unique().alias("u")).collect().row(0)
    l = labels.select(pl.len(), pl.col(key).n_unique().alias("u")).collect().row(0)
    check(f[0] == f[1], f"{what}: {key} unique in features ({f[0]:,} rows)")
    check(l[0] == l[1], f"{what}: {key} unique in labels ({l[0]:,} rows)")
    orphan = features.join(labels, on=key, how="anti").select(pl.len()).collect().item()
    extra = labels.join(features, on=key, how="anti").select(pl.len()).collect().item()
    check(orphan == 0 and extra == 0, f"{what}: every row has exactly one label row")


def main() -> None:
    out = config.OUTPUT
    txns = scan(out, config.TXNS)
    txn_labels = scan(out, config.TXN_LABELS)
    account_labels = scan(out, config.ACCOUNT_LABELS)

    print("keys")
    one_to_one(txns, txn_labels, "txn_id", "transactions")
    labels_n = (
        account_labels.select(pl.len(), pl.col("account_id").n_unique().alias("u"))
        .collect()
        .row(0)
    )
    check(
        labels_n[0] == labels_n[1],
        f"accounts: account_id unique in labels ({labels_n[0]:,} rows)",
    )

    print("sources stay separate")
    shared_ips = (
        txns.filter(pl.col("ip_address").is_not_null())
        .group_by("ip_address")
        .agg(pl.col("partner").n_unique().alias("n"))
        .filter(pl.col("n") > 1)
        .select(pl.len())
        .collect()
        .item()
    )
    check(shared_ips == 0, f"no IP used by both sources ({shared_ips:,} shared)")

    print("labels")
    leaky = [
        c
        for c in txns.collect_schema().names()
        if any(w in c.lower() for w in LABEL_WORDS)
    ]
    check(not leaky, f"no label-like column among features {leaky or ''}")
    bad_typology = (
        txn_labels.filter(
            pl.col("typology").is_not_null()
            & ~pl.col("typology").is_in(config.TYPOLOGIES)
        )
        .select(pl.len())
        .collect()
        .item()
    )
    check(bad_typology == 0, f"typology values within {config.TYPOLOGIES}")
    inconsistent = (
        txn_labels.filter(
            (pl.col("typology") == "normal") != (pl.col("is_laundering") == 0)
        )
        .select(pl.len())
        .collect()
        .item()
    )
    check(inconsistent == 0, "is_laundering = 0 exactly when typology = normal")
    amlnet_accounts = (
        account_labels.filter(pl.col("partner") == config.AMLNET_PARTNER)
        .select(pl.len())
        .collect()
        .item()
    )
    check(amlnet_accounts == 0, "account labels are PhantomLedger only")
    untyped = (
        txn_labels.filter(pl.col("typology").is_null())
        .select(pl.len())
        .collect()
        .item()
    )
    warn(untyped == 0, f"laundering rows with no typology mapping: {untyped:,}")

    print("mule labels agree with laundering transactions (PhantomLedger)")
    ml = (
        txn_labels.filter(
            (pl.col("partner") == config.PL_PARTNER) & (pl.col("is_laundering") == 1)
        )
        .select("txn_id", "launder_ring_id")
        .join(
            txns.select(
                "txn_id", "account_id", "payee_account_number", "txn_timestamp"
            ),
            on="txn_id",
        )
    )
    per_account = (
        pl.concat(
            [
                ml.select(pl.col("account_id"), "txn_timestamp", "launder_ring_id"),
                ml.select(
                    pl.col("payee_account_number").alias("account_id"),
                    "txn_timestamp",
                    "launder_ring_id",
                ),
            ]
        )
        .group_by("account_id")
        .agg(
            pl.col("txn_timestamp").min().alias("first_ml"),
            pl.col("launder_ring_id").unique().alias("rings"),
        )
    )
    mules = (
        account_labels.filter(
            (pl.col("partner") == config.PL_PARTNER) & (pl.col("is_mule") == 1)
        )
        .join(per_account, on="account_id", how="left")
        .collect()
    )
    real = mules.filter(~pl.col("onset_imputed"))
    late = real.filter(pl.col("onset_time") != pl.col("first_ml")).height
    warn(
        late == 0,
        f"onset = first laundering txn for mules with a simulator onset ({late:,} of {real.height:,} differ)",
    )
    no_ring = mules.filter(
        pl.col("mule_ring_id").is_not_null()
        & pl.col("rings").is_not_null()
        & ~pl.col("rings").list.contains(pl.col("mule_ring_id"))
    ).height
    warn(
        no_ring == 0,
        f"home ring appears among the mule's laundering txn rings ({no_ring:,} do not)",
    )
    silent = mules.get_column("onset_time").null_count()
    warn(silent == 0, f"mules with no transaction at all (no onset): {silent:,}")

    print("\ntransaction labels")
    with pl.Config(tbl_rows=-1):
        print(
            txn_labels.group_by("partner", "typology")
            .agg(pl.len())
            .sort("partner", "len")
            .collect()
        )
        print("account labels")
        print(
            account_labels.group_by("partner", "is_mule")
            .agg(pl.len(), pl.col("onset_imputed").sum().alias("onset_imputed"))
            .sort("partner", "is_mule")
            .collect()
        )

    print(f"\n{len(failures)} failed, {len(warnings)} warnings")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
