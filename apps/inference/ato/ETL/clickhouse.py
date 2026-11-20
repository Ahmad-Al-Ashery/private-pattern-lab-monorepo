"""ClickHouse logins → the typed login frame the ATO context expects. Never use localhost.

The login table carries the RBA dataset columns in snake_case, except the login id, which is a UUID4.
``map_logins`` applies the same cleaning as ``atognn.store._typed_csv``: trimmed strings, ``-`` and
empty become null, region / city identity is the full geo path.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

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
CLICKHOUSE_LOGIN_TABLE = os.environ.get("CLICKHOUSE_LOGIN_TABLE", "logins")
START_TS = datetime(2026, 8, 1, tzinfo=timezone.utc)

# ClickHouse column -> internal name. ``is_account_takeover`` is a label and is never read.
COLUMNS = {
    "id": "login_id",
    "login_timestamp": "timestamp",
    "user_id": "user_id",
    "round_trip_time_ms": "rtt",
    "ip_address": "ip",
    "country": "country",
    "region": "region_name",
    "city": "city_name",
    "asn": "asn",
    "user_agent_string": "ua",
    "browser_name_and_version": "browser",
    "os_name_and_version": "os",
    "device_type": "device",
    "login_successful": "success",
    "is_attack_ip": "attack_ip",
}
OPTIONAL = ("round_trip_time_ms", "is_attack_ip")
CATEGORIES = ("ip", "country", "region_name", "city_name", "asn", "ua", "browser", "os", "device")
_BLANK = frozenset({"", "-", "nan", "none", "nat", "<na>"})


def connect(
    *,
    host: str | None = None,
    port: int | None = None,
    username: str | None = None,
    password: str | None = None,
    database: str | None = None,
):
    import clickhouse_connect

    host = host or CLICKHOUSE_HOST
    return clickhouse_connect.get_client(
        host=host,
        port=int(port or CLICKHOUSE_PORT),
        username=username or CLICKHOUSE_USER,
        password=password if password is not None else CLICKHOUSE_PASSWORD,
        database=database or CLICKHOUSE_DATABASE,
    )


def _table() -> str:
    return f"{CLICKHOUSE_DATABASE}.{CLICKHOUSE_LOGIN_TABLE}"


def _present_columns(client) -> list[str]:
    rows = client.query(
        "SELECT name FROM system.columns WHERE database = {db:String} AND table = {t:String}",
        parameters={"db": CLICKHOUSE_DATABASE, "t": CLICKHOUSE_LOGIN_TABLE},
    ).result_rows
    present = {row[0] for row in rows}
    missing = [c for c in COLUMNS if c not in present and c not in OPTIONAL]
    if missing:
        raise KeyError(f"{_table()} is missing column(s) {missing}")
    return [c for c in COLUMNS if c in present]


def _select_sql(columns: list[str]) -> str:
    cols = ", ".join("toString(id) AS id" if c == "id" else c for c in columns)
    return f"SELECT {cols} FROM {_table()} FINAL"


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def fetch_batch(
    client,
    columns: list[str],
    *,
    cursor_ts: datetime | None,
    cursor_login_id: str | None,
    limit: int,
) -> pd.DataFrame:
    """Next ``limit`` logins after the watermark ``(login_timestamp, id)``."""

    if limit < 1:
        raise ValueError("batch limit must be >= 1")
    ts = _utc(cursor_ts or START_TS)
    lid = cursor_login_id or ""
    sql = (
        f"{_select_sql(columns)} "
        "WHERE (login_timestamp, toString(id)) > ({ts:DateTime64(3)}, {lid:String}) "
        "ORDER BY login_timestamp, toString(id) "
        "LIMIT {n:UInt32}"
    )
    logger.info("ClickHouse login batch after (%s, %s) limit %s", ts, lid, limit)
    return client.query_df(sql, parameters={"ts": ts, "lid": lid, "n": limit})


def fetch_window(client, columns: list[str], *, start: datetime, end: datetime) -> pd.DataFrame:
    """Every login in [start, end]: global popularity, IP/UA neighbourhood, linked accounts."""

    sql = (
        f"{_select_sql(columns)} "
        "WHERE login_timestamp >= {start:DateTime64(3)} AND login_timestamp <= {end:DateTime64(3)}"
    )
    logger.info("ClickHouse login window %s .. %s", start, end)
    return client.query_df(sql, parameters={"start": _utc(start), "end": _utc(end)})


def fetch_users(
    client, columns: list[str], *, users: list[str], start: datetime, end: datetime
) -> pd.DataFrame:
    """The batch accounts' own past logins in [start, end]."""

    if not users:
        return pd.DataFrame(columns=columns)
    sql = (
        f"{_select_sql(columns)} "
        "WHERE login_timestamp >= {start:DateTime64(3)} AND login_timestamp <= {end:DateTime64(3)} "
        "AND toString(user_id) IN {users:Array(String)}"
    )
    logger.info("ClickHouse own history of %d accounts %s .. %s", len(users), start, end)
    return client.query_df(
        sql, parameters={"start": _utc(start), "end": _utc(end), "users": users}
    )


