"""Compile motif rows for one batch and store them in Postgres."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

import taxonomy
from motif.events import Payment, match_journey, symbolize, window_label

logger = logging.getLogger("motif")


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


def _stamp(value: object) -> datetime | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize(timezone.utc)
    else:
        stamp = stamp.tz_convert(timezone.utc)
    return stamp.to_pydatetime()


def _status(row: pd.Series) -> str:
    status = _clean(row.get("txn_status", "")).upper()
    code = _clean(row.get("response_code", ""))
    if any(word in status for word in ("FAIL", "DECLIN", "REJECT")):
        return "failed"
    if code and code not in {"00", "000", "0", "APPROVED"}:
        return "failed"
    if status or code:
        return "success"
    return ""


def _channel(row: pd.Series) -> str:
    return _clean(row.get("channel", "")) or _clean(row.get("type", ""))


def payments_for(frame: pd.DataFrame, entity_id: str) -> list[Payment]:
    payments: list[Payment] = []
    for _, row in frame.iterrows():
        orig = _clean(row.get("nameOrig"))
        dest = _clean(row.get("nameDest"))
        stamp = _stamp(row.get("timestamp"))
        if stamp is None:
            continue
        amount = row.get("amount")
        try:
            amount_value = float(amount)
        except (TypeError, ValueError):
            continue
        txn_id = _clean(row.get("txn_id"))
        channel = _channel(row)
        status = _status(row)
        if orig == entity_id:
            payments.append(
                Payment(stamp, amount_value, "out", dest, channel, status, txn_id)
            )
        elif dest == entity_id:
            payments.append(
                Payment(stamp, amount_value, "in", orig, channel, status, txn_id)
            )
    return payments


def batch_entities(batch: pd.DataFrame) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for _, row in batch.iterrows():
        for column in ("nameOrig", "nameDest"):
            entity = _clean(row.get(column))
            if entity and entity not in seen:
                seen.add(entity)
                found.append(entity)
    return found


def _labels_for(txn_ids: list[str], labels: dict[str, str]) -> tuple[str | None, str | None]:
    counts: dict[str, int] = {}
    for txn_id in txn_ids:
        label = labels.get(txn_id)
        if not label:
            continue
        counts[label] = counts.get(label, 0) + 1
    if not counts:
        return None, None
    label = max(counts, key=counts.get)
    mapped = taxonomy.intent_for_label(label)
    if mapped is not None:
        return mapped
    logger.warning("label %r is not in taxonomy.yaml", label)
    return label, None


def _reason_codes(sequence: list[str], marks: list[str], surprise: list[str]) -> list[str]:
    codes: list[str] = []
    if "new_beneficiary_payment" in sequence and "account_drain" in sequence:
        codes.append("new_beneficiary_then_drain")
    if "small_test_transfer" in sequence and "large_transfer" in sequence:
        codes.append("test_transfer_before_large")
    if "large_transfer" in sequence:
        codes.append("rapid_high_value_transfer")
    codes.extend(marks)
    codes.extend(surprise)
    return list(dict.fromkeys(code for code in codes if code))


def build_rows(
    batch: pd.DataFrame,
    combined: pd.DataFrame,
    *,
    labels: dict[str, str],
    mules: dict[str, dict[str, Any]],
    sequences: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    batch_ids = {_clean(value) for value in batch["txn_id"].tolist()} if "txn_id" in batch.columns else set()
    rows: list[dict[str, Any]] = []
    for entity_id in batch_entities(batch):
        episodes = symbolize(payments_for(combined, entity_id))
        chosen = [
            episode
            for episode in episodes
            if batch_ids.intersection(episode.txn_ids)
        ]
        if not chosen and episodes:
            chosen = [episodes[-1]]
        mule = mules.get(entity_id, {})
        sequence_row = sequences.get(entity_id, {})
        marks = list(mule.get("marks") or [])
        surprise = list(sequence_row.get("reason_codes") or [])
        for episode in chosen:
            motif_id, journey_intent, journey_stage = match_journey(episode.sequence)
            label_intent, label_stage = _labels_for(episode.txn_ids, labels)
            mule_intent, mule_stage = taxonomy.intent_for_mule_call(mule.get("call"))
            intent = journey_intent or label_intent or mule_intent
            stage = journey_stage or label_stage
            if stage is None and episode.sequence:
                stage = taxonomy.stage_for_symbol(episode.sequence[-1])
            if stage is None and mule_intent is not None:
                stage = mule_stage
            start_event = episode.sequence[0] if episode.sequence else None
            end_event = episode.sequence[-1] if episode.sequence else None
            rows.append(
                {
                    "entity_id": entity_id,
                    "motif_id": motif_id,
                    "sequence": episode.sequence,
                    "window": window_label(episode.start_ts, episode.end_ts),
                    "start_event": start_event,
                    "end_event": end_event,
                    "start_ts": episode.start_ts,
                    "end_ts": episode.end_ts,
                    "conditions": episode.conditions,
                    "intent_label": intent,
                    "tactic_stage": stage,
                    "reason_codes": _reason_codes(episode.sequence, marks, surprise),
                    "evidence": {
                        "mule_call": mule.get("call"),
                        "mule_score": mule.get("score"),
                        "sequence_anomaly_score": sequence_row.get("sequence_anomaly_score"),
                        "sequence_likelihood_score": sequence_row.get("sequence_likelihood_score"),
                        "loss": episode.outbound_amount,
                        "duration_seconds": int((episode.end_ts - episode.start_ts).total_seconds()),
                        "lift": None,
                        "taxonomy_version": taxonomy.version(),
                    },
                }
            )
    support: dict[str, int] = {}
    for row in rows:
        support[row["motif_id"]] = support.get(row["motif_id"], 0) + 1
    for row in rows:
        row["evidence"]["support_in_batch"] = support[row["motif_id"]]
    return rows


def _load_labels(conn: psycopg.Connection, batch_id: int) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT txn_id, label
            FROM inference_result
            WHERE batch_id = %s AND label IS NOT NULL
            """,
            (batch_id,),
        )
        return {_clean(row["txn_id"]): _clean(row["label"]) for row in cur.fetchall()}


