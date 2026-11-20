"""ClickHouse → AMLNet frame for production ETL. Never use localhost."""

from __future__ import annotations

from collections import defaultdict
import logging
import os
from datetime import datetime, timedelta, timezone

import clickhouse_connect
import pandas as pd

logger = logging.getLogger(__name__)

CLICKHOUSE_HOST = os.environ.get(
    "CLICKHOUSE_HOST",
    "chi-clickhouse-cluster-clickhouse-0-0.clickhouse.svc.cluster.local",
)
CLICKHOUSE_PORT = int(os.environ.get("CLICKHOUSE_PORT", "8123"))
CLICKHOUSE_USER = os.environ.get("CLICKHOUSE_USER", "default")
CLICKHOUSE_PASSWORD = os.environ.get("CLICKHOUSE_PASSWORD", "password")
CLICKHOUSE_DATABASE = os.environ.get("CLICKHOUSE_DATABASE", "default")
CLICKHOUSE_TABLE = os.environ.get("CLICKHOUSE_TABLE", "transactions")
HISTORY_DAYS = int(os.environ.get("INFERENCE_HISTORY_DAYS", "90"))

SELECT_COLS = (
    "txn_id",
    "txn_timestamp",
    "txn_type",
    "category_purpose",
    "transaction_amount_value",
    "customer_id",
    "payer_account_number",
    "payee_account_number",
    "account_id",
    "counter_account_number",
    "primary_account_number",
    "wallet_id",
    "card_acceptor_id",
    "merchant_name",
    "device_id",
    "ip_address",
    "device",
    "channel",
    "txn_status",
    "response_code",
    "post_transaction_balance",
)
HISTORY_ID_COLS = (
    "payer_account_number",
    "payee_account_number",
    "account_id",
    "counter_account_number",
    "primary_account_number",
    "wallet_id",
    "customer_id",
    "card_acceptor_id",
    "merchant_name",
)
_BLANK = frozenset({"", "nan", "none", "nat", "<na>"})
_ORIG_BY_TYPE: dict[str, tuple[tuple[str, str], ...]] = {
    "LOAD": (
        ("CARD", "primary_account_number"),
        ("ACCOUNT", "payer_account_number"),
    ),
    "ACH_DEBIT": (
        ("ACCOUNT", "payer_account_number"),
        ("ACCOUNT", "account_id"),
        ("CARD", "primary_account_number"),
        ("CUSTOMER", "customer_id"),
    ),
}
_ORIG_DEFAULT: tuple[tuple[str, str], ...] = (
    ("ACCOUNT", "payer_account_number"),
    ("ACCOUNT", "account_id"),
    ("CARD", "primary_account_number"),
    ("CUSTOMER", "customer_id"),
)
_DEST_BY_TYPE: dict[str, tuple[tuple[str, str], ...]] = {
    "LOAD": (
        ("WALLET", "wallet_id"),
        ("ACCOUNT", "account_id"),
        ("CUSTOMER", "customer_id"),
    ),
    "ACH_DEBIT": (
        ("ACCOUNT", "payee_account_number"),
        ("ACCOUNT", "counter_account_number"),
        ("MERCHANT", "card_acceptor_id"),
        ("MERCHANT", "merchant_name"),
    ),
}
_DEST_DEFAULT: tuple[tuple[str, str], ...] = (
    ("ACCOUNT", "payee_account_number"),
    ("ACCOUNT", "counter_account_number"),
    ("MERCHANT", "card_acceptor_id"),
)
_REVERSE_COLS = {
    "payer_account_number": "payee_account_number",
    "payee_account_number": "payer_account_number",
    "account_id": "counter_account_number",
    "counter_account_number": "account_id",
}


def connect(
    *,
    host: str | None = None,
    port: int | None = None,
    username: str | None = None,
    password: str | None = None,
    database: str | None = None,
):
    host = host or CLICKHOUSE_HOST
    return clickhouse_connect.get_client(
        host=host,
        port=int(port or CLICKHOUSE_PORT),
        username=username or CLICKHOUSE_USER,
        password=password if password is not None else CLICKHOUSE_PASSWORD,
        database=database or CLICKHOUSE_DATABASE,
    )


def _table() -> str:
    return f"{CLICKHOUSE_DATABASE}.{CLICKHOUSE_TABLE}"


def _select_sql() -> str:
    cols = ", ".join(SELECT_COLS)
    return f"SELECT {cols} FROM {_table()} FINAL"


