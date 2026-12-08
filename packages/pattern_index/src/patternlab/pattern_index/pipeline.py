"""The pattern-catalog pipeline: source files -> ``patterns.parquet`` + LanceDB.

Each stage is a function taking a ``CatalogConfig``; ``build_catalog`` runs them
all. Apps only build a config and call these.

    load_stage          Step 1-2  loaders -> merged frame, validated -> merged_raw.parquet
    embed_stage         Step 3    vectors (cached in embeddings.parquet)
    dedupe_stage        Step 4    similarity circuit -> dup pairs -> Leiden groups + medoids
    compare_stage       Step 4    several circuits side by side -> dedupe_compare.csv
    sample_pairs_stage  Step 4.3  dedupe_samples.csv for hand labelling
    tune_stage          Step 4.3  dup rate per band from the labelled CSV -> threshold
    taxonomy_stage      Step 5    frozen v3 families -> categories YAML
    build_catalog       Step 1-6  everything -> patterns.parquet, LanceDB, logs, summary
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, fields
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from patternlab.pattern_index import (
    categorize,
    cluster,
    dedupe,
    embeddings,
    loaders,
    similarity,
    sources,
    store,
)
from patternlab.pattern_index.validate import validate_merged

log = logging.getLogger(__name__)

DEFAULT_LIBRARY_TAG = "v0.1"
# What `compare` runs when no circuits are given: the baseline, each gate added to it, all.
DEFAULT_COMPARE = (
    "baseline",
    "cosine & mutual_knn",
    "cosine & cross_encoder",
    "cosine & nli",
    "all",
)
TAXONOMY_VERSION = 3

# Columns written to the LanceDB table (plus ``vector`` and any ``cluster_*``).
LANCE_COLUMNS = [
    *loaders.COLUMNS,
    "category",
    "category_confidence",
    "suggested_category",
    "placed_by",
    "agrees",
    "review_reason",
    "duplicate_of",
    "dup_group",
]

# Environment variables read by CatalogConfig.from_env (CLI arguments win).
ENV_VARS = {
    "embedding_model": "EMBEDDING_MODEL",
    "device": "EMBEDDING_DEVICE",
    "dedupe_circuit": "DEDUPE_CIRCUIT",
    "dedupe_threshold": "DEDUPE_THRESHOLD",
    "related_threshold": "DEDUPE_RELATED_THRESHOLD",
    "candidate_floor": "DEDUPE_CANDIDATE_FLOOR",
    "leiden_resolution": "DEDUPE_LEIDEN_RESOLUTION",
    "reranker_model": "RERANKER_MODEL",
    "nli_model": "NLI_MODEL",
    "min_confidence": "CATEGORY_MIN_CONFIDENCE",
    "knn_k": "CATEGORY_KNN_K",
    "exclude_related": "CATEGORY_EXCLUDE_RELATED",
    "clusterers": "CLUSTERERS",
    "library_tag": "LIBRARY_TAG",
}


@dataclass
class CatalogConfig:
    input_dir: Path
    output_dir: Path
    embedding_model: str  # no default: the app pins it (EMBEDDING_MODEL)
    all_sources: bool = False  # False: v3 catalogue only; True: all 7 sources
    re_embed: bool = False
    batch_size: int = 64
    device: str | None = None
    # dedupe
    dedupe_circuit: str = "baseline"
    dedupe_threshold: float = dedupe.DEFAULT_THRESHOLD
    related_threshold: float = dedupe.DEFAULT_RELATED_THRESHOLD
    candidate_floor: float = dedupe.DEFAULT_CANDIDATE_FLOOR
    leiden_resolution: float = dedupe.DEFAULT_LEIDEN_RESOLUTION
    reranker_model: str = similarity.DEFAULT_RERANKER_MODEL
    nli_model: str = similarity.DEFAULT_NLI_MODEL
    pair_batch_size: int = 32
    bands: tuple[tuple[float, float], ...] = dedupe.DEFAULT_BANDS
    related_bands: tuple[tuple[float, float], ...] = dedupe.DEFAULT_RELATED_BANDS
    samples_per_band: int = 30
    sample_seed: int = 42
    # categorize
    knn_k: int = categorize.DEFAULT_K
    min_confidence: float = categorize.DEFAULT_MIN_CONFIDENCE
    exclude_related: bool = True
    # unlabeled clustering
    clusterers: str = cluster.NONE
    # store
    library_tag: str = DEFAULT_LIBRARY_TAG
    table_name: str = store.TABLE_NAME

    @classmethod
    def from_env(
        cls, input_dir: str | Path, output_dir: str | Path, **overrides: Any
    ) -> CatalogConfig:
        """Defaults < environment variables (``ENV_VARS``) < ``overrides`` that are not None.

        ``embedding_model`` has no default: it must come from ``EMBEDDING_MODEL``
        or an ``embedding_model`` override.
        """
        types = {f.name: f.type for f in fields(cls)}
        values: dict[str, Any] = {}
        for name, var in ENV_VARS.items():
            raw = os.environ.get(var)
            if raw not in (None, ""):
                values[name] = _coerce(raw, types[name])
        values.update({k: v for k, v in overrides.items() if v is not None})
        if not values.get("embedding_model"):
            raise ValueError(
                f"{ENV_VARS['embedding_model']} is not set. Pin it in the app's env file "
                "(e.g. EMBEDDING_MODEL=BAAI/bge-small-en-v1.5) or pass --model."
            )
        return cls(input_dir=Path(input_dir), output_dir=Path(output_dir), **values)

    @property
    def similarity_defaults(self) -> dict[str, Any]:
        """What gate parameters left as None resolve to."""
        return {
            "threshold": self.dedupe_threshold,
            "related_threshold": self.related_threshold,
            "reranker_model": self.reranker_model,
            "nli_model": self.nli_model,
        }

    # output paths
    @property
    def merged_raw_path(self) -> Path:
        return self.output_dir / "merged_raw.parquet"

    @property
    def embeddings_path(self) -> Path:
        return self.output_dir / "embeddings.parquet"

    @property
    def pair_cache_dir(self) -> Path:
        return self.output_dir / "pair_cache"

    @property
    def samples_path(self) -> Path:
        return self.output_dir / "dedupe_samples.csv"

    @property
    def dedupe_log_path(self) -> Path:
        return self.output_dir / "dedupe_log.csv"

    @property
    def compare_path(self) -> Path:
        return self.output_dir / "dedupe_compare.csv"

    @property
    def compare_pairs_path(self) -> Path:
        return self.output_dir / "dedupe_compare_pairs.csv"

    @property
    def review_queue_path(self) -> Path:
        return self.output_dir / "review_queue.csv"

    @property
    def category_report_path(self) -> Path:
        return self.output_dir / "category_report.csv"

    @property
    def cluster_report_path(self) -> Path:
        return self.output_dir / "cluster_report.csv"

    @property
    def lancedb_dir(self) -> Path:
        return self.output_dir / "lancedb"

    @property
    def patterns_path(self) -> Path:
        return self.output_dir / "patterns.parquet"

    @property
    def summary_md_path(self) -> Path:
        return self.output_dir / "summary.md"

    @property
    def summary_json_path(self) -> Path:
        return self.output_dir / "summary.json"


def _coerce(raw: str, type_name: Any) -> Any:
    text = str(type_name)
    if "bool" in text:
        return raw.strip().lower() in {"1", "true", "yes", "y", "on"}
    if "float" in text:
        return float(raw)
    if "int" in text:
        return int(raw)
    return raw


@dataclass
class CatalogResult:
    patterns_path: Path
    library_version: str
    lance_version: int
    counts: dict[str, Any]
    per_source: pd.DataFrame
    summary_md: str


# --------------------------------------------------------------------------- stages


def check_inputs(cfg: CatalogConfig) -> None:
    missing = sources.missing_inputs(cfg.input_dir, cfg.all_sources)
    if missing:
        raise FileNotFoundError(
            f"{len(missing)} input file(s) missing in {cfg.input_dir}: {missing}. "
            "Run the fetch step (drop --skip-fetch)."
        )


def load_stage(cfg: CatalogConfig) -> pd.DataFrame:
    """Steps 1-2: load v3 (or all 7 sources), validate, save ``merged_raw.parquet``."""
    check_inputs(cfg)
    merged = loaders.load_all(cfg.input_dir, cfg.all_sources)
    counts = validate_merged(merged)
    log.info("Rows per source:\n%s", counts.to_string(index=False))
    cfg.output_dir.mkdir(parents=True, exist_ok=True)
    merged.to_parquet(cfg.merged_raw_path, index=False)
    log.info("Wrote %s (%d rows)", cfg.merged_raw_path, len(merged))
    return merged


def embed_stage(cfg: CatalogConfig, merged: pd.DataFrame) -> np.ndarray:
    """Step 3: unit vectors for ``merged.text``, aligned with its rows."""
    return embeddings.load_or_embed(
        merged,
        cfg.embeddings_path,
        cfg.embedding_model,
        re_embed=cfg.re_embed,
        batch_size=cfg.batch_size,
        device=cfg.device,
    )


def _candidate_floor(cfg: CatalogConfig, circuits: list[similarity.Node]) -> float:
    """Loosest cosine any circuit can need: candidates below it are never scored."""
    floor = min(cfg.candidate_floor, cfg.dedupe_threshold, cfg.related_threshold)
    for circuit in circuits:
        for gate in circuit.leaves():
            if isinstance(gate, similarity.Cosine):
                floor = min([floor, *(v for v in (gate.t, gate.t_related) if v is not None)])
    return floor


def similarity_context(
    cfg: CatalogConfig,
    merged: pd.DataFrame,
    vectors: np.ndarray,
    circuits: list[similarity.Node],
    floor: float | None = None,
) -> similarity.PairContext:
    return similarity.PairContext.build(
        merged,
        vectors,
        floor=_candidate_floor(cfg, circuits) if floor is None else floor,
        defaults=cfg.similarity_defaults,
        cache_dir=cfg.pair_cache_dir,
        device=cfg.device,
        batch_size=cfg.pair_batch_size,
    )


def dedupe_stage(
    cfg: CatalogConfig, merged: pd.DataFrame, vectors: np.ndarray
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Step 4: run ``cfg.dedupe_circuit``, write ``dedupe_log.csv``, group with Leiden.

    Returns (pairs, catalog with ``dup_group`` / ``duplicate_of``).
    """
    circuit = similarity.parse_circuit(cfg.dedupe_circuit)
    ctx = similarity_context(cfg, merged, vectors, [circuit])
    pairs = similarity.run_circuit(circuit, ctx)
    dedupe.dedupe_log(pairs).to_csv(cfg.dedupe_log_path, index=False)
    log.info("Wrote %s (%d pairs)", cfg.dedupe_log_path, len(pairs))
    catalog = dedupe.assign_groups(
        merged, pairs, vectors, resolution=cfg.leiden_resolution, seed=cfg.sample_seed
    )
    return pairs, catalog


