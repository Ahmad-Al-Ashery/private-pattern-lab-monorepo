"""CLI for account profiles and the mule JSONL."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from .config import ProfileConfig
from .extract import extract_profiles
from .jsonl import write_feature_csv, write_jsonl

# Relative to the working directory (apps/training/Mule).
DEFAULT_DATA = Path("data_csv")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build account-level mule JSONL from parquet extracts.")
    parser.add_argument("--labels", type=Path, default=DEFAULT_DATA / "accounts_labels.parquet")
    parser.add_argument("--transactions", type=Path, default=DEFAULT_DATA / "transactions.parquet")
    parser.add_argument("--output-dir", type=Path, default=Path("ETL") / "data")
    parser.add_argument("--max-accounts", type=int, default=None)
    parser.add_argument(
        "--undersample-not-mule",
        type=int,
        default=ProfileConfig.undersample_not_mule,
        help="How many not_mule accounts to keep. 0 keeps mule accounts only (with their pre-onset snapshots).",
    )
    parser.add_argument("--seed", type=int, default=ProfileConfig.seed)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args(argv)
    config = ProfileConfig(seed=args.seed, undersample_not_mule=args.undersample_not_mule)
    profiles = extract_profiles(
        args.labels,
        args.transactions,
        max_accounts=args.max_accounts,
        config=config,
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    feature_path = write_feature_csv(profiles, args.output_dir / "account_features.csv")
    jsonl_path, counts = write_jsonl(
        profiles,
        args.output_dir / "accounts.jsonl",
        undersample_not_mule=args.undersample_not_mule,
        seed=args.seed,
        config=config,
    )
    logging.info("features %s", feature_path)
    logging.info("jsonl %s counts %s", jsonl_path, counts)
    return 0
