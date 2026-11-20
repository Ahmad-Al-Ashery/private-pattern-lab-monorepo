"""Step 3 (optional): rewrite ATO timestamps — 70% mid/end of the account history, 30% first login (dormant).

Writes an overrides table; the store is not modified. Enable it downstream with ``context --reorder``.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import polars as pl

from ..config import REORDER_DIR, SEED, STORE_DIR
from ..reorder import ReorderConfig, reorder_ato
from ..store import STORE_FILE
from ..utils import setup_logging, write_json

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--store", type=Path, default=STORE_DIR)
    p.add_argument("--out", type=Path, default=REORDER_DIR)
    p.add_argument("--max-rows", type=int, default=0, help="use only rows with row_id < N (0 = all)")
    p.add_argument("--mid-end-fraction", type=float, default=0.7, help="share of ATO accounts taken over mid/end of history")
    p.add_argument("--middle-start", type=float, default=0.34, help="earliest point of the benign history for mid/end")
    p.add_argument("--end-gap-hours", type=float, nargs=2, default=(1.0, 72.0), help="gap after the last benign login")
    p.add_argument("--dormant-gap-days", type=float, nargs=2, default=(1.0, 30.0), help="gap before the first benign login")
    p.add_argument("--seed", type=int, default=SEED)
    args = p.parse_args(argv)
    setup_logging()

    cfg = ReorderConfig(
        mid_end_fraction=args.mid_end_fraction,
        middle_start=args.middle_start,
        end_gap_hours=tuple(args.end_gap_hours),
        dormant_gap_days=tuple(args.dormant_gap_days),
        seed=args.seed,
    )
    lf = pl.scan_parquet(args.store / STORE_FILE).select("row_id", "user", "ts_ms", "ato")
    if args.max_rows:
        lf = lf.filter(pl.col("row_id") < args.max_rows)
    ato_users = lf.filter(pl.col("ato")).select("user").unique()
    frame = lf.join(ato_users, on="user", how="semi").collect(engine="streaming")
    if frame.is_empty():
        raise SystemExit("no ATO logins in the selected rows (increase --max-rows)")
    log.info("%d logins across %d ATO accounts", frame.height, frame["user"].n_unique())

    overrides, accounts = reorder_ato(frame, cfg)
    args.out.mkdir(parents=True, exist_ok=True)
    overrides.write_parquet(args.out / "overrides.parquet")
    accounts.write_parquet(args.out / "accounts.parquet")

    summary = accounts.group_by("scenario").agg(
        pl.len().alias("accounts"),
        pl.col("n_ato").sum().alias("ato_logins"),
        pl.col("position").mean().alias("mean_position"),
        pl.col("shift_hours").median().alias("median_shift_hours"),
    )
    forced = accounts.filter(pl.col("n_benign") == 0).height
    log.info("scenarios (%d accounts without benign logins are always dormant):\n%s", forced, summary)
    write_json(
        args.out / "meta.json",
        {
            "config": cfg.__dict__,
            "store": str(args.store),
            "max_rows": args.max_rows,
            "n_accounts": accounts.height,
            "n_ato_rows": overrides.height,
            "n_without_benign": forced,
            "achieved_mid_end_fraction": accounts.filter(pl.col("scenario") == "mid_end").height / max(accounts.height, 1),
            "summary": summary.to_dicts(),
        },
    )


if __name__ == "__main__":
    main()