def _labelled_pairs(path: Path) -> pd.DataFrame | None:
    """Hand labels from ``dedupe_samples.csv`` as (key, is_dup), or None if there are none."""
    if not path.is_file():
        return None
    labels = pd.read_csv(path, dtype={"label": str}, keep_default_na=False)
    if not {"uid_a", "uid_b", "label"} <= set(labels.columns):
        return None
    labels = labels.assign(is_dup=labels["label"].map(dedupe.parse_label)).dropna(subset=["is_dup"])
    if labels.empty:
        return None
    labels["key"] = [frozenset(p) for p in zip(labels["uid_a"], labels["uid_b"])]
    return labels[["key", "is_dup"]]


def compare_stage(cfg: CatalogConfig, circuits: list[str]) -> pd.DataFrame:
    """Run several circuits on the same candidates and compare them.

    Writes ``dedupe_compare.csv`` (one row per circuit) and
    ``dedupe_compare_pairs.csv`` (one row per candidate pair: every score and a
    pass/fail column per circuit). The first circuit is the reference for overlap.
    With hand labels in ``dedupe_samples.csv``, precision / recall / F1 are added.
    """
    if not circuits:
        raise ValueError("compare needs at least one circuit")
    merged = load_stage(cfg)
    vectors = embed_stage(cfg, merged)
    parsed = [similarity.parse_circuit(c) for c in circuits]
    ctx = similarity_context(cfg, merged, vectors, parsed)
    labels = _labelled_pairs(cfg.samples_path)

    uids = ctx.df["uid"].to_numpy()
    keys = [frozenset(p) for p in zip(uids[ctx.pairs["_i"]], uids[ctx.pairs["_j"]])]
    passes: dict[str, np.ndarray] = {}
    rows = []
    reference: set | None = None
    for text, circuit in zip(circuits, parsed):
        pairs = similarity.run_circuit(circuit, ctx)
        catalog = dedupe.assign_groups(
            merged, pairs, vectors, resolution=cfg.leiden_resolution, seed=cfg.sample_seed
        )
        dups = pairs[pairs["decision"] == similarity.DUP]
        dup_keys = {frozenset(p) for p in zip(dups["uid_a"], dups["uid_b"])}
        passes[str(circuit)] = np.array([k in dup_keys for k in keys])
        if reference is None:
            reference = dup_keys
        union = reference | dup_keys
        is_rel = pairs["relation"] != similarity.UNRELATED
        row: dict[str, Any] = {
            "circuit": str(circuit),
            "given_as": text,
            "dup_pairs": len(dup_keys),
            "related_dup_pairs": int(((pairs["decision"] == similarity.DUP) & is_rel).sum()),
            "groups": int(catalog["dup_group"].nunique(dropna=True)),
            "rows_marked_dup": int(catalog["duplicate_of"].notna().sum()),
            "jaccard_vs_first": round(len(reference & dup_keys) / len(union), 4) if union else 1.0,
            "only_here": len(dup_keys - reference),
            "only_in_first": len(reference - dup_keys),
        }
        if labels is not None:
            pred = labels["key"].map(lambda k: k in dup_keys).astype(float)
            tp = float((pred * labels["is_dup"]).sum())
            fp = float((pred * (1 - labels["is_dup"])).sum())
            fn = float(((1 - pred) * labels["is_dup"]).sum())
            precision = tp / (tp + fp) if tp + fp else float("nan")
            recall = tp / (tp + fn) if tp + fn else float("nan")
            row.update(
                labelled=len(labels),
                precision=round(precision, 3),
                recall=round(recall, 3),
                f1=round(2 * precision * recall / (precision + recall), 3)
                if precision + recall
                else float("nan"),
            )
        rows.append(row)

    table = pd.DataFrame(rows)
    table.to_csv(cfg.compare_path, index=False)
    log.info("Wrote %s (%d circuits)", cfg.compare_path, len(table))

    detail = pd.concat(
        [
            pd.DataFrame(
                {
                    "uid_a": uids[ctx.pairs["_i"]],
                    "uid_b": uids[ctx.pairs["_j"]],
                    "relation": ctx.pairs["relation"],
                    "cosine": ctx.pairs["cosine"].round(4),
                }
            ),
            ctx.score_table(similarity.And(*parsed)).drop(columns="cosine", errors="ignore").round(4),
            pd.DataFrame({f"pass[{name}]": mask for name, mask in passes.items()}),
        ],
        axis=1,
    )
    detail = detail.sort_values("cosine", ascending=False, kind="stable")
    detail.to_csv(cfg.compare_pairs_path, index=False)
    log.info("Wrote %s (%d pairs)", cfg.compare_pairs_path, len(detail))
    return table


