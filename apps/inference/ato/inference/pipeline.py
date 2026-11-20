#!/usr/bin/env python3
"""One ClickHouse login batch: graph context → graph-token LLM (CPU) → Postgres ato_result."""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pandas as pd

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from patternlab.ato.gnn.graph import GraphStore  # noqa: E402
from ETL.context import Bundle, build_context  # noqa: E402
from inference import model as ato_model  # noqa: E402
from inference import pg  # noqa: E402
from inference.ch import next_batch  # noqa: E402

logger = logging.getLogger("ato")

BATCH_SIZE = int(os.environ.get("ATO_BATCH_SIZE", "1000"))
WORKDIR = Path(os.environ.get("ATO_WORKDIR", "/tmp/ato-batch"))
MODEL_DIR = Path(os.environ.get("ATO_MODEL_DIR", str(ROOT / "inference" / "models" / "ato-graphtoken")))
THRESHOLD = float(os.environ.get("ATO_THRESHOLD", "0.93"))


def _ts(value):
    if value is None:
        return None
    try:
        return value.to_pydatetime()
    except AttributeError:
        return value


def _text(value) -> str | None:
    return None if pd.isna(value) else str(value)


def run() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    bundle = Bundle(MODEL_DIR)
    if bundle.calibration is None:
        logger.warning("%s has no calibration.json; probability is the raw verbalizer sigmoid", MODEL_DIR)
    window_days, own_days = bundle.history_days
    pg.ensure_tables()
    conn = pg.connect()
    cursor_ts, cursor_id = pg.last_cursor(conn)
    logger.info("login watermark %s %s", cursor_ts, cursor_id)
    batch, frame = next_batch(
        cursor_ts=cursor_ts,
        cursor_login_id=cursor_id,
        limit=BATCH_SIZE,
        window_days=window_days,
        own_days=own_days,
    )
    if batch.empty:
        logger.info("no new ClickHouse logins")
        conn.close()
        return 0

    start_id = str(batch.iloc[0]["login_id"])
    end_id = str(batch.iloc[-1]["login_id"])
    batch_id = pg.insert_batch(
        conn,
        start_login_id=start_id,
        end_login_id=end_id,
        start_login_timestamp=_ts(batch.iloc[0]["timestamp"]),
        end_login_timestamp=_ts(batch.iloc[-1]["timestamp"]),
        row_count=len(batch),
    )
    logger.info("ato_batch %s  %s .. %s  n=%s  frame=%s", batch_id, start_id, end_id, len(batch), len(frame))

    WORKDIR.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="batch-", dir=str(WORKDIR)))
    try:
        info = build_context(batch, frame, bundle, workdir / "context")
        model, bank, metadata, cfg = ato_model.load(MODEL_DIR)
        store = GraphStore(
            workdir / "context",
            use_attack_ip=cfg.data.use_attack_ip,
            mask_target_success=cfg.data.mask_target_success,
        )
        if metadata["feature_names"] != store.feature_names:
            raise ValueError(f"{MODEL_DIR} was trained on different features than the production context")
        scores, masses = ato_model.score(model, bank, cfg, store, info["target"].to_numpy())
        probs = ato_model.probability(scores, bundle.calibration)

        rows = []
        by_id = batch.set_index("login_id")
        for i, item in enumerate(info.iter_rows(named=True)):
            login = by_id.loc[item["login_id"]]
            p = float(probs[i])
            rows.append(
                {
                    "login_id": item["login_id"],
                    "user_id": _text(login["user_id"]),
                    "login_timestamp": _ts(login["timestamp"]),
                    "ip_address": _text(login["ip"]),
                    "login_successful": bool(login["success"]),
                    "score": float(scores[i]),
                    "probability": p,
                    "risk_band": ato_model.risk_band(p),
                    "is_ato": p >= THRESHOLD,
                    "label_mass": float(masses[i]),
                    "n_sessions": int(item["n_sessions"]),
                    "n_other_sessions": int(item["n_other_sessions"]),
                    "n_linked_accounts": int(item["n_linked_accounts"]),
                    "freeman_score": float(item["freeman_score"]),
                }
            )
        pg.insert_results(conn, batch_id, rows)
        pg.finish_batch(conn, batch_id, "finished")
        logger.info(
            "wrote %s ato results for batch %s (%s at or above %.2f)",
            len(rows), batch_id, sum(r["is_ato"] for r in rows), THRESHOLD,
        )
        shutil.rmtree(workdir, ignore_errors=True)
    except Exception:
        pg.finish_batch(conn, batch_id, "failed")
        logger.exception("ato batch %s failed; context kept in %s", batch_id, workdir)
        raise
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