def fetch_batch(
    client,
    *,
    cursor_ts: datetime | None,
    cursor_txn_id: str | None,
    limit: int,
) -> pd.DataFrame:
    """Next ``limit`` rows after the watermark. No 90-day filter."""

    if limit < 1:
        raise ValueError("batch limit must be >= 1")
    ts = cursor_ts or datetime(2026, 8, 1, tzinfo=timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    tid = cursor_txn_id or ""
    sql = (
        f"{_select_sql()} "
        "WHERE (txn_timestamp, txn_id) > ({ts:DateTime64(3)}, {tid:String}) "
        "ORDER BY txn_timestamp, txn_id "
        "LIMIT {n:UInt32}"
    )
    logger.info("ClickHouse batch after (%s, %s) limit %s", ts, tid, limit)
    debug_sql = (
        sql.replace(
            "{ts:DateTime64(3)}", f"'{ts.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}'"
        )
        .replace("{tid:String}", f"'{tid}'")
        .replace("{n:UInt32}", str(limit))
    )
    return client.query_df(debug_sql)


def fetch_history(
    client,
    *,
    by_column: dict[str, list[str]],
    start: datetime,
    end: datetime,
) -> pd.DataFrame:
    """Last N days, scraped per mapped source column (not a bag of IDs)."""

    clauses: list[str] = []
    params: dict[str, object] = {}
    for index, (col, ids) in enumerate(by_column.items()):
        if col not in HISTORY_ID_COLS or not ids:
            continue
        key = f"ids{index}"
        clauses.append(f"{col} IN {{{key}:Array(String)}}")
        params[key] = list(ids)
    if not clauses:
        return pd.DataFrame()
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    params["start"] = start
    params["end"] = end
    sql = (
        f"{_select_sql()} "
        "WHERE txn_timestamp >= {start:DateTime64(3)} "
        "AND txn_timestamp <= {end:DateTime64(3)} "
        "AND (" + " OR ".join(clauses) + ")"
    )
    logger.info(
        "ClickHouse history %s .. %s columns %s",
        start,
        end,
        {col: len(ids) for col, ids in by_column.items() if ids},
    )
    return client.query_df(sql, parameters=params)


def _clean(value: object) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if not text or text.lower() in _BLANK:
        return ""
    return text


def _pick(row: pd.Series, pairs: tuple[tuple[str, str], ...]) -> tuple[str, str]:
    for kind, col in pairs:
        if col not in row.index:
            continue
        raw = _clean(row[col])
        if raw:
            return f"{kind}:{raw}", col
    return "", ""


def map_transactions(raw: pd.DataFrame) -> pd.DataFrame:
    """Map ledger columns to the AMLNet frame ETL extract expects."""

    if raw is None or raw.empty:
        return pd.DataFrame()
    df = raw.copy()
    rename = {
        "transaction_amount_value": "amount",
        "txn_timestamp": "timestamp",
        "txn_type": "type",
        "category_purpose": "category",
    }
    df = df.rename(columns={k: v for k, v in rename.items() if k in df.columns})
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    df = df.dropna(subset=["amount", "timestamp"]).reset_index(drop=True)
    origs: list[str] = []
    orig_src: list[str] = []
    dests: list[str] = []
    dest_src: list[str] = []
    types = (
        df["type"].astype(str).str.strip().str.upper()
        if "type" in df.columns
        else pd.Series([""] * len(df))
    )
    for idx, row in df.iterrows():
        txn_type = str(types.iloc[int(idx)])
        orig, ocol = _pick(row, _ORIG_BY_TYPE.get(txn_type, _ORIG_DEFAULT))
        dest, dcol = _pick(row, _DEST_BY_TYPE.get(txn_type, _DEST_DEFAULT))
        origs.append(orig)
        orig_src.append(ocol)
        dests.append(dest)
        dest_src.append(dcol)
    df["nameOrig"] = origs
    df["nameOrig_source"] = orig_src
    df["nameDest"] = dests
    df["nameDest_source"] = dest_src
    df["txn_id"] = df["txn_id"].astype(str)
    if "customer_id" in df.columns:
        df["customer_id"] = df["customer_id"].astype(str)
    for col in ("payer_account_number", "payee_account_number"):
        if col in df.columns:
            df[col] = df[col].astype(str)
    df["hour"] = df["timestamp"].dt.hour
    df["day_of_week"] = df["timestamp"].dt.dayofweek
    df["day_of_month"] = df["timestamp"].dt.day
    df["month"] = df["timestamp"].dt.month
    if "type" not in df.columns:
        df["type"] = ""
    if "category" not in df.columns:
        df["category"] = ""
    df["type"] = df["type"].astype(str)
    df["category"] = df["category"].astype(str)
    return df.sort_values(["timestamp", "txn_id"], kind="mergesort").reset_index(
        drop=True
    )


def _history_by_column(batch: pd.DataFrame) -> dict[str, list[str]]:
    """Map each winning source column to the raw IDs to scrape."""

    by_column: dict[str, set[str]] = defaultdict(set)
    for _, row in batch.iterrows():
        for side in ("nameOrig_source", "nameDest_source"):
            col = _clean(row.get(side, ""))
            if col not in HISTORY_ID_COLS:
                continue
            raw = _clean(row[col]) if col in row.index else ""
            if not raw:
                continue
            by_column[col].add(raw)
            reverse = _REVERSE_COLS.get(col)
            if reverse:
                by_column[reverse].add(raw)
    return {col: sorted(ids) for col, ids in by_column.items()}


def load_batch_with_history(
    client,
    *,
    cursor_ts: datetime | None,
    cursor_txn_id: str | None,
    limit: int,
    history_days: int | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Return (batch_frame, combined_frame).

    combined_frame is the batch plus 90d txs scraped using each row's
    ``nameOrig_source`` / ``nameDest_source`` column (payer↔payee reverse
    for ACCOUNT ids). Not a full-table 90-day scan.
    """

    days = HISTORY_DAYS if history_days is None else history_days
    batch = map_transactions(
        fetch_batch(
            client, cursor_ts=cursor_ts, cursor_txn_id=cursor_txn_id, limit=limit
        )
    )
    if batch.empty:
        return batch, batch
    start = batch["timestamp"].min().to_pydatetime() - timedelta(days=days)
    end = batch["timestamp"].max().to_pydatetime()
    history = map_transactions(
        fetch_history(client, by_column=_history_by_column(batch), start=start, end=end)
    )
    if history.empty:
        combined = batch
    else:
        combined = pd.concat([history, batch], ignore_index=True)
        combined = combined.drop_duplicates(subset=["txn_id"], keep="last")
        combined = combined.sort_values(
            ["timestamp", "txn_id"], kind="mergesort"
        ).reset_index(drop=True)
    return batch, combined
