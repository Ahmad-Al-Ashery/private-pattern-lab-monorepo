#!/usr/bin/env python3
"""One ClickHouse batch: ETL → GraphToken tokenize → llama.cpp → Postgres."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
GRAPHTOKEN = ROOT / "GraphToken"

from logging.handlers import RotatingFileHandler

from patternlab.aml.etl.config import FeatureConfig
from patternlab.aml.etl.extract import extract_features
from patternlab.aml.etl.jsonl import write_eval_jsonl_from_features
from patternlab.aml.etl.programmatic_reason import supported_code_ids, vocabulary_ids
from inference import llama, pg
from inference.ch import next_batch
from inference.prompts import build_messages, load_prompt_pack

logger = logging.getLogger("inference")

BATCH_SIZE = int(os.environ.get("INFERENCE_BATCH_SIZE", "1000"))
WORKDIR = Path(os.environ.get("INFERENCE_WORKDIR", "/tmp/inference-batch"))
MAX_TOKENS = int(os.environ.get("LLAMA_MAX_TOKENS", "192"))
METADATA = os.environ.get("GRAPHTOKEN_METADATA", "")


def _ts(value):
    if value is None:
        return None
    try:
        return value.to_pydatetime()
    except AttributeError:
        return value


def _accepted_codes(codes: list[str], record: dict) -> list[str]:
    """Codes in the vocabulary that this row's features support, in vocabulary order.

    Anything else is a hallucinated code: logged and dropped. raw_output keeps it.
    """

    order = {code: index for index, code in enumerate(vocabulary_ids())}
    supported = set(supported_code_ids(record.get("input") or {}))
    kept: list[str] = []
    for code in codes:
        if code not in order:
            logger.warning("dropped reason code outside vocabulary: %s", code)
        elif code not in supported:
            logger.warning("dropped reason code the features do not support: %s", code)
        elif code not in kept:
            kept.append(code)
    return sorted(kept, key=order.__getitem__)


def _load_frame(path: Path) -> pd.DataFrame:
    if path.suffix == ".parquet":
        return pd.read_parquet(path)
    return pd.read_pickle(path)


def run(
    batch_file: Path | None = None,
    history_file: Path | None = None,
    batch_id: int | None = None,
) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    # Rotate logs: max 5MB per file, keep 5 files
    handler = RotatingFileHandler(
        "inference.log", maxBytes=5 * 1024 * 1024, backupCount=5  # 5MB
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    pg.ensure_tables()
    conn = pg.connect()
    shared = batch_file is not None
    if shared:
        if history_file is None or batch_id is None:
            raise ValueError("--history-file and --batch-id are required with --batch-file")
        batch = _load_frame(batch_file)
        combined = _load_frame(history_file)
        logger.info("shared batch %s n=%s", batch_id, len(batch))
    else:
        cursor_ts, cursor_id = pg.last_cursor(conn)
        logger.info("watermark %s %s", cursor_ts, cursor_id)
        batch, combined = next_batch(
            cursor_ts=cursor_ts, cursor_txn_id=cursor_id, limit=BATCH_SIZE
        )
    if batch.empty:
        logger.info("no new ClickHouse rows")
        conn.close()
        return 0

    if not shared:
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
        logger.info(
            "inference_batch %s  %s .. %s  n=%s", batch_id, start_id, end_id, len(batch)
        )

    WORKDIR.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="batch-", dir=str(WORKDIR)))
    etl_jsonl = workdir / "etl.jsonl"
    tok_jsonl = workdir / "graph.jsonl"
    try:
        features = extract_features(
            combined, FeatureConfig(), history_key="customer_id"
        )
        write_eval_jsonl_from_features(
            features,
            etl_jsonl,
            include_gold=False,
            score_txn_ids=set(batch["txn_id"].astype(str)),
            source="clickhouse",
        )
        tok_cmd = [
            sys.executable,
            str(GRAPHTOKEN / "graph_tokenize.py"),
            "--input",
            str(etl_jsonl),
            "--output",
            str(tok_jsonl),
        ]
        if METADATA:
            tok_cmd.extend(["--metadata", METADATA])
        subprocess.check_call(tok_cmd, cwd=str(GRAPHTOKEN))
        llama.wait_ready()
        pack = load_prompt_pack()
        rows = []
        with tok_jsonl.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                record = json.loads(line)
                raw = llama.generate(
                    build_messages(record, pack), max_tokens=MAX_TOKENS
                )
                label, reason, confidence, updates, raw_output = llama.parse_prediction(
                    raw, pack.labels
                )
                reason_codes = _accepted_codes(reason, record)
                rows.append(
                    {
                        "txn_id": record.get("trigger_id"),
                        "customer_id": record.get("customer_id"),
                        "payer_account_number": record.get("payer_account_number"),
                        "payee_account_number": record.get("payee_account_number"),
                        "label": label,
                        "reason": ", ".join(reason_codes),
                        "reason_codes": reason_codes,
                        "confidence": confidence,
                        "updates": updates,
                        "raw_output": raw_output,
                    }
                )
        pg.insert_results(conn, batch_id, rows)
        pg.finish_batch(conn, batch_id, "intent_done" if shared else "finished")
        logger.info("wrote %s results for batch %s", len(rows), batch_id)
    except Exception:
        pg.finish_batch(conn, batch_id, "intent_failed" if shared else "failed")
        raise
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Score one batch with the intent model.")
    parser.add_argument("--batch-file", type=Path)
    parser.add_argument("--history-file", type=Path)
    parser.add_argument("--batch-id", type=int)
    args = parser.parse_args()
    raise SystemExit(run(args.batch_file, args.history_file, args.batch_id))
