#!/usr/bin/env bash
set -euo pipefail
# Secrets: env/training.env at the repo root (copy env/training.env.example).
export PATTERNLAB_ENV_FILE="${PATTERNLAB_ENV_FILE:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../../../../env/training.env}"
if [[ -f "$PATTERNLAB_ENV_FILE" ]]; then set -a; source "$PATTERNLAB_ENV_FILE"; set +a; fi

cd "$(dirname "$0")"
export PYTHONPATH=.

INPUT="${1:-data/amlnet_thawani_list_reasons.jsonl}"
CONFIG="${CONFIG:-configs/train.json}"
CHECKPOINT="${CHECKPOINT:-models/best}"
TEST_FILE="${TEST_FILE:-data/test.jsonl}"

if [[ ! -f "$INPUT" ]]; then
  echo "missing input JSONL: $INPUT" >&2
  exit 1
fi

echo "==> split $INPUT"
python tools/split_jsonl.py --input "$INPUT" --output-directory data

echo "==> validate splits"
python tools/validate_jsonl.py data/train.jsonl data/validation.jsonl data/test.jsonl

echo "==> train $CONFIG"
python train.py --config "$CONFIG"

echo "==> evaluate labels on $TEST_FILE"
python evaluate.py --checkpoint "$CHECKPOINT" --data "$TEST_FILE"
