"""ClickHouse login batch + history. Delegates to ETL.clickhouse."""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from ETL.clickhouse import connect, load_batch_with_history

__all__ = ["connect", "load_batch_with_history"]


def next_batch(
    *,
    cursor_ts: datetime | None,
    cursor_login_id: str | None,
    limit: int,
    window_days: float,
    own_days: float,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    client = connect()
    try:
        return load_batch_with_history(
            client,
            cursor_ts=cursor_ts,
            cursor_login_id=cursor_login_id,
            limit=limit,
            window_days=window_days,
            own_days=own_days,
        )
    finally:
        client.close()
