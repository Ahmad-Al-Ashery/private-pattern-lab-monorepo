# pattern_catalog

Builds the fraud-pattern library. By default it uses one source, the v3 catalogue
(`RaptorX Fraud Pattern Catalogue v3 (20 Nov 2026).xlsx`, 1,637 patterns). Pass `--all`
to merge in the other 11 files as well. It produces:

- `output/patterns.parquet`: one row per source pattern, with duplicate group, category and confidence
- a LanceDB table `patterns` (with vectors) in `output/lancedb/`
- `taxonomy/pattern_categories.yaml`: the frozen category list (version 3)

This app is only the entry point, [`main.py`](main.py). All the logic is in the
`patternlab-pattern-index` package ([`packages/pattern_index`](../../packages/pattern_index)).

## Setup

```bash
cd apps/pattern_catalog
uv sync
```

Put the settings in `env/pattern_catalog.env` at the repo root. Use
[`env/pattern_catalog.env.example`](../../env/pattern_catalog.env.example) as the template.

| Variable | Default | Used for |
|---|---|---|
| `GOOGLE_SERVICE_ACCOUNT_B64` | none | Downloading the two Google Sheets (only when they're missing) |
| `EMBEDDING_MODEL` | **required** | Pinned embedding model, e.g. `BAAI/bge-small-en-v1.5`. The package has no default. |
| `EMBEDDING_DEVICE` | auto | `cpu` / `cuda` / `mps` (also used by the cross-encoder / NLI gates) |
| `DEDUPE_CIRCUIT` | `baseline` | Which similarity gates decide a duplicate (see [Dedupe circuit](#dedupe-circuit)) |
| `DEDUPE_THRESHOLD` | `0.90` | Cosine gate threshold for ordinary pairs |
| `DEDUPE_RELATED_THRESHOLD` | `0.95` | Cosine gate threshold for v3 parent/child and sibling pairs |
| `DEDUPE_CANDIDATE_FLOOR` | `0.80` | Loosest cosine for a candidate pair (also the floor of `dedupe_log.csv`) |
| `DEDUPE_LEIDEN_RESOLUTION` | `1.0` | Leiden grouping; higher = smaller duplicate groups |
| `RERANKER_MODEL` | `BAAI/bge-reranker-base` | Model of the `cross_encoder` gate |
| `NLI_MODEL` | `cross-encoder/nli-deberta-v3-base` | Model of the `nli` gate |
| `CATEGORY_KNN_K` | `5` | Number of nearest v3 rows that vote on a category |
| `CATEGORY_MIN_CONFIDENCE` | `0.6` | Rows below this confidence go to the review queue |
| `CATEGORY_EXCLUDE_RELATED` | `true` | Keep a v3 row's parent/children/siblings/duplicates out of its own vote |
| `CLUSTERERS` | `none` | Unlabeled clustering: `none`, `all`, or a list (see [Clustering](#unlabeled-clustering)) |
| `LIBRARY_TAG` | `v0.1` | Prefix of `library_version` |

Command-line flags override the env file, and the env file overrides the package defaults.
`EMBEDDING_MODEL` is the exception: it has no package default, so the run stops with an
error if it isn't set in the env file and `--model` isn't passed.

## Run

```bash
uv run python main.py                # v3 catalogue only: fetch it if missing, then build (cosine baseline)
uv run python main.py --all          # all 12 source files
```

| Command | What it does | Writes |
|---|---|---|
| `run` (default) | Steps 1–6 | everything below |
| `compare` | Runs several dedupe circuits side by side | `dedupe_compare.csv`, `dedupe_compare_pairs.csv` |
| `fetch` | Downloads missing inputs only | `input/*` |
| `load` | Steps 1–2: load, merge, validate | `merged_raw.parquet` |
| `embed` | Steps 1–3 | `embeddings.parquet` |
| `sample-pairs` | Samples ~30 pairs per score band (unrelated and related pairs) for hand labelling | `dedupe_samples.csv` |
| `tune` | Reads the labelled pairs and suggests a threshold (`--relation related` for the related one) | (prints only) |
| `taxonomy` | Freezes the v3 families and categories | `taxonomy/pattern_categories.yaml` |

`uv run python main.py --list-gates` prints every gate, preset and clusterer with its parameters.

Every command except `tune` fetches missing inputs first. Pass `--skip-fetch`
to work offline, or `--force-fetch` to download everything again.

## Dedupe circuit

Each similarity method is a **gate**. Gates are wired like a circuit:

- `a & b` (or `a and b`): **series**. The pair must pass both. `b` only scores the pairs `a` let through, so put cheap gates first.
- `a | b` (or `a or b`): **parallel**. The pair must pass either. `b` only scores the pairs `a` rejected.
- Parentheses group gates, and `name(param=value)` sets a parameter.

| Gate | Scores | Passes when | Column in `dedupe_log.csv` |
|---|---|---|---|
| `cosine(t, t_related)` | embedding cosine (**baseline**) | `≥ t` (`DEDUPE_THRESHOLD`), or `≥ t_related` (`DEDUPE_RELATED_THRESHOLD`) for v3 parent/child and siblings | `cosine` |
| `mutual_knn(k=10)` | rank of each row in the other's neighbour list | both rows are in each other's top-k | `mutual_knn` (the worse rank) |
| `cross_encoder(model, t=0.5)` | cross-encoder / reranker reading both texts (mean of both orders) | `≥ t` | `cross_encoder` |
| `nli(model, t=0.5)` | NLI entailment A ⇒ B and B ⇒ A | both `≥ t` | `nli_ab`, `nli_ba` |

Presets: `baseline` = `cosine`, `all` = `cosine & mutual_knn & cross_encoder & nli`.

```bash
uv run python main.py run --dedupe baseline
uv run python main.py run --dedupe all
uv run python main.py run --dedupe "cosine & mutual_knn(k=10) & (cross_encoder | nli)"
uv run python main.py run --dedupe "cosine(t=0.85) & cross_encoder(model='cross-encoder/stsb-roberta-large', t=0.7)"
```

The same works in Python:

```python
from patternlab.pattern_index.similarity import Cosine, MutualKNN, CrossEncoder, NLI
circuit = Cosine() & MutualKNN(k=10) & (CrossEncoder() | NLI(t=0.6))
```

How a run works:

1. **Candidates.** Every pair with cosine ≥ the candidate floor (0.80, or lower if a
   `cosine(t=…)` in the circuit asks for it) is a candidate, whatever gates the circuit
   uses. This is the loose first filter.
2. **Circuit.** The gates judge the candidates. A gate that never saw a pair leaves its
   column empty in `dedupe_log.csv`, so the log shows why each pair passed or failed.
3. **Groups.** Duplicate pairs form a graph (edge weight = cosine). **Leiden** splits it
   into groups, so a weak chain A~B~C~D is no longer one group just because it's connected.
   The **medoid** of each group (the row with the highest summed cosine to the rest) is the
   canonical row. Ties go to source priority. The others get `duplicate_of`.

**v3 parent/child and siblings** (same `Parent ID`) are no longer skipped. They go through
the same circuit, and the cosine gate holds them to `DEDUPE_RELATED_THRESHOLD`. The
`relation` column of the log (`parent_child` / `sibling` / blank) says which pairs these are.

Cross-encoder and NLI scores are cached in `output/pair_cache/` by text hash and model, so
re-runs and `compare` only score pairs they haven't seen. The first use downloads the model.

### Compare circuits

```bash
uv run python main.py compare --device cuda          # baseline, cosine & each gate, all
uv run python main.py compare --dedupe baseline "cosine & mutual_knn" "cosine & (cross_encoder | nli)"
uv run python main.py compare --dedupe "baseline; cosine & nli(t=0.3)"   # ';' also separates
```

`dedupe_compare.csv` has one row per circuit: dup pairs (and how many are parent/child or
sibling), groups, rows marked duplicate, Jaccard overlap with the first circuit, and pairs found
only here or only in the first. If `dedupe_samples.csv` has hand labels, it also has
precision / recall / F1. `dedupe_compare_pairs.csv` lists every candidate pair with all its
scores and a `pass[<circuit>]` column per circuit, so you can read the disagreements.

### Tuning the thresholds

```bash
uv run python main.py sample-pairs     # -> output/dedupe_samples.csv
# fill the `label` column: dup / not_dup (yes/no, 1/0 also work; blanks are skipped)
uv run python main.py tune                     # unrelated pairs -> DEDUPE_THRESHOLD
uv run python main.py tune --relation related  # parent/child + siblings -> DEDUPE_RELATED_THRESHOLD
```

`sample-pairs` samples unrelated pairs in the bands 0.80–0.85–0.90–0.95, and related pairs in
0.90–0.95–0.975–1.00. It refuses to overwrite an existing `dedupe_samples.csv`, so labels
you've already entered are safe. A labelled file without a `relation` column counts as
unrelated pairs. The same labels feed the precision/recall columns of `compare`.

## Category placement

The classifier places patterns into the v3 **Category** (108 values under 15 families).
`taxonomy` writes this list to `taxonomy/pattern_categories.yaml`.

- **Every row is voted on.** Its k nearest v3 rows vote, and
  `confidence = vote share × mean similarity of the winning voters`.
- **v3 rows use leave-one-out.** The row itself never votes. With `CATEGORY_EXCLUDE_RELATED`
  (the default), neither do its parent, children, siblings or duplicates, because they almost
  always share its label. A v3 row keeps its own label as `category`. The vote is a check:
  `suggested_category`, `category_confidence` and `agrees` tell you whether embeddings alone
  would have placed it correctly.
- **Other sources** (`--all`) get the winning category when confident, or `needs_review` when not.
- **The review queue** (`review_queue.csv`) holds every row whose confidence is below the cut
  (`low_confidence`) or whose vote disagrees with its v3 label (`disagrees_with_label`).
- **`category_report.csv`** gives each category's size, leave-one-out agreement, mean confidence
  and share auto-placed. About half of the 108 categories have fewer than 5 patterns, so those
  categories rarely win a vote. Expect them in the review queue.

## Unlabeled clustering

`--cluster` (or `CLUSTERERS`) also clusters every text **without labels**. No family,
category, parent or source is used. Each clusterer adds a `cluster_<name>` column
(`-1` = noise) to `patterns.parquet` and LanceDB.

| Clusterer | What it does |
|---|---|
| `umap_hdbscan(n_components=10, n_neighbors=15, min_cluster_size=5, min_samples=None, seed=42)` | UMAP (cosine) to ~10 dims, then HDBSCAN |
| `agglomerative(distance_threshold=0.25)` | Agglomerative clustering, average linkage, cut at a cosine distance |

```bash
uv run python main.py run --cluster all
uv run python main.py run --cluster "umap_hdbscan(min_cluster_size=8), agglomerative(distance_threshold=0.3)"
```

`cluster_report.csv` gives the cluster count, noise share and sizes. Only as an after-the-fact
check, it also gives ARI / NMI against the v3 Category and Family.

## Useful flags

```text
--all                        use all 12 source files (default: v3 catalogue only)
--input-dir / --output-dir   default: ./input and ./output
--env-file                   default: <repo>/env/pattern_catalog.env
--taxonomy-path              default: ./taxonomy/pattern_categories.yaml
--model M  --re-embed        change model (refused while the cache holds another model, unless --re-embed)
--batch-size N  --device D
--dedupe CIRCUIT [...]       one circuit for run, several for compare
--threshold T                cosine gate t
--related-threshold T        cosine gate t for parent/child + sibling pairs
--candidate-floor F          loosest candidate cosine (alias: --log-floor)
--leiden-resolution R
--reranker-model M --nli-model M --pair-batch-size N
--samples-per-band N --seed S
--labels CSV --min-precision P --relation unrelated|related   inputs to `tune`
--k N --min-confidence C --include-related                    category settings
--cluster SPEC               none / all / "umap_hdbscan, agglomerative(distance_threshold=0.3)"
--library-tag v0.1
--list-gates                 print gates, presets and clusterers, then exit
-v                           debug logging
```

Blank arguments (`""` or `--option=` with no value) are ignored. A blank value
falls back to the env file, then to the package default.

### VS Code

[`.vscode/launch.json`](../../.vscode/launch.json), group **8. pattern_catalog**:

- **fetch / load / embed / sample-pairs / tune (unrelated, related) / taxonomy / list gates**: one step each.
- **run**: `baseline (cosine)`, `all gates`, `custom circuit (prompt)`, `baseline + clustering (all)`,
  and `custom circuit + clusterers (prompt)`.
- **compare**: `baseline vs each gate vs all`, and `custom circuits (prompt, ';'-separated)`.
- **custom (prompt every arg)** asks for every option, prefilled with its default. A cleared
  prompt means "use the env file".
- **pytest (pattern_index)** runs the package tests.

Everything after `fetch` uses `--skip-fetch --device cuda`. All configs use the app's own venv
(`apps/pattern_catalog/.venv`, created by `uv sync`).

## Pipeline

1. **Load.** Only `v3` by default; every source below with `--all`. Each loader returns the same columns:
   `uid, source, source_id, parent_id, name, text, orig_category, family, category_label`
   (`family` and `category_label` are the v3 `Fraud family` and `Category`; blank elsewhere).
   Excel header rows are found automatically by searching the first 15 rows for the ID and name columns.

   | source | file / sheet |
   |---|---|
   | `v3` | `RaptorX Fraud Pattern Catalogue v3 (20 Nov 2026).xlsx` / All patterns |
   | `frm_family` | `FRM_Pattern_Catalogue.xlsx` / Library Families (37) |
   | `frm_rule` | `FRM_Pattern_Catalogue.xlsx` / Live Rules (18) |
   | `graph` | 8 × `*_schema.json` |
   | `seed` | `initial_patterns.json` |
   | `scenario` | `FRAUD_SCENARIOS.md` (rows starting `\| F0`, except in section 11, which re-lists the ids as status tables) |
   | `extensive` | `RaptorX_Extensive_Fraud_Pattern_Catalogue.xlsx` / Pattern Catalogue |

2. **Merge and validate.** Checks that `uid` is unique and that no `text` is empty.
   All failures are reported together. Saves `merged_raw.parquet`.
3. **Embed.** Unit-length vectors, cached in `embeddings.parquet`. Only new or changed texts are embedded.
4. **Dedupe.** Candidates, then the circuit, then Leiden groups and medoids (see [Dedupe circuit](#dedupe-circuit)).
5. **Category.** A leave-one-out kNN vote into the v3 Category, plus the review queue (see [Category placement](#category-placement)).
   Optional unlabeled clustering.
6. **Store.**
   - Writes the LanceDB table `patterns` (a new version on each run).
   - Exports `patterns.parquet` with
     `uid, source, source_id, parent_id, name, text, orig_category, category_label, category, category_confidence, suggested_category, placed_by, agrees, review_reason, duplicate_of, dup_group, library_version`
     plus any `cluster_*` columns.
   - `library_version` looks like `v0.1-2026-12-02 (lance v1)`.

## Outputs (`output/`)

| File | Contents |
|---|---|
| `patterns.parquet` | The hand-off table (no vectors) |
| `lancedb/` | LanceDB table `patterns`, all columns + `vector` |
| `summary.md` / `summary.json` | Counts: unique, duplicate groups, kNN agreement, % auto-placed, needs-review, per family, clusters |
| `merged_raw.parquet` | Checkpoint after Step 2 |
| `embeddings.parquet` | Embedding cache |
| `pair_cache/` | Cross-encoder / NLI scores by text hash and model |
| `dedupe_log.csv` | `uid_a, uid_b, relation, cosine, <gate scores>, decision` for every candidate pair |
| `dedupe_compare.csv` / `dedupe_compare_pairs.csv` | Output of `compare` |
| `dedupe_samples.csv` | Pairs to label by hand |
| `review_queue.csv` | Rows below the confidence cut, or disagreeing with their v3 label |
| `category_report.csv` | Per category: size, kNN agreement, confidence, auto-placed share |
| `cluster_report.csv` | Per clusterer: clusters, noise, ARI / NMI vs Category and Family |

## Troubleshooting

- **Missing columns / sheet not found:** the error lists the columns or sheets that
  actually exist. Fix the name in `packages/pattern_index/.../loaders.py`.
- **Embedding model changed:** pass `--re-embed`, or set `EMBEDDING_MODEL` back.
- **Unknown gate / bad circuit:** the error lists the known gates and presets. Circuits are
  parsed, never evaluated, so only names, literal arguments, `&`, `|` and parentheses are allowed.
