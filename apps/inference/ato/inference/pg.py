"""Postgres login watermark and ATO results. Never use localhost."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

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
        "ATO_SCHEMA",
        Path(__file__).resolve().parent / "schema" / "ato.sql",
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
            SELECT end_login_timestamp, end_login_id
            FROM ato_batch
            WHERE status = 'finished'
            ORDER BY finished_at DESC NULLS LAST, id DESC
            LIMIT 1
            """)
        row = cur.fetchone()
    if not row:
        return None, None
    return row["end_login_timestamp"], row["end_login_id"]


def insert_batch(
    conn: psycopg.Connection,
    *,
    start_login_id: str,
    end_login_id: str,
    start_login_timestamp: datetime | None,
    end_login_timestamp: datetime | None,
    row_count: int,
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ato_batch (
                start_login_id, end_login_id,
                start_login_timestamp, end_login_timestamp,
                row_count, status
            )
            VALUES (%s, %s, %s, %s, %s, 'started')
            RETURNING id
            """,
            (
                start_login_id,
                end_login_id,
                start_login_timestamp,
                end_login_timestamp,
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
            UPDATE ato_batch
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
            INSERT INTO ato_result (
                batch_id, login_id, user_id, login_timestamp, ip_address,
                login_successful, score, probability, risk_band, is_ato,
                label_mass, n_sessions, n_other_sessions, n_linked_accounts,
                freeman_score
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    batch_id,
                    row["login_id"],
                    row.get("user_id"),
                    row.get("login_timestamp"),
                    row.get("ip_address"),
                    row.get("login_successful"),
                    row.get("score"),
                    row.get("probability"),
                    row.get("risk_band"),
                    row.get("is_ato"),
                    row.get("label_mass"),
                    row.get("n_sessions"),
                    row.get("n_other_sessions"),
                    row.get("n_linked_accounts"),
                    row.get("freeman_score"),
                )
                for row in rows
            ],
        )
    conn.commit()
