#!/usr/bin/env python3
"""Score the shared batch with SEPAGen.

Each row is one payment. The counterparty is new when this entity has not
paid or received that counterparty earlier in the loaded history. That flag
comes from the payment stream, not from a beneficiary-addition table.

SEPAGen scores an outbound payment from the previous 20 outbound payments
on the same entity. The likelihood is the mean log-probability of the eight
token fields. Inbound rows keep the novelty flag and leave the model scores
null, because the checkpoint was trained on outgoing payments.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger("sequence")

SEQUENCE_ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = SEQUENCE_ROOT / "sepagen_model.pt"
DEFAULT_TOKENISER = SEQUENCE_ROOT / "data" / "tokeniser.json"
CONTEXT = int(os.environ.get("SEQUENCE_CONTEXT", "20"))

_CATEGORY_KEYS = (
    ("salary", "salary"),
    ("sala", "salary"),
    ("grocery", "grocery"),
    ("rent", "rent"),
    ("utilit", "utility"),
    ("shopping", "shopping"),
    ("subscription", "subscription"),
    ("supplier", "supplier"),
    ("transfer", "transfer"),
)


def connect():
    import psycopg
    from psycopg.rows import dict_row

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


def country_type(channel: object, txn_type: object) -> str:
    """Map a rail name onto SEPAGen's domestic / EU / non-EU field."""

    text = f"{_clean(channel)} {_clean(txn_type)}".upper()
    if "SEPA" in text or ("EU" in text and "NON" not in text):
        return "eu_cross_border"
    if any(mark in text for mark in ("SWIFT", "INTERNATIONAL", "NON_EU", "NON-EU", "CROSS")):
        return "non_eu"
    return "domestic"


def remittance_category(category: object, txn_type: object) -> str:
    """Map category_purpose onto a SEPAGen remittance label. Unknown becomes other."""

    text = f"{_clean(category)} {_clean(txn_type)}".lower()
    for needle, label in _CATEGORY_KEYS:
        if needle in text:
            return label
    return "other"


def events_from_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """One outbound event for the source and one inbound event for the destination."""

    rows: list[dict[str, Any]] = []
    for _, row in frame.iterrows():
        orig = _clean(row.get("nameOrig"))
        dest = _clean(row.get("nameDest"))
        stamp = row.get("timestamp")
        try:
            amount = float(row.get("amount"))
        except (TypeError, ValueError):
            continue
        if stamp is None or pd.isna(stamp):
            continue
        txn_id = _clean(row.get("txn_id"))
        channel = _clean(row.get("channel"))
        txn_type = _clean(row.get("type"))
        category = _clean(row.get("category"))
        shared = {
            "ts": stamp,
            "amount": amount,
            "channel": channel,
            "type": txn_type,
            "category": category,
            "txn_id": txn_id,
        }
        if orig:
            rows.append(
                {
                    **shared,
                    "entity_id": orig,
                    "direction": "out",
                    "counterparty_id": dest,
                }
            )
        if dest and dest != orig:
            rows.append(
                {
                    **shared,
                    "entity_id": dest,
                    "direction": "in",
                    "counterparty_id": orig,
                }
            )
    columns = [
        "entity_id",
        "ts",
        "amount",
        "direction",
        "channel",
        "type",
        "category",
        "counterparty_id",
        "txn_id",
    ]
    if not rows:
        return pd.DataFrame(columns=columns)
    return pd.DataFrame(rows)


def assign_novelty(events: pd.DataFrame) -> pd.DataFrame:
    """0 seen, 1 first time, 2 unknown counterparty. No look-ahead."""

    if events.empty:
        out = events.copy()
        out["novelty"] = pd.Series(dtype="int64")
        return out
    out = events.sort_values(["entity_id", "ts", "txn_id"], kind="mergesort").copy()
    flags: list[int] = []
    seen: dict[str, set[str]] = {}
    for row in out.itertuples(index=False):
        known = seen.setdefault(row.entity_id, set())
        other = row.counterparty_id
        if not other:
            flags.append(2)
        elif other in known:
            flags.append(0)
        else:
            flags.append(1)
            known.add(other)
    out["novelty"] = flags
    return out.reset_index(drop=True)


