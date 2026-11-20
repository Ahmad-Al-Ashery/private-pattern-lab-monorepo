#!/usr/bin/env bash
# Full benchmark: cache -> AML (txn) -> Mule (account) -> Seq (sequence baselines).
# Run from anywhere; everything is written under benchmark/.
set -euo pipefail
cd "$(dirname "$0")"
# Settings: env/benchmark.env at the repo root (copy env/benchmark.env.example).
ENV_FILE="${ENV_FILE:-../../env/benchmark.env}"
if [[ -f "$ENV_FILE" ]]; then set -a; source "$ENV_FILE"; set +a; fi
mkdir -p logs
[ -f cache/events/ptr.npy ] || python -m common.prepare 2>&1 | tee logs/prepare.log
python -m AML.run  "$@" 2>&1 | tee logs/aml.log
python -m Mule.run 2>&1 | tee logs/mule.log
python -m Seq.run  --task aml,mule 2>&1 | tee logs/seq.log
python -m ATO.run  2>&1 | tee logs/ato.log                    # add --no-reorder for original timestamps
python -m Seq.run  --task ato 2>&1 | tee logs/seq_ato.log
echo "summaries: AML/results/summary.md Mule/results/summary.md ATO/results/reorder/summary.md Seq/results/summary_*.md"
