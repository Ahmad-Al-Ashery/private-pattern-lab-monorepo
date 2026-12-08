"""One discovery run on a hashed customer extract (runs inside the K8s Job, or locally).

    python -m discovery.main --csv in/transactions.csv --out out --work work \
        --config config.yaml --customer NAME --run-id ID [--expected-rows N] [--workers 2]

Writes to --out: report.md, candidates.parquet, evidence/<candidate_id>.json,
config.yaml (the saved run config) and run_meta.json. --work holds the benchmark cache
(derived from the extract) and can be deleted afterwards.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import adapter, settings

log = logging.getLogger("discovery")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _cash_bands(cfg: dict, amounts: np.ndarray):
    from common.config import CashBands

    b = cfg.get("cash_bands", "auto")
    if isinstance(b, dict):
        return CashBands(**{k: float(v) for k, v in b.items()})
    rep = float(np.quantile(amounts, 0.99)) if len(amounts) else 1.0
    return CashBands(reporting=rep, split_low=0.85 * rep, split_high=0.995 * rep, sequence_low=0.5 * rep)


def run(args: argparse.Namespace) -> dict:
    started = _now()
    t0 = time.time()
    cfg = settings.load(args.config)
    out, work = Path(args.out), Path(args.work)
    out.mkdir(parents=True, exist_ok=True)
    # The benchmark reads these at import time: set them before importing common.
    os.environ["BENCHMARK_DATA_DIR"] = str(work / "data")
    os.environ["BENCHMARK_CACHE_DIR"] = str(work / "cache")
    import common.config as bc
    from common import prepare, txn_features
    from common.data import Store

    from . import rank, report, seeds

    report.SHAPE_TEXT.update(rank.SHAPE_TEXT)
    workers = max(int(args.workers), 1)

    log.info("reading %s", args.csv)
    t, stats = adapter.load(
        args.csv, cfg["hash_columns"], cfg["mapping"].get("keep_status") or [], args.expected_rows
    )
    adapter.write_benchmark_inputs(t, bc.DATA_DIR)
    bc.CASH_BANDS[adapter.PARTNER] = _cash_bands(cfg, t["transaction_amount_value"].to_numpy())
    del t
    log.info("rows used: %s", f"{stats.rows_used:,}")

    prepare.main()
    store = Store(mmap=False)
    feats = txn_features.compute(store, np.arange(store.n_txn, dtype=np.int64), workers)
    seed_df = seeds.gate(feats, np.asarray(store.src), cfg)
    del feats
    log.info("seeds: %s", len(seed_df))
    shapes = rank.shape_seeds(store, seed_df, cfg, workers)
    cands = rank.build_candidates(store, seed_df, shapes, cfg)
    top = cands[: int(cfg["rank"]["top_k"])]
    account_of = store.nodes["account_id"].to_list()
    evidences = [report.evidence(store, c, account_of, int(cfg["rank"]["examples_per_candidate"])) for c in top]
    report.assert_no_raw_ids(evidences)

    start, end = settings.window(cfg)
    q, year = cfg["window"]["quarter"], cfg["window"]["year"]
    icfg = cfg["iso"]
    meta = {
        "run_id": args.run_id,
        "customer": args.customer,
        "window": f"{start} <= time < {end} ({cfg['window']['timezone']})",
        "window_label": f"Q{q} {year}",
        "started_utc": started,
        "finished_utc": _now(),
        "config_fingerprint": settings.fingerprint(cfg),
        "n_seeds": len(seed_df),
        "iso_window": f"{icfg['window_before_days']:g} days before to {icfg['window_after_days']:g} days after",
    }
    report.write_outputs(out, evidences)
    text = report.render(meta, stats.as_dict(), evidences, len(cands))
    (out / "report.md").write_text(text)
    settings.dump(cfg, out / "config.yaml")
    meta.update(
        seconds=round(time.time() - t0, 1),
        candidates=len(cands),
        shown=len(evidences),
        top3=report.top3_fingerprint(evidences),
        stats={k: v for k, v in stats.as_dict().items() if k != "column_fill"},
    )
    (out / "run_meta.json").write_text(json.dumps(meta, indent=1))
    if len(evidences) < 3:
        log.warning("only %s candidates (PRD W1 asks for 3 or more): widen gate.frac or iso.max_distance", len(evidences))
    log.info("done in %.0fs: %s candidates, top3 %s", time.time() - t0, len(cands), meta["top3"])
    return meta


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="discovery.main")
    p.add_argument("--csv", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--work", required=True)
    p.add_argument("--config")
    p.add_argument("--customer", default="customer")
    p.add_argument("--run-id", default=datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
    p.add_argument("--expected-rows", type=int)
    p.add_argument("--workers", type=int, default=int(os.environ.get("JOB_CPU", "2") or 2))
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stdout)
    run(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