def sample_pairs_stage(cfg: CatalogConfig) -> Path:
    """Step 4.3: write ``dedupe_samples.csv`` (fill in the ``label`` column by hand)."""
    if cfg.samples_path.exists():
        raise FileExistsError(
            f"{cfg.samples_path} already exists and may hold your labels; move it away first."
        )
    merged = load_stage(cfg)
    vectors = embed_stage(cfg, merged)
    floor = min(lo for lo, _ in (*cfg.bands, *cfg.related_bands))
    baseline = similarity.parse_circuit("baseline")
    ctx = similarity_context(cfg, merged, vectors, [baseline], floor=floor)
    pairs = similarity.run_circuit(baseline, ctx)
    samples = dedupe.sample_pairs(
        merged,
        pairs,
        bands=cfg.bands,
        related_bands=cfg.related_bands,
        per_band=cfg.samples_per_band,
        seed=cfg.sample_seed,
    )
    samples.to_csv(cfg.samples_path, index=False)
    log.info("Wrote %s (%d pairs to label)", cfg.samples_path, len(samples))
    return cfg.samples_path


def tune_stage(
    labels_path: str | Path,
    bands: tuple[tuple[float, float], ...] = dedupe.DEFAULT_BANDS,
    min_precision: float = 0.9,
    relation: str = dedupe.UNRELATED_GROUP,
) -> tuple[pd.DataFrame, float | None]:
    """Step 4.3: dup rate per band from a labelled CSV, and the suggested threshold."""
    labels = pd.read_csv(labels_path, dtype={"label": str}, keep_default_na=False)
    return dedupe.tune_threshold(labels, bands=bands, min_precision=min_precision, relation=relation)


