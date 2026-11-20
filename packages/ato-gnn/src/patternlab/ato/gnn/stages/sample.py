"""Step 2: paper-style random subset of logins (+ all ATO logins) and grouped, stratified CV folds.

By default only successful logins are analysed: RBA runs once the password has been verified, and
99% of ATO logins succeed while 60% of benign logins fail, so scoring failed logins would mostly
measure "did the password match". Failed logins still appear in every graph as history.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import numpy as np
import polars as pl

from ..config import SAMPLE_DIR, SEED, STORE_DIR
from ..sampling import assign_folds, inner_validation, rba_sample
from ..store import load_store
from ..utils import setup_logging, write_json

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--store", type=Path, default=STORE_DIR)
    p.add_argument("--out", type=Path, default=SAMPLE_DIR)
    p.add_argument("--max-rows", type=int, default=0, help="use only rows with row_id < N (0 = all); later stages inherit it")
    p.add_argument("--n-rows", type=int, default=2_000_000, help="random logins to draw (paper: 2M; 0 = all eligible)")
    p.add_argument("--targets", choices=("success", "all"), default="success", help="which logins are analysed")
    p.add_argument("--no-all-ato", dest="all_ato", action="store_false", help="do not add every ATO login on top")
    p.add_argument("--folds", type=int, default=5, help="cross-validation folds (paper: 5-fold CV; fold 0 = 80/20 split)")
    p.add_argument("--val-size", type=float, default=0.1, help="share of groups held out for calibration/thresholds")
    p.add_argument("--split-by", choices=("user", "row"), default="user", help="'row' = paper; 'user' = no account in two folds")
    p.add_argument("--seed", type=int, default=SEED)
    args = p.parse_args(argv)
    setup_logging()
    rng = np.random.default_rng(args.seed)

    store = load_store(["user", "ato", "success"], store_dir=args.store, max_rows=args.max_rows)
    labels = store["ato"].to_numpy()
    eligible = store["success"].to_numpy() if args.targets == "success" else np.ones(store.height, dtype=bool)
    log.info("store rows: %d (ATO %d), eligible: %d (ATO %d)",
             store.height, labels.sum(), eligible.sum(), (labels & eligible).sum())

    picked = rba_sample(labels, eligible, args.n_rows, args.all_ato, rng)
    sample = store.select(pl.all().gather(picked))
    y = sample["ato"].to_numpy().astype(np.int8)
    groups = sample["user"].to_numpy() if args.split_by == "user" else np.arange(sample.height)
    fold = assign_folds(y, groups, args.folds, rng)
    inner_val = inner_validation(y, groups, args.val_size, rng)

    sample = sample.select(
        "row_id", "user", pl.Series("label", y), pl.Series("fold", fold), pl.Series("inner_val", inner_val)
    )
    args.out.mkdir(parents=True, exist_ok=True)
    sample.write_parquet(args.out / "sample.parquet")

    counts = sample.group_by("fold").agg(pl.len().alias("n"), pl.col("label").sum().alias("n_ato")).sort("fold")
    log.info("sample: %d rows (%d ATO)\n%s", sample.height, y.sum(), counts)
    write_json(
        args.out / "meta.json",
        {**vars(args), "n_store_rows": store.height, "n_sample": sample.height, "counts": counts.to_dicts()},
    )


if __name__ == "__main__":
    main()
