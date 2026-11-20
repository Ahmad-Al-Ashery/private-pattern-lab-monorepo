#!/usr/bin/env bash
# One ATO pass: next ClickHouse login batch -> graph-token LLM on CPU -> Postgres ato_result.
# No llama.cpp: the graph tokens are embeddings, so the model runs in PyTorch.
set -euo pipefail

ATO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="$(cd "$ATO/.." && pwd)"
ENV_FILE="${ENV_FILE:-${ROOT}/../../env/inference.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-}"
export TOKENIZERS_PARALLELISM=false

abs_path() {
  local p="${1:-}"
  [[ -z "$p" ]] && return 0
  if [[ "$p" == /* ]]; then
    printf '%s\n' "$p"
  else
    printf '%s\n' "$ROOT/$p"
  fi
}

export ATO_MODEL_DIR="$(abs_path "${ATO_MODEL_DIR:-ato/inference/models/ato-graphtoken}")"
export ATO_SCHEMA="$(abs_path "${ATO_SCHEMA:-ato/inference/schema/ato.sql}")"
[[ -n "${HF_HOME:-}" ]] && export HF_HOME="$(abs_path "$HF_HOME")"

ensure_bundle() {
  [[ -f "$ATO_MODEL_DIR/metadata.json" && -f "$ATO_MODEL_DIR/context_meta.json" ]] && return 0
  ATO_HF_REPO="${ATO_HF_REPO:-${LLAMA_HF_REPO:-AhmadAlAshery/graphToken}}"
  if [[ -n "${ATO_HF_REPO:-}" ]]; then
    echo "ATO bundle not found; downloading ${ATO_HF_REPO} into ${ATO_MODEL_DIR}"
    mkdir -p "$ATO_MODEL_DIR"
    # The bundle is the folder named like ATO_MODEL_DIR inside the shared model repo.
    hf download "$ATO_HF_REPO" --include "$(basename "$ATO_MODEL_DIR")/*" \
      --local-dir "$(dirname "$ATO_MODEL_DIR")" ${HF_TOKEN:+--token "$HF_TOKEN"}
    [[ -f "$ATO_MODEL_DIR/metadata.json" && -f "$ATO_MODEL_DIR/context_meta.json" ]] && return 0
  fi
  echo "ATO bundle missing at ${ATO_MODEL_DIR} (metadata.json + context_meta.json)." >&2
  echo "Build it with ato/GraphToken/tools/export_bundle.py, or set ATO_HF_REPO." >&2
  exit 1
}
ensure_bundle

PYTHONPATH="${ATO}" python3 "$ATO/inference/pipeline.py"
