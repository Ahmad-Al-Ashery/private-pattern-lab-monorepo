"""ClickHouse batch + account-scoped history. Delegates to ETL.clickhouse."""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from patternlab.aml.etl.clickhouse import connect, load_batch_with_history

__all__ = ["connect", "load_batch_with_history"]


def next_batch(
    *,
    cursor_ts: datetime | None,
    cursor_txn_id: str | None,
    limit: int,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    client = connect()
    try:
        return load_batch_with_history(
            client,
            cursor_ts=cursor_ts,
            cursor_txn_id=cursor_txn_id,
            limit=limit,
        )
    finally:
        client.close()
