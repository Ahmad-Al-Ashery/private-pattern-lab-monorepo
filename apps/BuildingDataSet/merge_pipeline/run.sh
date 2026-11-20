#!/usr/bin/env bash
# Build the merged AML dataset (AMLNet + PhantomLedger) into ../OUTPUT.
# PhantomLedger's Postgres must be running first (PhantomLedger/run.sh).
#
#   ./run.sh              run every step
#   ./run.sh merge        run from the merge step onward
#
# Environment overrides: AMLNET_CSV, PL_PG_URI, PL_CHUNK_ROWS, PIPELINE_DATA, PIPELINE_OUTPUT.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

steps=(
  amlnet_prepare
  phantomledger_extract
  phantomledger_label
  resolve_ips
  merge
  checks
  profile_typologies
)

start=${1:-${steps[0]}}
if [[ ! " ${steps[*]} " =~ " ${start} " ]]; then
  echo "unknown step '${start}'; steps: ${steps[*]}" >&2
  exit 1
fi

running=false
for step in "${steps[@]}"; do
  [[ "${step}" == "${start}" ]] && running=true
  "${running}" || continue
  echo "=== ${step}"
  python3 -m "steps.${step}"
done
