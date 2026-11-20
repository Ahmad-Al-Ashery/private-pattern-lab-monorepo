"""CLI: convert AMLNet_August 2025.csv into Algorithm 2 detection features."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import pandas as pd

from .clickhouse import connect as clickhouse_connect_client
from .clickhouse import load_batch_with_history
from .config import FEATURE_COLUMNS, FeatureConfig
from .extract import extract_features, load_amlnet_csv
from .jsonl import write_eval_jsonl_from_features

# Relative to the working directory (apps/training/AML).
DEFAULT_INPUT = Path("AMLNet_August 2025.csv")
DEFAULT_OUTPUT = Path("ETL") / "amlnet_features.csv"

logger = logging.getLogger("ETL")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Extract AMLNet Algorithm 2 features "
            "(amount, temporal, network) from the transaction CSV."
        )
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT,
        help="Path to AMLNet_August 2025.csv",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="Feature table path (.csv or .parquet). Use .jsonl to write eval JSONL as the main output.",
    )
    parser.add_argument(
        "--from-clickhouse",
        action="store_true",
        help="Load the next ClickHouse batch (plus account-scoped 90d history) instead of a CSV.",
    )
    parser.add_argument(
        "--no-gold",
        action="store_true",
        help="Write JSONL input only: no gold output labels or reasons.",
    )
    parser.add_argument(
        "--cursor-ts",
        default=None,
        help="ISO timestamp exclusive lower bound for --from-clickhouse.",
    )
    parser.add_argument(
        "--cursor-txn-id",
        default="",
        help="txn_id exclusive lower bound paired with --cursor-ts.",
    )
    parser.add_argument(
        "--inference-batch-size",
        type=int,
        default=1000,
        help="ClickHouse batch size for --from-clickhouse (default 1000).",
    )
    parser.add_argument(
        "--from-features",
        type=Path,
        default=None,
        help="Skip extraction and build JSONL from an existing feature CSV/parquet",
    )
    parser.add_argument(
        "--jsonl",
        type=Path,
        default=None,
        help="Also write eval_zeroshot JSONL (labels stay in output, not input)",
    )
    parser.add_argument(
        "--jsonl-undersample-benign",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Keep every AML JSONL row (layering/structuring/integration) and "
            "random-undersample benign_normal + benign_high_velocity to N rows, "
            "in proportion. 0 keeps AML only. Omit to write every row."
        ),
    )
    parser.add_argument(
        "--jsonl-seed",
        type=int,
        default=7,
        help="RNG seed used when --jsonl-undersample-benign is set",
    )
    parser.add_argument(
        "--jsonl-reason-provider",
        choices=("programmatic", "openai", "gemini", "ollama"),
        default="programmatic",
        help=(
            "Gold reasons (default programmatic, no API). "
            "openai uses OPENAI_API_KEY; gemini uses GEMINI_API_KEY; "
            "ollama uses OLLAMA_BASE_URL (default http://10.10.10.2:11434)."
        ),
    )
    parser.add_argument(
        "--jsonl-reason-model",
        default=None,
        help=(
            "Reason model override. Defaults: gpt-5.6-luna (openai), "
            "gemini-3.6-flash (gemini), qwen3:14b (ollama)."
        ),
    )
    parser.add_argument(
        "--jsonl-reason-base-url",
        default=None,
        help="Ollama / OpenAI-compatible base URL (default http://10.10.10.2:11434)",
    )
    parser.add_argument(
        "--nrows",
        type=int,
        default=None,
        help="Read only the first N rows (a chronological sample)",
    )
    parser.add_argument(
        "--network-depth",
        type=int,
        default=5,
        help="Max hops for the A/B in-out NetworkX chain (default 5)",
    )
    parser.add_argument(
        "--network-children",
        type=int,
        default=3,
        help="Max unique counterparties per in/out direction at each hop (default 5)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=1000,
        help="Paper detection batch size (default 1000). Unused for graph metrics.",
    )
    return parser.parse_args(argv)


def _write_table(df, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix == ".parquet":
        df.to_parquet(path, index=False)
    elif suffix in {".csv", ""}:
        if suffix == "":
            path = path.with_suffix(".csv")
        df.to_csv(path, index=False)
    else:
        raise ValueError(
            f"Unsupported feature-table suffix {path.suffix!r}; use .csv or .parquet"
        )
    logger.info("wrote %s rows to %s", f"{len(df):,}", path)


def _write_jsonl(
    df,
    path: Path,
    *,
    undersample_benign: int | None,
    seed: int,
    reason_provider: str | None,
    reason_model: str | None,
    include_gold: bool = True,
    score_txn_ids: set[str] | None = None,
    source: str = "AMLNet",
) -> None:
    logger.info("writing JSONL in batches to %s", path)
    _path, counts = write_eval_jsonl_from_features(
        df,
        path,
        undersample_benign=undersample_benign,
        seed=seed,
        reason_provider=reason_provider,
        reason_model=reason_model,
        include_gold=include_gold,
        score_txn_ids=score_txn_ids,
        source=source,
    )
    logger.info("wrote %s JSONL records to %s", f"{sum(counts.values()):,}", _path)
    logger.info("JSONL labels: %s", counts)


def _log_sanity(df) -> None:
    cols = [c for c in FEATURE_COLUMNS if c in df.columns]
    logger.info("feature columns: %s", ", ".join(cols))
    if "laundering_typology" not in df.columns:
        return
    grouped = df.groupby("laundering_typology", dropna=False)[cols].mean(
        numeric_only=True
    )
    logger.info(
        "mean features by typology:\n%s",
        grouped.to_string(float_format=lambda x: f"{x:.6f}"),
    )


def _load_feature_table(path: Path) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix == ".parquet":
        return pd.read_parquet(path)
    if suffix in {".csv", ""}:
        return pd.read_csv(path)
    raise ValueError(f"Unsupported feature-table suffix {path.suffix!r}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    jsonl_path = args.jsonl
    if args.output.suffix.lower() == ".jsonl":
        jsonl_path = jsonl_path or args.output

    if args.from_features is not None:
        logger.info("loading features from %s", args.from_features)
        features = _load_feature_table(args.from_features)
        score_ids = None
        source = "AMLNet"
    elif args.from_clickhouse:
        from datetime import datetime, timezone

        cursor_ts = None
        if args.cursor_ts:
            cursor_ts = datetime.fromisoformat(args.cursor_ts.replace("Z", "+00:00"))
            if cursor_ts.tzinfo is None:
                cursor_ts = cursor_ts.replace(tzinfo=timezone.utc)
        client = clickhouse_connect_client()
        try:
            batch, combined = load_batch_with_history(
                client,
                cursor_ts=cursor_ts,
                cursor_txn_id=args.cursor_txn_id or None,
                limit=args.inference_batch_size,
            )
        finally:
            client.close()
        if combined.empty:
            logger.info("ClickHouse batch is empty")
            features = combined
            score_ids = set()
        else:
            config = FeatureConfig(
                batch_size=args.batch_size,
                network_max_depth=args.network_depth,
                network_max_children=args.network_children,
            )
            logger.info(
                "loaded %s combined rows (%s batch); extracting features",
                f"{len(combined):,}",
                f"{len(batch):,}",
            )
            features = extract_features(
                combined, config, history_key="customer_id"
            )
            score_ids = set(batch["txn_id"].astype(str))
        source = "clickhouse"
    else:
        config = FeatureConfig(
            batch_size=args.batch_size,
            network_max_depth=args.network_depth,
            network_max_children=args.network_children,
        )
        logger.info("loading %s (nrows=%s)", args.input, args.nrows)
        raw = load_amlnet_csv(args.input, nrows=args.nrows)
        logger.info("loaded %s transactions; extracting features", f"{len(raw):,}")
        features = extract_features(raw, config)
        logger.info("feature extraction finished")
        score_ids = None
        source = "AMLNet"

    logger.info("summarizing features")
    _log_sanity(features)
    if args.from_features is None and args.output.suffix.lower() != ".jsonl":
        logger.info("writing feature table to %s", args.output)
        _write_table(features, args.output)
    if jsonl_path is not None:
        if args.jsonl_reason_base_url:
            os.environ["OLLAMA_BASE_URL"] = args.jsonl_reason_base_url
        _write_jsonl(
            features,
            jsonl_path,
            undersample_benign=args.jsonl_undersample_benign,
            seed=args.jsonl_seed,
            reason_provider=args.jsonl_reason_provider,
            reason_model=args.jsonl_reason_model,
            include_gold=not args.no_gold,
            score_txn_ids=score_ids,
            source=source,
        )
    elif args.from_features is not None:
        raise SystemExit("`--from-features` requires `--jsonl` or `--output *.jsonl`")
    return 0


if __name__ == "__main__":
    sys.exit(main())
