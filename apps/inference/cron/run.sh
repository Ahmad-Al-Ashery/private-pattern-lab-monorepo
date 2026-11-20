#!/usr/bin/env bash
# One cron pass: ATO on the next login batch first, then llama.cpp and the three-step batch
# (intent, mule, sequence, motif). A failed ATO step stops the run before the other layers.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INTENT="${ROOT}/intent"
# Secrets: env/inference.env at the repo root (copy env/inference.env.example).
ENV_FILE="${ENV_FILE:-${ROOT}/../../env/inference.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

export INFERENCE_SCHEMA="${INFERENCE_SCHEMA:-${ROOT}/cron/schema.sql}"
export PYTHONPATH="${INTENT}${PYTHONPATH:+:${PYTHONPATH}}"
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-}"
cd "$ROOT"

# ATO runs in its own process (PyTorch, own watermark in ato_batch) before llama.cpp takes the RAM.
export ATO_SCHEMA="${ATO_SCHEMA:-${ROOT}/cron/schema.sql}"
"${ROOT}/ato/inference/run.sh"

LLAMA_CPP_DIR="${LLAMA_CPP_DIR:-${ROOT}/llama.cpp}"
LLAMA_CPP_REPO="${LLAMA_CPP_REPO:-https://github.com/ggml-org/llama.cpp.git}"
if [[ ! -d "$LLAMA_CPP_DIR" || -z "$(ls -A "$LLAMA_CPP_DIR" 2>/dev/null || true)" ]]; then
  echo "llama.cpp not found; cloning ${LLAMA_CPP_REPO}"
  rm -rf "$LLAMA_CPP_DIR"
  git clone --depth 1 "$LLAMA_CPP_REPO" "$LLAMA_CPP_DIR"
fi
if [[ -x "$LLAMA_CPP_DIR/build/bin/llama" ]]; then
  export LLAMA_BIN="${LLAMA_BIN:-$LLAMA_CPP_DIR/build/bin/llama}"
fi

abs_path() {
  local p="${1:-}"
  [[ -z "$p" ]] && return 0
  if [[ "$p" == /* ]]; then
    printf '%s\n' "$p"
  else
    printf '%s\n' "$ROOT/$p"
  fi
}

download_hf_gguf() {
  local dest="$1"
  local name repo url token
  name="$(basename "$dest")"
  repo="${LLAMA_HF_REPO:-AhmadAlAshery/graphToken}"
  token="${HF_TOKEN:-${HUGGING_FACE_HUB_TOKEN:-}}"
  url="https://huggingface.co/${repo}/resolve/main/${name}"
  mkdir -p "$(dirname "$dest")"
  if [[ -z "$token" ]]; then
    echo "${name} not found and HF_TOKEN is empty (private repo ${repo})" >&2
    exit 1
  fi
  echo "${name} not found; downloading from ${repo}"
  if command -v curl >/dev/null 2>&1; then
    curl -L --fail --retry 3 -C - --progress-bar \
      -H "Authorization: Bearer ${token}" \
      -o "${dest}.part" "$url"
  else
    python3 - "$url" "${dest}.part" "$token" <<'PY'
import sys
import urllib.request

url, dest, token = sys.argv[1], sys.argv[2], sys.argv[3]
req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
with urllib.request.urlopen(req) as resp, open(dest, "wb") as out:
    while True:
        chunk = resp.read(1024 * 1024)
        if not chunk:
            break
        out.write(chunk)
PY
  fi
  mv "${dest}.part" "$dest"
}

ensure_gguf() {
  local dest="$1"
  [[ -z "$dest" ]] && return 0
  [[ -f "$dest" ]] && return 0
  download_hf_gguf "$dest"
}

export LLAMA_MODEL="$(abs_path "${LLAMA_MODEL:-intent/inference/models/qwen2.5-1.5b-f16.gguf}")"
export LLAMA_LORA="$(abs_path "${LLAMA_LORA:-intent/inference/models/graphToken-lora-f16.gguf}")"
export MULE_LORA="$(abs_path "${MULE_LORA:-mule/GraphToken/models/graphToken-lora-mule-f16.gguf}")"
export LLAMA_LORA_ID="${LLAMA_LORA_ID:-0}"
export MULE_LORA_ID="${MULE_LORA_ID:-1}"
ensure_gguf "$LLAMA_MODEL"
ensure_gguf "$LLAMA_LORA"
ensure_gguf "$MULE_LORA"

cleanup() {
  PYTHONPATH="${INTENT}${PYTHONPATH:+:${PYTHONPATH}}" \
    python3 -c "from inference.llama import stop_from_pidfile; stop_from_pidfile()" || true
}
trap cleanup EXIT

"${INTENT}/inference/serve.sh"
python3 "${ROOT}/cron/batch.py"
