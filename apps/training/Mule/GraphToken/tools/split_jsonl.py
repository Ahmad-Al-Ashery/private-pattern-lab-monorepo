#!/usr/bin/env python3
"""Split an account JSONL into train, validation, and test."""

from __future__ import annotations

import argparse
from pathlib import Path

from patternlab.mule.graphtoken.split import write_splits


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output-directory", default="data")
    parser.add_argument("--validation-fraction", type=float, default=0.1)
    parser.add_argument("--test-fraction", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    counts = write_splits(
        args.input,
        args.output_directory,
        validation_fraction=args.validation_fraction,
        test_fraction=args.test_fraction,
        seed=args.seed,
    )
    print(counts)


if __name__ == "__main__":
    main()