def _yaml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # a JSON string is a valid YAML scalar


def taxonomy_stage(cfg: CatalogConfig, path: str | Path) -> Path:
    """Step 5: freeze the v3 families and categories as a versioned YAML file."""
    path = Path(path)
    check_inputs(cfg)
    v3 = loaders.load_v3(cfg.input_dir)
    v3 = v3[v3["category_label"] != ""]
    lines = [
        "# Frozen pattern categories, generated by `main.py taxonomy` from the v3 catalogue.",
        "# The classifier places patterns into `categories[].name`; do not edit by hand.",
        f"version: {TAXONOMY_VERSION}",
        f"generated: {date.today().isoformat()}",
        f"source: {_yaml_str(sources.V3_FILE)}",
        "level: category",
        f"families_count: {v3['family'].nunique()}",
        f"categories_count: {v3['category_label'].nunique()}",
        f"patterns_count: {len(v3)}",
        "families:",
    ]
    for family, rows in v3.groupby("family", sort=True):
        lines += [f"  - name: {_yaml_str(family)}", f"    patterns: {len(rows)}", "    categories:"]
        for category, n in rows["category_label"].value_counts().sort_index().items():
            lines += [f"      - name: {_yaml_str(category)}", f"        patterns: {int(n)}"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info(
        "Wrote %s (version %d: %d families, %d categories)",
        path, TAXONOMY_VERSION, v3["family"].nunique(), v3["category_label"].nunique(),
    )
    return path


def build_catalog(cfg: CatalogConfig) -> CatalogResult:
    """Steps 1-6 end to end."""
    merged = load_stage(cfg)
    vectors = embed_stage(cfg, merged)

    pairs, catalog = dedupe_stage(cfg, merged, vectors)

    catalog = categorize.draft_categories(
        catalog,
        vectors,
        k=cfg.knn_k,
        min_confidence=cfg.min_confidence,
        exclude_related=cfg.exclude_related,
    )
    queue = categorize.review_queue(catalog)
    queue.to_csv(cfg.review_queue_path, index=False)
    log.info("Wrote %s (%d rows)", cfg.review_queue_path, len(queue))
    cat_report = categorize.category_report(catalog)
    cat_report.to_csv(cfg.category_report_path, index=False)
    log.info("Wrote %s (%d categories)", cfg.category_report_path, len(cat_report))

    catalog, cluster_report = cluster.run_clusterers(catalog, vectors, cfg.clusterers)
    if not cluster_report.empty:
        cluster_report.to_csv(cfg.cluster_report_path, index=False)
        log.info("Wrote %s", cfg.cluster_report_path)
    else:  # no clusterers this run: a report from an earlier run would describe other columns
        cfg.cluster_report_path.unlink(missing_ok=True)

    lance_version = store.write_lancedb(
        catalog, vectors, cfg.lancedb_dir, LANCE_COLUMNS, table_name=cfg.table_name
    )
    version = store.library_version(cfg.library_tag, lance_version)
    store.export_parquet(catalog, cfg.patterns_path, version)

    circuit = str(similarity.parse_circuit(cfg.dedupe_circuit))
    counts, per_source, per_family = summarize(catalog, pairs, cat_report)
    summary_md = format_summary(cfg, circuit, version, counts, per_source, per_family, cluster_report)
    cfg.summary_md_path.write_text(summary_md, encoding="utf-8")
    cfg.summary_json_path.write_text(
        json.dumps(
            {
                "patterns_path": str(cfg.patterns_path),
                "library_version": version,
                "lance_version": lance_version,
                "embedding_model": cfg.embedding_model,
                "dedupe": {
                    "circuit": circuit,
                    "threshold": cfg.dedupe_threshold,
                    "related_threshold": cfg.related_threshold,
                    "candidate_floor": cfg.candidate_floor,
                    "grouping": "leiden + medoid",
                    "leiden_resolution": cfg.leiden_resolution,
                    "reranker_model": cfg.reranker_model,
                    "nli_model": cfg.nli_model,
                },
                "categorize": {
                    "level": "v3 Category",
                    "knn_k": cfg.knn_k,
                    "min_confidence": cfg.min_confidence,
                    "exclude_related": cfg.exclude_related,
                },
                "clusterers": cfg.clusterers,
                "counts": counts,
                "per_source": per_source.to_dict("records"),
                "per_family": per_family.to_dict("records"),
                "clusters": cluster_report.to_dict("records"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return CatalogResult(
        cfg.patterns_path, version, lance_version, counts, per_source, summary_md
    )


# --------------------------------------------------------------------------- summary


def _pct(part: float, whole: float) -> float:
    return round(100 * part / whole, 1) if whole else 0.0


def summarize(
    catalog: pd.DataFrame, pairs: pd.DataFrame, cat_report: pd.DataFrame
) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
    """Headline counts, a per-source and a per-family breakdown."""
    total = len(catalog)
    is_dup = catalog["duplicate_of"].notna()
    review = catalog["review_reason"] != ""
    ref = catalog["placed_by"] == categorize.V3_LABEL
    knn = catalog["placed_by"] == categorize.KNN
    agrees = catalog["agrees"].fillna(False).astype(bool)
    confident = ~catalog["review_reason"].str.contains(categorize.LOW_CONFIDENCE)
    dup_pairs = pairs["decision"] == similarity.DUP
    counts = {
        "total": total,
        "unique": int((~is_dup).sum()),
        "duplicate_rows": int(is_dup.sum()),
        "duplicate_groups": int(catalog["dup_group"].nunique(dropna=True)),
        "dup_pairs": int(dup_pairs.sum()),
        "related_dup_pairs": int((dup_pairs & (pairs["relation"] != similarity.UNRELATED)).sum()),
        "v3_checked": int(ref.sum()),
        "loo_agreement_pct": _pct((ref & agrees).sum(), ref.sum()),
        "confident_rows": int((ref & confident).sum()),
        "confident_agreement_pct": _pct((ref & confident & agrees).sum(), (ref & confident).sum()),
        "knn_rows": int(knn.sum()),
        "auto_placed": int((~review).sum()),
        "auto_placed_pct": _pct((~review).sum(), total),
        "needs_review": int(review.sum()),
        "median_confidence": round(float(catalog["category_confidence"].median()), 4),
    }
    per_source = (
        catalog.assign(_dup=is_dup, _review=review)
        .groupby("source", sort=False)
        .agg(rows=("uid", "size"), duplicates=("_dup", "sum"), needs_review=("_review", "sum"))
        .reset_index()
    )
    if cat_report.empty:
        per_family = pd.DataFrame(columns=["family", "categories", "patterns", "agreement", "auto_placed"])
    else:
        w = cat_report.assign(
            _agree=cat_report["agreement"] * cat_report["patterns"],
            _auto=cat_report["auto_placed"] * cat_report["patterns"],
        )
        per_family = (
            w.groupby("family", sort=True)
            .agg(
                categories=("category", "size"),
                patterns=("patterns", "sum"),
                _agree=("_agree", "sum"),
                _auto=("_auto", "sum"),
            )
            .reset_index()
        )
        per_family["agreement"] = (per_family["_agree"] / per_family["patterns"]).round(3)
        per_family["auto_placed"] = (per_family["_auto"] / per_family["patterns"]).round(3)
        per_family = per_family.drop(columns=["_agree", "_auto"])
    return counts, per_source, per_family


def format_summary(
    cfg: CatalogConfig,
    circuit: str,
    version: str,
    counts: dict[str, Any],
    per_source: pd.DataFrame,
    per_family: pd.DataFrame,
    cluster_report: pd.DataFrame,
) -> str:
    """Markdown summary, ready to paste into the progress email."""
    c = counts
    lines = [
        f"# Pattern catalog — {date.today().isoformat()}",
        "",
        f"- Output: `{cfg.patterns_path}`",
        f"- Library version: `{version}`",
        f"- Embedding model: `{cfg.embedding_model}`",
        f"- Dedupe circuit: `{circuit}` · threshold {cfg.dedupe_threshold:.2f}, "
        f"related (parent/child, sibling) {cfg.related_threshold:.2f} · Leiden + medoid "
        f"(resolution {cfg.leiden_resolution:g})",
        f"- Category: v3 Category, k={cfg.knn_k}, min confidence {cfg.min_confidence:.2f}, "
        f"leave-one-out{' excluding relatives' if cfg.exclude_related else ''}",
        "",
        "| Metric | Value |",
        "|---|---:|",
        f"| Total rows | {c['total']:,} |",
        f"| Unique patterns | {c['unique']:,} |",
        f"| Duplicate groups | {c['duplicate_groups']:,} |",
        f"| Rows marked duplicate | {c['duplicate_rows']:,} |",
        f"| Duplicate pairs (of which parent/child or sibling) | {c['dup_pairs']:,} ({c['related_dup_pairs']:,}) |",
        f"| kNN agrees with v3 label (leave-one-out) | {c['loo_agreement_pct']}% of {c['v3_checked']:,} |",
        f"| … among rows over the confidence cut | {c['confident_agreement_pct']}% of {c['confident_rows']:,} |",
        f"| Auto-placed (confident and, for v3, agreeing) | {c['auto_placed_pct']}% ({c['auto_placed']:,} / {c['total']:,}) |",
        f"| Needs review | {c['needs_review']:,} |",
        f"| Median confidence | {c['median_confidence']:.3f} |",
        "",
        "| Source | Rows | Duplicates | Needs review |",
        "|---|---:|---:|---:|",
    ]
    for r in per_source.itertuples():
        lines.append(f"| {r.source} | {r.rows:,} | {int(r.duplicates):,} | {int(r.needs_review):,} |")
    if not per_family.empty:
        lines += [
            "",
            "| Family | Categories | Patterns | kNN agreement | Auto-placed |",
            "|---|---:|---:|---:|---:|",
        ]
        for r in per_family.itertuples():
            lines.append(
                f"| {r.family} | {r.categories} | {r.patterns:,} | {100 * r.agreement:.1f}% | {100 * r.auto_placed:.1f}% |"
            )
    if not cluster_report.empty:
        lines += [
            "",
            "| Clusterer | Clusters | Noise | ARI / NMI vs Category | ARI / NMI vs Family |",
            "|---|---:|---:|---:|---:|",
        ]
        for r in cluster_report.itertuples():
            lines.append(
                f"| {r.clusterer} | {r.clusters} | {100 * r.noise_share:.1f}% | "
                f"{r.ari_vs_category:.3f} / {r.nmi_vs_category:.3f} | {r.ari_vs_family:.3f} / {r.nmi_vs_family:.3f} |"
            )
    return "\n".join(lines) + "\n"


def config_summary(cfg: CatalogConfig) -> dict[str, Any]:
    data = asdict(cfg)
    return {k: str(v) if isinstance(v, Path) else v for k, v in data.items()}