def prepare(events: pd.DataFrame) -> pd.DataFrame:
    """Add the eight SEPAGen fields. Amounts stay in ledger units and use the euro buckets."""

    out = assign_novelty(events)
    if out.empty:
        return out
    out["ts"] = pd.to_datetime(out["ts"], utc=True)
    out["delta_seconds"] = out.groupby("entity_id", sort=False)["ts"].diff().dt.total_seconds()
    out["hour_of_day"] = out["ts"].dt.hour.astype(int)
    out["day_of_week"] = out["ts"].dt.dayofweek.astype(int)
    out["is_weekend"] = (out["day_of_week"] >= 5).astype(int)
    out["country_type"] = [
        country_type(channel, txn_type) for channel, txn_type in zip(out["channel"], out["type"])
    ]
    out["remittance_category"] = [
        remittance_category(category, txn_type)
        for category, txn_type in zip(out["category"], out["type"])
    ]
    out["is_new_beneficiary"] = (out["novelty"] != 0).astype(int)
    out["prior_count"] = out.groupby("entity_id", sort=False).cumcount()
    return out


def sepa_txn(row: Any) -> dict[str, Any]:
    delta = row.delta_seconds
    if delta is None or (isinstance(delta, float) and math.isnan(delta)):
        delta = None
    return {
        "amount": float(row.amount),
        "country_type": row.country_type,
        "remittance_category": row.remittance_category,
        "is_new_beneficiary": int(row.is_new_beneficiary),
        "is_weekend": int(row.is_weekend),
        "hour_of_day": int(row.hour_of_day),
        "day_of_week": int(row.day_of_week),
        "time_since_last_txn": delta,
    }


def _load_runtime():
    # SEPAGen selects cuda at import. This step is the CPU cron, so hide the GPU
    # before that import.
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    from patternlab.sequence.inference_demo import THRESHOLD, predict_fields, tokenise
    from patternlab.sequence.phase4_transformer import DEVICE, SEPAGenModel, AnomalyScorer

    return tokenise, predict_fields, THRESHOLD, DEVICE, SEPAGenModel, AnomalyScorer


def _load_model(model_path: Path, tokeniser_path: Path):
    import json

    import torch

    tokenise, predict_fields, threshold, device, model_cls, scorer_cls = _load_runtime()
    with tokeniser_path.open(encoding="utf-8") as handle:
        tokeniser = json.load(handle)
    try:
        checkpoint = torch.load(model_path, map_location=device, weights_only=False)
    except TypeError:
        checkpoint = torch.load(model_path, map_location=device)
    config = checkpoint["config"]
    model = model_cls(
        **{key: config[key] for key in (
            "vocab_size",
            "d_model",
            "n_heads",
            "n_layers",
            "d_ff",
            "seq_len",
            "pad_token",
            "dropout",
        )}
    ).to(device)
    model.load_state_dict(checkpoint["model_state"])
    model.eval()
    return model, tokeniser, int(config["seq_len"]), threshold, tokenise, predict_fields, scorer_cls, device


def _score_outbound(events: pd.DataFrame, batch_ids: set[str]) -> dict[int, dict[str, Any]]:
    model_path = Path(os.environ.get("SEQUENCE_MODEL", str(DEFAULT_MODEL)))
    tokeniser_path = Path(os.environ.get("SEQUENCE_TOKENISER", str(DEFAULT_TOKENISER)))
    if not model_path.is_file() or not tokeniser_path.is_file():
        logger.info("SEPAGen weights missing at %s; novelty only", model_path)
        return {}

    import torch

    model, tokeniser, seq_len, threshold, tokenise, predict_fields, scorer_cls, device = _load_model(
        model_path, tokeniser_path
    )
    contexts: list[list[list[int]]] = []
    targets: list[list[int]] = []
    positions: list[int] = []
    for _, group in events.groupby("entity_id", sort=False):
        history: list[dict[str, Any]] = []
        last_out = None
        for row in group.itertuples(index=True):
            if row.direction != "out":
                continue
            current = sepa_txn(row)
            if last_out is None:
                current["time_since_last_txn"] = None
            else:
                current["time_since_last_txn"] = (row.ts - last_out).total_seconds()
            last_out = row.ts
            if row.txn_id in batch_ids and len(history) >= seq_len:
                contexts.append([tokenise(item, tokeniser) for item in history[-seq_len:]])
                targets.append(tokenise(current, tokeniser))
                positions.append(int(row.Index))
            history.append(current)
    if not contexts:
        return {}

    context_tensor = torch.tensor(contexts, dtype=torch.long)
    target_tensor = torch.tensor(targets, dtype=torch.long)
    scores = scorer_cls(model, device).score_batch(context_tensor, target_tensor)
    found: dict[int, dict[str, Any]] = {}
    for position, score, context, target in zip(positions, scores, contexts, targets):
        rows, _mean = predict_fields(
            model,
            torch.tensor([context], dtype=torch.long).to(device),
            target,
            tokeniser,
        )
        by_field = {row["field"]: row for row in rows}
        likelihood = float(score)
        codes = [f"{row['field']}_surprise" for row in rows if not row["match"]]
        if likelihood < threshold:
            codes.insert(0, "sepagen_flagged")
        found[position] = {
            "sequence_likelihood_score": likelihood,
            "sequence_anomaly_score": -likelihood,
            "behavioral_drift_score": _surprise(by_field, "category"),
            "amount_surprise_score": _surprise(by_field, "amount"),
            "timing_surprise_score": _mean_surprise(by_field, ("hour", "day", "is_weekend", "time_delta")),
            "channel_surprise_score": _surprise(by_field, "country"),
            "beneficiary_surprise_score": _surprise(by_field, "is_new_ben"),
            "sequence_reason_codes": codes,
        }
    return found


