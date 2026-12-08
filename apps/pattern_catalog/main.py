"""Pattern catalog app: the single entry point. All logic lives in patternlab.pattern_index.

    uv run python main.py                      # fetch missing inputs + full build (baseline cosine)
    uv run python main.py fetch [--force-fetch]
    uv run python main.py load                 # steps 1-2 only
    uv run python main.py embed                # steps 1-3 only
    uv run python main.py sample-pairs         # write output/dedupe_samples.csv to label
    uv run python main.py tune [--relation related]
    uv run python main.py run --dedupe "cosine & mutual_knn & (cross_encoder | nli)"
    uv run python main.py compare --dedupe baseline "cosine & mutual_knn" all
    uv run python main.py run --cluster all    # + unlabeled clustering columns
    uv run python main.py taxonomy             # taxonomy/pattern_categories.yaml (version 3)
    uv run python main.py --list-gates         # every gate, clusterer and preset

See README.md for every option.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from patternlab.pattern_index import cluster, pipeline, similarity
from patternlab.pattern_index.sources import fetch_sources, service_account_from_env

APP_DIR = Path(__file__).resolve().parent
REPO_ROOT = APP_DIR.parents[1]
DEFAULT_ENV_FILE = REPO_ROOT / "env" / "pattern_catalog.env"
DEFAULT_TAXONOMY_PATH = APP_DIR / "taxonomy" / "pattern_categories.yaml"

COMMANDS = ("run", "fetch", "load", "embed", "sample-pairs", "tune", "compare", "taxonomy")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Build patterns.parquet + LanceDB table from the pattern sources.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("command", nargs="?", default="run", choices=COMMANDS, help="what to run")
    p.add_argument(
        "--list-gates",
        action="store_true",
        help="print every similarity gate, preset and clusterer with its parameters, then exit",
    )

    io = p.add_argument_group("paths")
    io.add_argument("--input-dir", type=Path, default=APP_DIR / "input")
    io.add_argument("--output-dir", type=Path, default=APP_DIR / "output")
    io.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    io.add_argument("--taxonomy-path", type=Path, default=DEFAULT_TAXONOMY_PATH)

    p.add_argument(
        "--all",
        dest="all_sources",
        action="store_true",
        help="use all 12 source files; by default only the v3 catalogue is fetched and loaded",
    )

    fetch = p.add_argument_group("fetch")
    fetch.add_argument("--skip-fetch", action="store_true", help="never download; inputs must exist")
    fetch.add_argument("--force-fetch", action="store_true", help="download every input again")

    emb = p.add_argument_group("embed (defaults from env, then package)")
    emb.add_argument("--model", default=None, help="overrides EMBEDDING_MODEL")
    emb.add_argument("--re-embed", action="store_true", help="ignore the embeddings cache")
    emb.add_argument("--batch-size", type=int, default=None)
    emb.add_argument("--device", default=None, help="cpu / cuda / mps; overrides EMBEDDING_DEVICE")

    dd = p.add_argument_group("dedupe (similarity circuit)")
    dd.add_argument(
        "--dedupe",
        nargs="+",
        default=None,
        metavar="CIRCUIT",
        help='circuit of gates, e.g. "cosine & mutual_knn & (cross_encoder | nli)", or a preset '
        "(baseline, all); overrides DEDUPE_CIRCUIT. `compare` takes several (or one string split on ';').",
    )
    dd.add_argument("--threshold", type=float, default=None, help="cosine gate t; overrides DEDUPE_THRESHOLD")
    dd.add_argument(
        "--related-threshold",
        type=float,
        default=None,
        help="cosine gate t for v3 parent/child and sibling pairs; overrides DEDUPE_RELATED_THRESHOLD",
    )
    dd.add_argument(
        "--candidate-floor",
        "--log-floor",
        dest="candidate_floor",
        type=float,
        default=None,
        help="loosest cosine for a candidate pair (also the lowest score in dedupe_log.csv)",
    )
    dd.add_argument(
        "--leiden-resolution",
        type=float,
        default=None,
        help="higher = smaller duplicate groups; overrides DEDUPE_LEIDEN_RESOLUTION",
    )
    dd.add_argument("--reranker-model", default=None, help="cross_encoder gate model; overrides RERANKER_MODEL")
    dd.add_argument("--nli-model", default=None, help="nli gate model; overrides NLI_MODEL")
    dd.add_argument("--pair-batch-size", type=int, default=None, help="batch size of the cross-encoder / NLI models")
    dd.add_argument("--samples-per-band", type=int, default=None)
    dd.add_argument("--seed", type=int, default=None, help="random seed for sample-pairs, Leiden and UMAP")
    dd.add_argument(
        "--labels",
        type=Path,
        default=None,
        help="labelled CSV for `tune` (default: output/dedupe_samples.csv)",
    )
    dd.add_argument("--min-precision", type=float, default=0.9, help="dup rate a band needs in `tune`")
    dd.add_argument(
        "--relation",
        choices=("unrelated", "related"),
        default="unrelated",
        help="which pairs `tune` reads: unrelated (DEDUPE_THRESHOLD) or related (DEDUPE_RELATED_THRESHOLD)",
    )

    cat = p.add_argument_group("category")
    cat.add_argument("--k", type=int, default=None, help="neighbours that vote; overrides CATEGORY_KNN_K")
    cat.add_argument("--min-confidence", type=float, default=None, help="overrides CATEGORY_MIN_CONFIDENCE")
    cat.add_argument(
        "--include-related",
        dest="exclude_related",
        action="store_const",
        const=False,
        default=None,
        help="let a v3 row's parent/children/siblings/duplicates vote for it (inflates agreement)",
    )

    cl = p.add_argument_group("unlabeled clustering")
    cl.add_argument(
        "--cluster",
        default=None,
        metavar="SPEC",
        help='none, all, or a list like "umap_hdbscan(min_cluster_size=8), agglomerative"; overrides CLUSTERERS',
    )

    out = p.add_argument_group("output")
    out.add_argument("--library-tag", default=None, help="overrides LIBRARY_TAG, e.g. v0.1")

    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p


def drop_blank_args(argv: list[str]) -> list[str]:
    """Ignore '' and '--option=' so launch configs can pass every option and leave some unset."""
    return [a for a in argv if a and not (a.startswith("--") and a.endswith("="))]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(drop_blank_args(sys.argv[1:] if argv is None else argv))
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not args.verbose:  # model downloads log every HTTP request at INFO
        for noisy in ("httpx", "httpx2", "huggingface_hub", "urllib3", "filelock"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.list_gates:
        print(similarity.describe_gates())
        print()
        print(cluster.describe_clusterers())
        return 0

    load_dotenv(args.env_file)
    # Several circuits: separate arguments, or one argument split on ';' (handy in launch configs).
    circuits = [c.strip() for arg in (args.dedupe or []) for c in arg.split(";") if c.strip()]
    if len(circuits) > 1 and args.command != "compare":
        raise SystemExit(f"`{args.command}` takes one --dedupe circuit; use `compare` for several")

    cfg = pipeline.CatalogConfig.from_env(
        args.input_dir,
        args.output_dir,
        embedding_model=args.model,
        all_sources=args.all_sources or None,
        re_embed=args.re_embed or None,
        batch_size=args.batch_size,
        device=args.device,
        dedupe_circuit=circuits[0] if len(circuits) == 1 else None,
        dedupe_threshold=args.threshold,
        related_threshold=args.related_threshold,
        candidate_floor=args.candidate_floor,
        leiden_resolution=args.leiden_resolution,
        reranker_model=args.reranker_model,
        nli_model=args.nli_model,
        pair_batch_size=args.pair_batch_size,
        samples_per_band=args.samples_per_band,
        sample_seed=args.seed,
        knn_k=args.k,
        min_confidence=args.min_confidence,
        exclude_related=args.exclude_related,
        clusterers=args.cluster,
        library_tag=args.library_tag,
    )
    # Fail fast on a typo in a circuit or clusterer list, before any loading.
    for c in circuits or [cfg.dedupe_circuit]:
        similarity.parse_circuit(c)
    cluster.parse_clusterers(cfg.clusterers)

    logging.getLogger("pattern_catalog").info("config: %s", pipeline.config_summary(cfg))

    if args.command == "tune":
        related = args.relation == "related"
        table, threshold = pipeline.tune_stage(
            args.labels or cfg.samples_path,
            bands=cfg.related_bands if related else cfg.bands,
            min_precision=args.min_precision,
            relation=args.relation,
        )
        print(table.to_string(index=False))
        target = "DEDUPE_RELATED_THRESHOLD" if related else "DEDUPE_THRESHOLD"
        print(
            f"\nsuggested {target}: "
            f"{threshold if threshold is not None else 'none (no band is clean enough)'}"
        )
        return 0

    if not args.skip_fetch:
        fetch_sources(
            cfg.input_dir,
            credentials=service_account_from_env,
            force=args.force_fetch,
            all_sources=cfg.all_sources,
        )
    if args.command == "fetch":
        return 0

    if args.command == "load":
        pipeline.load_stage(cfg)
    elif args.command == "embed":
        if not cfg.merged_raw_path.is_file():
            raise FileNotFoundError(f"{cfg.merged_raw_path} not found. Please run the load step first.")
        merged = pd.read_parquet(cfg.merged_raw_path)
        pipeline.embed_stage(cfg, merged)
    elif args.command == "sample-pairs":
        print(pipeline.sample_pairs_stage(cfg))
    elif args.command == "compare":
        table = pipeline.compare_stage(cfg, circuits or list(pipeline.DEFAULT_COMPARE))
        print()
        print(table.to_string(index=False))
        print(f"\nper-pair detail: {cfg.compare_pairs_path}")
    elif args.command == "taxonomy":
        print(pipeline.taxonomy_stage(cfg, args.taxonomy_path))
    else:
        result = pipeline.build_catalog(cfg)
        print()
        print(result.summary_md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
