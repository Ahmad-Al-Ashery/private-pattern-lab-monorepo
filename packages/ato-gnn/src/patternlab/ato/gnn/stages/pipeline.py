"""All steps in order with the most common knobs; every step can also be run on its own."""

from __future__ import annotations

import argparse

from ..config import STORE_DIR
from ..store import STORE_FILE
from . import boost, context, evaluate, ingest, reorder, sample, train


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--force-ingest", action="store_true", help="rebuild the store even if it exists")
    p.add_argument("--max-rows", type=int, default=0, help="use only the first N logins of the store (0 = all)")
    p.add_argument("--n-rows", type=int, default=2_000_000, help="random logins to sample (paper: 2M)")
    p.add_argument("--folds", type=int, default=5)
    p.add_argument("--reorder", action="store_true", help="run the optional ATO timestamp rewrite")
    p.add_argument("--epochs", type=int, default=8)
    p.add_argument("--num-workers", type=int, default=8)
    args = p.parse_args(argv)

    if args.force_ingest or not (STORE_DIR / STORE_FILE).exists():
        ingest.main([])
    sample.main(["--max-rows", str(args.max_rows), "--n-rows", str(args.n_rows), "--folds", str(args.folds)])
    if args.reorder:
        reorder.main(["--max-rows", str(args.max_rows)])
    context.main(["--reorder"] if args.reorder else [])
    train.main(["--epochs", str(args.epochs), "--num-workers", str(args.num_workers)])
    boost.main([])
    evaluate.main([])


if __name__ == "__main__":
    main()