def _surprise(by_field: dict[str, dict[str, Any]], name: str) -> float | None:
    row = by_field.get(name)
    if row is None:
        return None
    return -float(row["log_prob"])


def _mean_surprise(by_field: dict[str, dict[str, Any]], names: tuple[str, ...]) -> float | None:
    values = [_surprise(by_field, name) for name in names]
    present = [value for value in values if value is not None]
    if not present:
        return None
    return sum(present) / len(present)


def _set_status(conn, batch_id: int, status: str) -> None:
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


def run(batch_file: Path, history_file: Path, batch_id: int) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    batch = pd.read_pickle(batch_file)
    combined = pd.read_pickle(history_file)
    batch_ids = {_clean(value) for value in batch.get("txn_id", [])}
    events = prepare(events_from_frame(combined))
    if events.empty:
        conn = connect()
        try:
            _set_status(conn, batch_id, "sequence_done")
        finally:
            conn.close()
        return 0

    by_row = _score_outbound(events, batch_ids)
    scored = events[events["txn_id"].isin(batch_ids)]
    rows: list[dict[str, Any]] = []
    for position, row in scored.iterrows():
        feature = by_row.get(int(position), {})
        stamp = pd.Timestamp(row["ts"])
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        rows.append(
            {
                "entity_id": row["entity_id"],
                "txn_id": row["txn_id"],
                "ts": stamp.to_pydatetime(),
                "direction": row["direction"],
                "counterparty_id": row["counterparty_id"],
                "novelty": int(row["novelty"]),
                "sequence_likelihood_score": feature.get("sequence_likelihood_score"),
                "sequence_anomaly_score": feature.get("sequence_anomaly_score"),
                "behavioral_drift_score": feature.get("behavioral_drift_score"),
                "amount_surprise_score": feature.get("amount_surprise_score"),
                "timing_surprise_score": feature.get("timing_surprise_score"),
                "channel_surprise_score": feature.get("channel_surprise_score"),
                "beneficiary_surprise_score": feature.get("beneficiary_surprise_score"),
                "counterparty_novelty_score": 0.0 if int(row["novelty"]) == 0 else 1.0,
                "sequence_reason_codes": feature.get("sequence_reason_codes"),
                "normality_confidence": min(1.0, int(row["prior_count"]) / CONTEXT),
            }
        )

    conn = connect()
    try:
        if rows:
            from psycopg.types.json import Jsonb

            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO sequence_result (
                        batch_id, entity_id, txn_id, ts, direction, counterparty_id, novelty,
                        sequence_likelihood_score, sequence_anomaly_score, behavioral_drift_score,
                        amount_surprise_score, timing_surprise_score, channel_surprise_score,
                        beneficiary_surprise_score, counterparty_novelty_score,
                        sequence_reason_codes, normality_confidence
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    [
                        (
                            batch_id,
                            row["entity_id"],
                            row["txn_id"],
                            row["ts"],
                            row["direction"],
                            row["counterparty_id"],
                            row["novelty"],
                            row["sequence_likelihood_score"],
                            row["sequence_anomaly_score"],
                            row["behavioral_drift_score"],
                            row["amount_surprise_score"],
                            row["timing_surprise_score"],
                            row["channel_surprise_score"],
                            row["beneficiary_surprise_score"],
                            row["counterparty_novelty_score"],
                            Jsonb(row["sequence_reason_codes"])
                            if row["sequence_reason_codes"] is not None
                            else None,
                            row["normality_confidence"],
                        )
                        for row in rows
                    ],
                )
            conn.commit()
        _set_status(conn, batch_id, "sequence_done")
        logger.info("wrote %s sequence rows for batch %s", len(rows), batch_id)
    except Exception:
        _set_status(conn, batch_id, "sequence_failed")
        raise
    finally:
        conn.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="SEPAGen scores for one shared batch.")
    parser.add_argument("--batch-file", type=Path, required=True)
    parser.add_argument("--history-file", type=Path, required=True)
    parser.add_argument("--batch-id", type=int, required=True)
    args = parser.parse_args()
    return run(args.batch_file, args.history_file, args.batch_id)


if __name__ == "__main__":
    raise SystemExit(main())