def _text(series: pd.Series) -> pd.Series:
    text = series.astype("string").str.strip()
    return text.mask(text.isna() | text.str.lower().isin(_BLANK))


def _flag(series: pd.Series) -> pd.Series:
    if pd.api.types.is_bool_dtype(series) or pd.api.types.is_numeric_dtype(series):
        return series.fillna(0).astype(bool)
    return series.astype("string").str.strip().str.lower().isin(["true", "1"]).fillna(False).astype(bool)


def map_logins(raw: pd.DataFrame) -> pd.DataFrame:
    """Typed login frame: login_id, ts_ms, user_id, rtt, success, attack_ip and the entity values."""

    out_cols = [
        "login_id", "timestamp", "ts_ms", "user_id", "rtt", "success", "attack_ip",
        "ip", "asn", "country", "region", "city", "ua", "browser", "os", "device",
    ]
    if raw is None or raw.empty:
        return pd.DataFrame(columns=out_cols)
    df = raw.rename(columns=COLUMNS).copy()
    df["login_id"] = [str(uuid.UUID(str(v))) for v in df["login_id"]]
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["ts_ms"] = (df["timestamp"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(milliseconds=1)
    df["user_id"] = _text(df["user_id"])
    df = df[df["user_id"].notna()]
    df["rtt"] = pd.to_numeric(df["rtt"], errors="coerce") if "rtt" in df else float("nan")
    df["success"] = _flag(df["success"])
    df["attack_ip"] = _flag(df["attack_ip"]) if "attack_ip" in df else False
    for col in CATEGORIES:
        df[col] = _text(df[col])
    # Region / city names repeat across countries, so their node identity is the full geo path.
    country = df["country"].fillna("?")
    df["region"] = (country + "|" + df["region_name"]).where(df["region_name"].notna())
    df["city"] = (country + "|" + df["region_name"].fillna("?") + "|" + df["city_name"]).where(
        df["city_name"].notna()
    )
    df = df[out_cols].sort_values(["ts_ms", "login_id"], kind="mergesort")
    return df.drop_duplicates("login_id", keep="last").reset_index(drop=True)


def load_batch_with_history(
    client,
    *,
    cursor_ts: datetime | None,
    cursor_login_id: str | None,
    limit: int,
    window_days: float,
    own_days: float,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (batch, frame).

    frame = every login in [batch_start - window_days, batch_end] plus the batch accounts' own logins in
    [batch_end - own_days, batch_end], cut at the batch's last ``(login_timestamp, id)``.
    """

    columns = _present_columns(client)
    batch = map_logins(
        fetch_batch(
            client, columns, cursor_ts=cursor_ts, cursor_login_id=cursor_login_id, limit=limit
        )
    )
    if batch.empty:
        return batch, batch
    first = batch["timestamp"].min().to_pydatetime()
    last = batch["timestamp"].max().to_pydatetime()
    window = map_logins(
        fetch_window(client, columns, start=first - timedelta(days=window_days), end=last)
    )
    own = map_logins(
        fetch_users(
            client,
            columns,
            users=sorted(batch["user_id"].unique()),
            start=last - timedelta(days=own_days),
            end=last,
        )
    )
    frame = pd.concat([own, window, batch], ignore_index=True)
    frame = frame.drop_duplicates("login_id", keep="last")
    end_ms, end_id = int(batch["ts_ms"].iloc[-1]), batch["login_id"].iloc[-1]
    frame = frame[(frame["ts_ms"] < end_ms) | ((frame["ts_ms"] == end_ms) & (frame["login_id"] <= end_id))]
    frame = frame.sort_values(["ts_ms", "login_id"], kind="mergesort").reset_index(drop=True)
    return batch, frame