def _load_mules(conn: psycopg.Connection, batch_id: int) -> dict[str, dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT account_id, call, score, marks
            FROM mule_result
            WHERE batch_id = %s
            """,
            (batch_id,),
        )
        found = {}
        for row in cur.fetchall():
            found[_clean(row["account_id"])] = {
                "call": row["call"],
                "score": row["score"],
                "marks": list(row["marks"] or []),
            }
        return found


def _load_sequences(conn: psycopg.Connection, batch_id: int) -> dict[str, dict[str, Any]]:
    """One summary per entity: the highest anomaly score in the batch."""

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT entity_id, sequence_anomaly_score, sequence_likelihood_score, sequence_reason_codes
            FROM sequence_result
            WHERE batch_id = %s
            """,
            (batch_id,),
        )
        found: dict[str, dict[str, Any]] = {}
        for row in cur.fetchall():
            entity = _clean(row["entity_id"])
            score = row["sequence_anomaly_score"]
            current = found.get(entity)
            if current is not None and score is None:
                continue
            if current is not None and current.get("sequence_anomaly_score") is not None:
                if score is None or score < current["sequence_anomaly_score"]:
                    continue
            found[entity] = {
                "sequence_anomaly_score": score,
                "sequence_likelihood_score": row["sequence_likelihood_score"],
                "reason_codes": list(row["sequence_reason_codes"] or []),
            }
        return found


def insert_motifs(conn: psycopg.Connection, batch_id: int, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO motif (
                batch_id, entity_id, motif_id, sequence, window,
                start_event, end_event, start_ts, end_ts,
                conditions, intent_label, tactic_stage, reason_codes, evidence
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    batch_id,
                    row["entity_id"],
                    row["motif_id"],
                    Jsonb(row["sequence"]),
                    row["window"],
                    row["start_event"],
                    row["end_event"],
                    row["start_ts"],
                    row["end_ts"],
                    Jsonb(row["conditions"]),
                    row["intent_label"],
                    row["tactic_stage"],
                    Jsonb(row["reason_codes"]),
                    Jsonb(row["evidence"]),
                )
                for row in rows
            ],
        )
    conn.commit()


def compile_batch(batch_id: int, batch_path: Path, combined_path: Path) -> int:
    batch = pd.read_pickle(batch_path)
    combined = pd.read_pickle(combined_path)
    conn = connect()
    try:
        rows = build_rows(
            batch,
            combined,
            labels=_load_labels(conn, batch_id),
            mules=_load_mules(conn, batch_id),
            sequences=_load_sequences(conn, batch_id),
        )
        insert_motifs(conn, batch_id, rows)
        logger.info("wrote %s motif rows for batch %s", len(rows), batch_id)
        return len(rows)
    finally:
        conn.close()
