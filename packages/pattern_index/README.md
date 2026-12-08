# patternlab-pattern-index

Shared logic for loading fraud-pattern sources, embedding them, deduplicating,
placing them into categories, clustering them, and storing the result in LanceDB.
Apps (for example `apps/pattern_catalog`) only build a config and call it.

```python
from patternlab.pattern_index import pipeline

# embedding_model has no default: set EMBEDDING_MODEL or pass it here.
cfg = pipeline.CatalogConfig.from_env(
    "input", "output",
    dedupe_circuit="cosine & mutual_knn(k=10) & (cross_encoder | nli)",
    clusterers="all",
)
result = pipeline.build_catalog(cfg)
print(result.patterns_path, result.library_version, result.counts)

pipeline.compare_stage(cfg, ["baseline", "cosine & cross_encoder", "all"])
```

## Similarity circuit

Dedupe methods are **gates** that combine like a circuit: `&` is series (every gate must
pass) and `|` is parallel (any gate may pass). The baseline is `cosine`.

```python
from patternlab.pattern_index.similarity import (
    Cosine, MutualKNN, CrossEncoder, NLI, PairContext, parse_circuit, run_circuit,
)

circuit = Cosine() & MutualKNN(k=10) & (CrossEncoder() | NLI())
circuit = parse_circuit("cosine & mutual_knn(k=10) & (cross_encoder | nli)")  # same thing
ctx = PairContext.build(df, vectors, floor=0.80, defaults={
    "threshold": 0.90, "related_threshold": 0.95,
    "reranker_model": "BAAI/bge-reranker-base", "nli_model": "cross-encoder/nli-deberta-v3-base",
})
pairs = run_circuit(circuit, ctx)   # uid_a, uid_b, relation, cosine, <scores>, decision
```

To add a gate, write a frozen dataclass that subclasses `Gate`, decorate it with
`@register("name")`, set its `columns`, and implement `score()` (the raw scores) and
`passes()` (the thresholds). The parser, `--list-gates`, the dedupe log and `compare`
then pick it up. If the scores depend on a parameter (such as a model), list that
parameter in `score_fields`. Scores are memoised by it, and model scores are also cached
on disk by text hash.

## Modules

| Module | Purpose |
|---|---|
| `sources` | Source definitions (2 sheets, 10 GitHub files), `fetch_sources()` |
| `loaders` | One loader per source → common columns, `load_all()` |
| `text` | Cell cleaning, HTML/markdown stripping, `build_text()` |
| `validate` | Step 2 checks (unique uid, non-empty text) |
| `embeddings` | Unit-vector embeddings with an incremental parquet cache |
| `similarity` | Gates (`cosine`, `mutual_knn`, `cross_encoder`, `nli`), `&` / `\|` circuits, a safe string parser, the pair-score cache, Leiden groups, medoids, v3 parent/child/sibling relations |
| `dedupe` | Duplicate groups from a circuit's pairs (Leiden + medoid), band sampling, threshold tuning |
| `categorize` | Leave-one-out kNN vote into the v3 Category, review queue, per-category report |
| `cluster` | Unlabeled clustering: `umap_hdbscan`, `agglomerative` (pluggable via `@register_clusterer`) |
| `store` | LanceDB table and `patterns.parquet` export, `library_version` |
| `pipeline` | `CatalogConfig`, stage functions, summary |
| `gsheet_downloader`, `github_file_downloader` | Low-level downloaders |

Extras: `[fetch]` (Google auth, for the sheets), `[embed]` (sentence-transformers),
`[rerank]` (cross-encoder and NLI gates) and `[cluster]` (umap-learn + scikit-learn).
igraph + leidenalg (Leiden grouping) are core dependencies. Heavy imports happen
inside the gate or clusterer that needs them.

Tests: `packages/pattern_index/tests` (run with the app venv:
`apps/pattern_catalog/.venv/bin/python -m pytest packages/pattern_index/tests`).
