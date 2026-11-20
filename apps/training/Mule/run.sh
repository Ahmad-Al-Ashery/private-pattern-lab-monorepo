#!/usr/bin/env bash
# Profile every customer account, undersample not_mule, then train and evaluate GraphToken.
set -euo pipefail
export PYTHONUNBUFFERED=1
# Secrets: env/training.env at the repo root (copy env/training.env.example).
export PATTERNLAB_ENV_FILE="${PATTERNLAB_ENV_FILE:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../../../env/training.env}"
if [[ -f "$PATTERNLAB_ENV_FILE" ]]; then set -a; source "$PATTERNLAB_ENV_FILE"; set +a; fi

cd "$(dirname "$0")"

UNDERSAMPLE="${UNDERSAMPLE_NOT_MULE:-2000}"
SEED="${SEED:-7}"

echo "==> ETL every account (no account cap)"
echo "    JSONL keeps every mule account and ${UNDERSAMPLE} not_mule accounts (seed ${SEED})"
python -m patternlab.mule.etl --labels data_csv/accounts_labels.parquet --transactions data_csv/transactions.parquet --undersample-not-mule "$UNDERSAMPLE" --seed "$SEED"

./GraphToken/run.sh
