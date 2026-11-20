#!/usr/bin/env bash
# Graph-token LLM pipeline: preprocessing (the patternlab-ato-gnn package, outputs in data/)
# -> instruction JSONL export / validation -> one GTokenLLM per CV fold -> out-of-fold evaluation + GTEval.
#
# Knobs (environment variables):
#   REORDER=1          rewrite ATO timestamps (70% mid/end, 30% dormant) before building graphs (0 = original)
#   MAX_ROWS=0         use only the first N logins of the store (0 = all)
#   N_ROWS=2000000     random logins to sample (paper: 2M)
#   FOLDS=5            grouped, stratified CV folds
#   TRAIN_FOLDS=""     folds to train / evaluate, e.g. "0" for a quick single-fold run (empty = all)
#   SKIP_PREPROCESS=0  reuse data/ as it is
#   FORCE_INGEST=0     rebuild data/store even if it exists
#   WORKERS=8
#
# Examples:
#   ./run.sh
#   TRAIN_FOLDS=0 ./run.sh
#   SKIP_PREPROCESS=1 ./run.sh -- --set training.epochs=3      # extra args go to train.py and evaluate.py
set -euo pipefail
# Secrets: env/training.env at the repo root (copy env/training.env.example).
export PATTERNLAB_ENV_FILE="${PATTERNLAB_ENV_FILE:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../../../env/training.env}"
if [[ -f "$PATTERNLAB_ENV_FILE" ]]; then set -a; source "$PATTERNLAB_ENV_FILE"; set +a; fi

cd "$(dirname "$(readlink -f "$0")")"

PYTHON="${PYTHON:-python3}"
REORDER="${REORDER:-1}"
MAX_ROWS="${MAX_ROWS:-0}"
N_ROWS="${N_ROWS:-2000000}"
FOLDS="${FOLDS:-5}"
TRAIN_FOLDS="${TRAIN_FOLDS:-}"
SKIP_PREPROCESS="${SKIP_PREPROCESS:-0}"
FORCE_INGEST="${FORCE_INGEST:-0}"
WORKERS="${WORKERS:-8}"
CSV="${CSV:-${ATO_CSV:-../../BuildingDataSet/OUTPUT/rba-dataset.csv}}"
SEED=42
[[ "${1:-}" == "--" ]] && shift
EXTRA=("$@")

export PYTHONUNBUFFERED=1 TOKENIZERS_PARALLELISM=false

step() { echo; echo "==================== $* ===================="; }

if [[ "$SKIP_PREPROCESS" != 1 ]]; then
    if [[ "$FORCE_INGEST" == 1 || ! -f data/store/store.parquet ]]; then
        step "1 Ingest CSV -> data/store"
        "$PYTHON" -m patternlab.ato.gnn.stages.ingest --csv "$CSV" --out data/store --n-rows 0
    else
        step "1 Ingest: data/store exists, skipping (FORCE_INGEST=1 to rebuild)"
    fi

    step "2 RBA sample (successful logins) + grouped stratified CV folds"
    "$PYTHON" -m patternlab.ato.gnn.stages.sample --store data/store --out data/sample \
        --max-rows "$MAX_ROWS" --n-rows "$N_ROWS" --targets success --folds "$FOLDS" \
        --val-size 0.1 --split-by user --seed "$SEED"

    CONTEXT_FLAGS=()
    if [[ "$REORDER" == 1 ]]; then
        step "3 Reorder ATO timestamps (70% mid/end, 30% dormant)"
        "$PYTHON" -m patternlab.ato.gnn.stages.reorder --store data/store --out data/reorder \
            --max-rows "$MAX_ROWS" --mid-end-fraction 0.7 --middle-start 0.34 \
            --end-gap-hours 1 72 --dormant-gap-days 1 30 --seed "$SEED"
        CONTEXT_FLAGS+=(--reorder --overrides data/reorder/overrides.parquet)
    else
        step "3 Reorder: skipped (original timestamps)"
    fi

    step "4 Graph context + per-login features -> data/context"
    "$PYTHON" -m patternlab.ato.gnn.stages.context --store data/store --sample data/sample --out data/context \
        "${CONTEXT_FLAGS[@]}" \
        --window-days 14 --own-window-days 90 --global-window-days 30 --link-types ip ua \
        --max-history 64 --max-link-per-entity 8 --max-neighbor-accounts 16 --max-neighbor-history 8 \
        --max-nodes 256 --chunk-size 50000

    step "5 Inspect one ATO graph"
    "$PYTHON" -m patternlab.ato.gnn.stages.inspect_graph --context data/context --out data/inspect \
        --pick positive --require-neighbors --plot \
        || echo "inspect skipped (no matching graph or plotting libs missing)"
fi

step "6 Export + validate the instruction JSONL (fold 0 sample, for review)"
"$PYTHON" -m tools.split_jsonl --folds 0 --negatives 2000 --instructions all
"$PYTHON" -m tools.validate_jsonl data/jsonl

FOLD_ARGS=()
[[ -n "$TRAIN_FOLDS" ]] && FOLD_ARGS=(--folds $TRAIN_FOLDS)

step "7 Train the graph-token LLM (one per fold)"
"$PYTHON" train.py "${FOLD_ARGS[@]}" --set "training.num_workers=$WORKERS" "${EXTRA[@]}"

step "8 Evaluate: out-of-fold metrics + GTEval"
"$PYTHON" evaluate.py "${FOLD_ARGS[@]}" --set "training.num_workers=$WORKERS" "${EXTRA[@]}"

step "done: metrics in models/metrics.json"
