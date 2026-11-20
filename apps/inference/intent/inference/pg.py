"""Postgres watermarks and inference results. Never use localhost."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

POSTGRES_HOST = os.environ.get(
    "POSTGRES_HOST", "postgres-rw.postgres.svc.cluster.local"
)
POSTGRES_PORT = int(os.environ.get("POSTGRES_PORT", "5432"))
POSTGRES_DATABASE = os.environ.get("POSTGRES_DATABASE", "postgres")
POSTGRES_USER = os.environ.get("POSTGRES_USER", "app")
POSTGRES_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "")
POSTGRES_NAMESPACE = os.environ.get("POSTGRES_NAMESPACE", "postgres")
POSTGRES_POD = os.environ.get("POSTGRES_POD", "postgres-1")
POSTGRES_CONTAINER = os.environ.get("POSTGRES_CONTAINER", "postgres")
SCHEMA_FILE = Path(
    os.environ.get(
        "INFERENCE_SCHEMA",
        Path(__file__).resolve().parent / "schema" / "inference.sql",
    )
)


def connect() -> psycopg.Connection:
    return psycopg.connect(
        host=POSTGRES_HOST,
        port=POSTGRES_PORT,
        dbname=POSTGRES_DATABASE,
        user=POSTGRES_USER,
        password=POSTGRES_PASSWORD,
        row_factory=dict_row,
    )


def ensure_tables() -> None:
    """Create tables as in-pod superuser ``postgres`` (socket, no password).

    ``app`` has no CREATE. Do not use psycopg for DDL.
    """

    sql = SCHEMA_FILE.read_bytes()
    completed = subprocess.run(
        [
            "kubectl",
            "exec",
            "-i",
            "--namespace",
            POSTGRES_NAMESPACE,
            POSTGRES_POD,
            "-c",
            POSTGRES_CONTAINER,
            "--",
            "psql",
            "-U",
            "postgres",
            "-d",
            POSTGRES_DATABASE,
            "-v",
            "ON_ERROR_STOP=1",
        ],
        input=sql,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        err = (completed.stderr or completed.stdout).decode().strip()
        raise RuntimeError(f"ensure_tables via kubectl psql failed: {err}")


def last_cursor(conn: psycopg.Connection) -> tuple[datetime | None, str | None]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT end_txn_timestamp, end_txn_id
            FROM inference_batch
            WHERE status = 'finished'
            ORDER BY finished_at DESC NULLS LAST, id DESC
            LIMIT 1
            """)
        row = cur.fetchone()
    if not row:
        return None, None
    return row["end_txn_timestamp"], row["end_txn_id"]


def insert_batch(
    conn: psycopg.Connection,
    *,
    start_txn_id: str,
    end_txn_id: str,
    start_txn_timestamp: datetime | None,
    end_txn_timestamp: datetime | None,
    row_count: int,
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO inference_batch (
                start_txn_id, end_txn_id,
                start_txn_timestamp, end_txn_timestamp,
                row_count, status
            )
            VALUES (%s, %s, %s, %s, %s, 'started')
            RETURNING id
            """,
            (
                start_txn_id,
                end_txn_id,
                start_txn_timestamp,
                end_txn_timestamp,
                row_count,
            ),
        )
        batch_id = int(cur.fetchone()["id"])
    conn.commit()
    return batch_id


def finish_batch(
    conn: psycopg.Connection, batch_id: int, status: str = "finished"
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE inference_batch
            SET status = %s, finished_at = now()
            WHERE id = %s
            """,
            (status, batch_id),
        )
    conn.commit()


def insert_results(
    conn: psycopg.Connection, batch_id: int, rows: list[dict[str, Any]]
) -> None:
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO inference_result (
                batch_id, txn_id, customer_id,
                payer_account_number, payee_account_number,
                label, reason, reason_codes, confidence, updates, raw_output
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    batch_id,
                    row.get("txn_id"),
                    row.get("customer_id"),
                    row.get("payer_account_number"),
                    row.get("payee_account_number"),
                    row.get("label"),
                    row.get("reason"),
                    Jsonb(row.get("reason_codes") or []),
                    row.get("confidence"),
                    Jsonb(row["updates"]) if row.get("updates") is not None else None,
                    row.get("raw_output"),
                )
                for row in rows
            ],
        )
    conn.commit()
