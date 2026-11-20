#!/usr/bin/env python3
"""Score the shared batch with the mule account profiler.

Reads the batch pickle (ClickHouse rows already mapped by the intent ETL).
Inference is a llama.cpp chat completion on the shared server, using the mule
LoRA (adapter id 1), not a training run. Cash-band thresholds stay at the
PhantomLedger OMR defaults inside ETL.config and are used here only when
MULE_REPORTING_LINE, MULE_SPLIT_LOW and MULE_SPLIT_HIGH are all set.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from patternlab.mule.etl.config import MARK_ORDER, ProfileConfig
from patternlab.mule.etl.extract import Payment, profile_account
from patternlab.mule.etl.jsonl import profile_to_record

logger = logging.getLogger("mule")


def production_config() -> ProfileConfig:
    reporting = os.environ.get("MULE_REPORTING_LINE", "").strip()
    split_low = os.environ.get("MULE_SPLIT_LOW", "").strip()
    split_high = os.environ.get("MULE_SPLIT_HIGH", "").strip()
    if reporting and split_low and split_high:
        return ProfileConfig(
            reporting_line=float(reporting),
            split_low=float(split_low),
            split_high=float(split_high),
        )
    return ProfileConfig(
        reporting_line=float("inf"),
        split_low=float("inf"),
        split_high=float("inf"),
    )


def connect() -> psycopg.Connection:
    return psycopg.connect(
        host=os.environ.get("POSTGRES_HOST", "postgres-rw.postgres.svc.cluster.local"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        dbname=os.environ.get("POSTGRES_DATABASE", "postgres"),
        user=os.environ.get("POSTGRES_USER", "app"),
        password=os.environ.get("POSTGRES_PASSWORD", ""),
        row_factory=dict_row,
    )


def _clean(value: object) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    if text.lower() in {"", "nan", "none", "nat", "<na>"}:
        return ""
    return text


def _entities(batch: pd.DataFrame) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for _, row in batch.iterrows():
        for column in ("nameOrig", "nameDest"):
            entity = _clean(row.get(column))
            if entity and entity not in seen:
                seen.add(entity)
                found.append(entity)
    return found


def _profiles(combined: pd.DataFrame, account_ids: list[str], config: ProfileConfig):
    wanted = set(account_ids)
    buckets: dict[str, list[Payment]] = defaultdict(list)
    device_counts: dict[str, Counter[str]] = defaultdict(Counter)
    ip_counts: dict[str, Counter[str]] = defaultdict(Counter)
    device_accounts: dict[str, set[str]] = defaultdict(set)
    ip_accounts: dict[str, set[str]] = defaultdict(set)
    for row_seq, (_, row) in enumerate(combined.iterrows()):
        orig = _clean(row.get("nameOrig"))
        dest = _clean(row.get("nameDest"))
        stamp = row.get("timestamp")
        try:
            ts_ns = int(pd.Timestamp(stamp).value)
            amount = float(row.get("amount"))
        except (TypeError, ValueError):
            continue
        if not orig or not dest:
            continue
        device_id = _clean(row.get("device_id")) or _clean(row.get("device"))
        ip = _clean(row.get("ip_address"))
        # Every sender on a device or IP, as ETL.extract.scan_payments counts them:
        # the linked accounts in the two-hop graph are not limited to this batch.
        if device_id:
            device_accounts[device_id].add(orig)
        if ip:
            ip_accounts[ip].add(orig)
        if orig not in wanted and dest not in wanted:
            continue
        if orig in wanted:
            if device_id:
                device_counts[orig][device_id] += 1
            if ip:
                ip_counts[orig][ip] += 1
            buckets[orig].append(Payment(row_seq, ts_ns, amount, dest, True, device_id, ip))
        if dest in wanted and dest != orig:
            buckets[dest].append(Payment(row_seq, ts_ns, amount, orig, False, device_id, ip))
    profiles = []
    for account_id in account_ids:
        profiles.append(
            profile_account(
                account_id,
                "unknown",
                buckets.get(account_id, []),
                list(device_counts.get(account_id, {}).items()),
                list(ip_counts.get(account_id, {}).items()),
                device_accounts,
                ip_accounts,
                config,
            )
        )
    return profiles


def _prompt(record: dict[str, Any]) -> list[dict[str, str]]:
    marks = ", ".join(MARK_ORDER)
    evidence = {
        "account_id": record.get("account_id"),
        "observed_through": record.get("observed_through"),
        "signals": record.get("signals"),
    }
    return [
        {
            "role": "system",
            "content": (
                "You score one account for mule behaviour from the JSON evidence. "
                "Reply with JSON only, no markdown: "
                '{"call":"mule"|"not_mule","marks":["token"],"score":0.0}. '
                f"marks must be chosen from: {marks}. "
                "score is from 0 to 1. Use only the evidence in the user message."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(evidence, ensure_ascii=False, separators=(",", ":")),
        },
    ]


def _complete(messages: list[dict[str, str]]) -> str:
    """One inference call. Adapter id 1 is the mule LoRA on the shared llama.cpp server."""

    lora_id = int(os.environ.get("MULE_LORA_ID", "1"))
    host = os.environ.get("LLAMA_HOST", "127.0.0.1")
    port = os.environ.get("LLAMA_PORT", "8080")
    body = json.dumps(
        {
            "model": "local",
            "messages": messages,
            "max_tokens": int(os.environ.get("LLAMA_MAX_TOKENS", "192")),
            "temperature": 0,
            "lora": [{"id": lora_id, "scale": 1.0}],
        }
    ).encode()
    request = urllib.request.Request(
        f"http://{host}:{port}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer llamacpp"},
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        payload = json.loads(response.read().decode())
    return payload["choices"][0]["message"].get("content") or ""


def parse_verdict(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw.removeprefix("json").strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        return None
    call = str(parsed.get("call") or "").strip()
    if call not in {"mule", "not_mule"}:
        return None
    marks = parsed.get("marks") or []
    if not isinstance(marks, list):
        return None
    allowed = set(MARK_ORDER)
    clean = [str(mark) for mark in marks if str(mark) in allowed]
    try:
        score = float(parsed.get("score"))
    except (TypeError, ValueError):
        return None
    if not 0.0 <= score <= 1.0:
        return None
    return {"call": call, "marks": clean, "score": score}


def _score_accounts(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for record in records:
        try:
            text = _complete(_prompt(record))
        except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                "mule llama.cpp inference failed. The server must be running with "
                "the mule GGUF as the second --lora (MULE_LORA, adapter id 1)."
            ) from exc
        verdict = parse_verdict(text)
        if verdict is None:
            logger.warning("unparsed mule verdict for %s", record.get("account_id"))
            found[str(record.get("account_id"))] = {
                "call": "unknown",
                "score": None,
                "marks": [],
                "model_scored": False,
            }
            continue
        verdict["model_scored"] = True
        found[str(record.get("account_id"))] = verdict
    return found


def _set_status(conn: psycopg.Connection, batch_id: int, status: str) -> None:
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


def _insert(conn: psycopg.Connection, batch_id: int, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO mule_result (
                batch_id, account_id, call, score, marks, activity, model_scored
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    batch_id,
                    row["account_id"],
                    row.get("call"),
                    row.get("score"),
                    Jsonb(row.get("marks") or []),
                    Jsonb(row.get("activity") or {}),
                    bool(row.get("model_scored")),
                )
                for row in rows
            ],
        )
    conn.commit()


def run(batch_file: Path, history_file: Path, batch_id: int) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = production_config()
    batch = pd.read_pickle(batch_file)
    combined = pd.read_pickle(history_file)
    accounts = _entities(batch)
    profiles = _profiles(combined, accounts, config)
    records = []
    for profile in profiles:
        record = profile_to_record(profile, config)
        record["origin"] = "clickhouse"
        record["activity"] = profile.activity
        record.pop("verdict", None)
        records.append(record)

    predicted = _score_accounts(records) if records else {}
    rows = []
    for record in records:
        account_id = record["account_id"]
        pred = predicted.get(account_id, {})
        rows.append(
            {
                "account_id": account_id,
                "call": pred.get("call") or "unknown",
                "score": pred.get("score"),
                "marks": pred.get("marks") or [],
                "activity": record.get("activity") or {},
                "model_scored": bool(pred.get("model_scored")),
            }
        )
    conn = connect()
    try:
        _insert(conn, batch_id, rows)
        _set_status(conn, batch_id, "mule_done")
        logger.info("wrote %s mule rows for batch %s via llama.cpp", len(rows), batch_id)
    except Exception:
        _set_status(conn, batch_id, "mule_failed")
        raise
    finally:
        conn.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Mule profiles for one shared batch.")
    parser.add_argument("--batch-file", type=Path, required=True)
    parser.add_argument("--history-file", type=Path, required=True)
    parser.add_argument("--batch-id", type=int, required=True)
    args = parser.parse_args()
    return run(args.batch_file, args.history_file, args.batch_id)


if __name__ == "__main__":
    raise SystemExit(main())
