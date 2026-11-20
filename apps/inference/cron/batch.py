#!/usr/bin/env python3
"""One ClickHouse batch, three scoring steps, then a motif row in Postgres.

Step 1 writes inference_result, step 2 writes mule_result, step 3 writes
sequence_result. The motif compile reads those rows and writes motif.
A later failure leaves the earlier rows in place. Only status ``finished``
advances the watermark.

The ATO layer (ato/inference) runs before this script, from cron/run.sh, on
its own login batch and watermark (ato_batch).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INTENT = ROOT / "intent"
SCHEMA = ROOT / "cron" / "schema.sql"
if str(INTENT) not in sys.path:
    sys.path.insert(0, str(INTENT))
os.environ["INFERENCE_SCHEMA"] = str(SCHEMA)

from inference import pg  # noqa: E402
from inference.ch import next_batch  # noqa: E402

logger = logging.getLogger("batch")

BATCH_SIZE = int(os.environ.get("INFERENCE_BATCH_SIZE", "1000"))
WORKDIR = Path(os.environ.get("INFERENCE_WORKDIR", "/tmp/inference-batch"))


def _ts(value):
    if value is None:
        return None
    try:
        return value.to_pydatetime()
    except AttributeError:
        return value


def _step(name: str, command: list[str], env: dict[str, str], cwd: str | None = None) -> None:
    logger.info("step %s", name)
    subprocess.check_call(command, env=env, cwd=cwd)


def _fail(conn, batch_id: int, status: str) -> None:
    pg.finish_batch(conn, batch_id, status)


def run() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    pg.ensure_tables()
    conn = pg.connect()
    cursor_ts, cursor_id = pg.last_cursor(conn)
    logger.info("watermark %s %s", cursor_ts, cursor_id)
    batch, combined = next_batch(
        cursor_ts=cursor_ts, cursor_txn_id=cursor_id, limit=BATCH_SIZE
    )
    if batch.empty:
        logger.info("no new ClickHouse rows")
        conn.close()
        return 0

    start_id = str(batch.iloc[0]["txn_id"])
    end_id = str(batch.iloc[-1]["txn_id"])
    batch_id = pg.insert_batch(
        conn,
        start_txn_id=start_id,
        end_txn_id=end_id,
        start_txn_timestamp=_ts(batch.iloc[0]["timestamp"]),
        end_txn_timestamp=_ts(batch.iloc[-1]["timestamp"]),
        row_count=len(batch),
    )
    logger.info("inference_batch %s  %s .. %s  n=%s", batch_id, start_id, end_id, len(batch))

    WORKDIR.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="batch-", dir=str(WORKDIR)))
    batch_path = workdir / "batch.pkl"
    combined_path = workdir / "combined.pkl"
    batch.to_pickle(batch_path)
    combined.to_pickle(combined_path)

    base_env = os.environ.copy()
    base_env["INFERENCE_SCHEMA"] = str(SCHEMA)
    base_env["PYTHONPATH"] = str(INTENT) + (
        os.pathsep + base_env["PYTHONPATH"] if base_env.get("PYTHONPATH") else ""
    )

    try:
        _step(
            "intent",
            [
                sys.executable,
                str(INTENT / "inference" / "pipeline.py"),
                "--batch-file",
                str(batch_path),
                "--history-file",
                str(combined_path),
                "--batch-id",
                str(batch_id),
            ],
            base_env,
            cwd=str(INTENT),
        )
    except subprocess.CalledProcessError:
        logger.exception("intent step failed")
        _fail(conn, batch_id, "intent_failed")
        conn.close()
        return 1

    mule_env = os.environ.copy()
    mule_env["INFERENCE_SCHEMA"] = str(SCHEMA)
    try:
        _step(
            "mule",
            [
                sys.executable,
                str(ROOT / "mule" / "score.py"),
                "--batch-file",
                str(batch_path),
                "--history-file",
                str(combined_path),
                "--batch-id",
                str(batch_id),
            ],
            mule_env,
        )
    except subprocess.CalledProcessError:
        logger.exception("mule step failed")
        _fail(conn, batch_id, "mule_failed")
        conn.close()
        return 1

    sequence_env = os.environ.copy()
    sequence_env["INFERENCE_SCHEMA"] = str(SCHEMA)
    try:
        _step(
            "sequence",
            [
                sys.executable,
                str(ROOT / "sequence" / "score.py"),
                "--batch-file",
                str(batch_path),
                "--history-file",
                str(combined_path),
                "--batch-id",
                str(batch_id),
            ],
            sequence_env,
        )
    except subprocess.CalledProcessError:
        logger.exception("sequence step failed")
        _fail(conn, batch_id, "sequence_failed")
        conn.close()
        return 1

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from motif.compile import compile_batch

    try:
        compile_batch(batch_id, batch_path, combined_path)
        pg.finish_batch(conn, batch_id, "finished")
    except Exception:
        logger.exception("motif step failed")
        _fail(conn, batch_id, "motif_failed")
        conn.close()
        raise
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
