"""Step 2: PhantomLedger Postgres -> raw transaction parts and raw accounts.

Tables are read in chunks of txn numbers (T000000000123 -> 123), one table at
a time, and joined here, so memory stays bounded at ~40M transactions. Each
chunk of mule_temporal payments is joined with its participation edges and
with the audit ledger row of the same number (row_seq), which carries the
simulator's labels: is_fraud, fraud_type, ring_id and the real channel.
The audit amount and timestamp are kept so the label step can prove the link.

A finished part is skipped on a rerun; pass --force to rebuild all parts.
"""

import argparse

import polars as pl

import config
from common.io import tmp_path, write

S = config.PG_SCHEMA

# Participation edges per event kind: output column -> table. Each edge table
# has from_id = event id and to_id = the account / device / ip / token.
EDGES = {
    "payment": {
        "src_account": "mt_Transaction_From_Account",
        "dst_account": "mt_Transaction_To_Account",
        "device_id": "mt_Transaction_Used_Device",
        "ip_id": "mt_Transaction_Used_IP",
    },
    "zelle": {
        "src_account": "mt_Transfer_From_Account",
        "dst_account": "mt_Transfer_To_Account",
        "device_id": "mt_Transfer_Used_Device",
        "ip_id": "mt_Transfer_Used_IP",
        "src_token": "mt_Transfer_From_Token",
        "dst_token": "mt_Transfer_To_Token",
    },
}

EVENTS = {
    "payment": f"""
        SELECT transaction_id AS txn_id, 'payment' AS kind, amount, amount_present,
               payment_rail AS rail, channel, event_ts_ms, event_seq
        FROM {S}."mt_Payment_Transaction" WHERE {{where}}""",
    "zelle": f"""
        SELECT transfer_id AS txn_id, 'zelle' AS kind, amount, amount_present,
               'zelle' AS rail, channel, event_ts_ms, event_seq
        FROM {S}."mt_Zelle_Transfer" WHERE {{where}}""",
}
EVENT_ID = {"payment": "transaction_id", "zelle": "transfer_id"}


def query(sql: str) -> pl.DataFrame:
    return pl.read_database_uri(sql, config.PG_URI, engine="connectorx")


def in_chunk(id_column: str, lo: int, hi: int) -> str:
    n = f"substring({id_column} from 2)::bigint"
    return f"{n} > {lo} AND {n} <= {hi}"


def last_txn_number() -> int:
    parts = " UNION ALL ".join(
        f'SELECT max(substring({EVENT_ID[k]} from 2)::bigint) AS n FROM {S}."{t}"'
        for k, t in [
            ("payment", "mt_Payment_Transaction"),
            ("zelle", "mt_Zelle_Transfer"),
        ]
    )
    return int(query(f"SELECT coalesce(max(n), 0) AS n FROM ({parts}) x").item())


def edge(table: str, column: str, lo: int, hi: int) -> pl.DataFrame:
    df = query(
        f'SELECT from_id AS txn_id, to_id AS {column} FROM {S}."{table}" '
        f"WHERE {in_chunk('from_id', lo, hi)}"
    )
    if df.get_column("txn_id").is_duplicated().any():
        raise ValueError(f"{table}: more than one {column} for one event")
    return df


def events(kind: str, lo: int, hi: int) -> pl.DataFrame:
    df = query(EVENTS[kind].format(where=in_chunk(EVENT_ID[kind], lo, hi)))
    for column, table in EDGES[kind].items():
        df = df.join(edge(table, column, lo, hi), on="txn_id", how="left")
    return df


def audit(lo: int, hi: int) -> pl.DataFrame:
    return (
        query(
            f"SELECT row_seq, amount AS audit_amount, ts AS audit_ts, is_fraud, ring_id, "
            f"fraud_type, channel AS sim_channel FROM {config.AUDIT_TABLE} "
            f"WHERE row_seq > {lo} AND row_seq <= {hi}"
        )
        .with_columns(
            pl.col("row_seq").cast(pl.Int64),
            pl.col("audit_amount").cast(pl.Float64),
            pl.col("audit_ts")
            .cast(pl.Datetime("ms"))
            .dt.epoch("ms")
            .alias("audit_ts_ms"),
            pl.col("is_fraud").cast(pl.Int8),
            pl.col("ring_id").cast(pl.Int64),
            # the audit writes "no fraud" as an empty string
            pl.when(pl.col("fraud_type") != "")
            .then(pl.col("fraud_type"))
            .alias("fraud_type"),
        )
        .drop("audit_ts")
    )


def chunk(lo: int, hi: int, devices: pl.DataFrame) -> pl.DataFrame:
    df = pl.concat(
        [events("payment", lo, hi), events("zelle", lo, hi)], how="diagonal_relaxed"
    )
    if df.get_column("txn_id").is_duplicated().any():
        raise ValueError(f"chunk ({lo}, {hi}]: an event id is both payment and zelle")
    n = df.height
    df = (
        df.with_columns(
            pl.col("txn_id").str.slice(1).cast(pl.Int64).alias("row_seq"),
            pl.col("amount").cast(pl.Float64),
            (pl.col("amount_present") == "True").alias("amount_present"),
            pl.col("event_ts_ms", "event_seq").cast(pl.Int64),
        )
        .join(devices, on="device_id", how="left")
        .join(audit(lo, hi), on="row_seq", how="left")
        .sort("event_seq")
    )
    assert df.height == n, "a join duplicated rows"
    return df


def extract_accounts() -> None:
    accounts = query(f"""SELECT id AS account_id, account_type, is_external,
                   first_seen_seq, first_seen_ts_ms, is_mule, mule_ring_id,
                   mule_label_effective_seq, mule_label_effective_ts_ms
            FROM {S}."mt_Account" """).with_columns(
        (pl.col("is_external") == "True").alias("is_external"),
        pl.col("is_mule").cast(pl.Int8),
        pl.col("mule_ring_id").cast(pl.Int32),
        pl.col(
            "first_seen_seq",
            "first_seen_ts_ms",
            "mule_label_effective_seq",
            "mule_label_effective_ts_ms",
        ).cast(pl.Int64),
    )
    write(accounts, config.PL_RAW / config.ACCOUNTS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="rebuild existing parts")
    args = parser.parse_args()

    extract_accounts()
    devices = query(f'SELECT id AS device_id, device_type FROM {S}."mt_Device"')

    last = last_txn_number()
    step = config.CHUNK_ROWS
    total = 0
    config.PL_RAW_TXNS.mkdir(parents=True, exist_ok=True)
    for i, lo in enumerate(range(0, last, step)):
        hi = min(lo + step, last)
        part = config.PL_RAW_TXNS / f"part-{i:05d}.parquet"
        if part.exists() and not args.force:
            print(f"  skip {part.name} (exists)")
            continue
        df = chunk(lo, hi, devices)
        tmp = tmp_path(part)
        df.write_parquet(tmp)
        tmp.replace(part)
        total += df.height
        print(f"  {part.name}: txns ({lo:,}, {hi:,}] -> {df.height:,} rows")
    print(f"PhantomLedger: {total:,} transactions extracted (last txn number {last:,})")


if __name__ == "__main__":
    main()
