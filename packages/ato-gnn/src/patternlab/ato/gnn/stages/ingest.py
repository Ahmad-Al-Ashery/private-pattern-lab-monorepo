"""Step 1: stream the RBA CSV into the integer-coded Parquet store (run once)."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..config import DEFAULT_CSV, STORE_DIR
from ..store import ingest
from ..utils import setup_logging


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    p.add_argument("--out", type=Path, default=STORE_DIR)
    p.add_argument("--n-rows", type=int, default=0, help="read only the first N CSV rows (0 = all)")
    p.add_argument("--keep-raw", action="store_true", help="keep the intermediate string-typed parquet")
    args = p.parse_args(argv)
    setup_logging()
    ingest(args.csv, args.out, n_rows=args.n_rows, keep_raw=args.keep_raw)


if __name__ == "__main__":
    main()
