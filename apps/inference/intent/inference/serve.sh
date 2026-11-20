#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-${ROOT}/../../../env/inference.env}"
if [[ -z "${LLAMA_MODEL:-}" && -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

# llama installation
LLAMA_BIN="${LLAMA_BIN:-llama}"

if ! command -v "$LLAMA_BIN" >/dev/null 2>&1; then
  echo "llama not found; installing..."
  curl -LsSf https://llama.app/install.sh | sh
  hash -r
fi

command -v "$LLAMA_BIN" >/dev/null 2>&1 || {
  echo "llama installation failed or it is not in PATH" >&2
  exit 127
}

export PYTHONPATH="${ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-}"
export LLAMA_PID_FILE="${LLAMA_PID_FILE:-/tmp/inference-llama.pid}"
export LLAMA_LOG_FILE="${LLAMA_LOG_FILE:-/tmp/inference-llama.log}"

cd "$ROOT"

if [[ -n "${LLAMA_MODEL:-}" && "${LLAMA_MODEL}" != /* ]]; then
  LLAMA_MODEL="$ROOT/$LLAMA_MODEL"
fi
if [[ -n "${LLAMA_LORA:-}" && "${LLAMA_LORA}" != /* ]]; then
  LLAMA_LORA="$ROOT/$LLAMA_LORA"
fi
if [[ -n "${MULE_LORA:-}" && "${MULE_LORA}" != /* ]]; then
  MULE_LORA="$(cd "$ROOT/.." && pwd)/$MULE_LORA"
fi

if [[ -z "${LLAMA_MODEL:-}" ]]; then
  echo "LLAMA_MODEL must be a GGUF file path" >&2
  exit 1
fi
if [[ ! -f "$LLAMA_MODEL" || "${LLAMA_MODEL##*.}" != "gguf" ]]; then
  echo "LLAMA_MODEL must be a .gguf file, got ${LLAMA_MODEL}" >&2
  exit 1
fi
require_gguf() {
  local name="$1"
  local path="$2"
  if [[ -z "$path" ]]; then
    return 0
  fi
  if [[ -d "$path" ]]; then
    echo "${name} is a directory (PEFT checkpoint). Convert it with llama.cpp/convert_lora_to_gguf.py and set ${name} to the .gguf adapter." >&2
    exit 1
  fi
  if [[ ! -f "$path" || "${path##*.}" != "gguf" ]]; then
    echo "${name} must be a .gguf file, got ${path}" >&2
    exit 1
  fi
}

require_gguf LLAMA_LORA "${LLAMA_LORA:-}"
require_gguf MULE_LORA "${MULE_LORA:-}"

LLAMA_BIN="${LLAMA_BIN:-llama}"
LLAMA_HOST="${LLAMA_HOST:-127.0.0.1}"
LLAMA_PORT="${LLAMA_PORT:-8080}"
LLAMA_CTX="${LLAMA_CTX:-4096}"
LLAMA_THREADS="${LLAMA_THREADS:-"-1"}"

CMD=("$LLAMA_BIN" serve -m "$LLAMA_MODEL" -ngl 0 -t "$LLAMA_THREADS" -c "$LLAMA_CTX" --host "$LLAMA_HOST" --port "$LLAMA_PORT" --jinja)
if [[ -n "${LLAMA_LORA:-}" ]]; then
  CMD+=(--lora "$LLAMA_LORA")
fi
if [[ -n "${MULE_LORA:-}" ]]; then
  CMD+=(--lora "$MULE_LORA" --lora-init-without-apply)
fi

if [[ -f "$LLAMA_PID_FILE" ]]; then
  old_pid="$(cat "$LLAMA_PID_FILE" || true)"
  if [[ -n "${old_pid}" ]] && kill -0 "$old_pid" 2>/dev/null; then
    echo "llama serve already running pid ${old_pid}"
    exit 0
  fi
  rm -f "$LLAMA_PID_FILE"
fi

"${CMD[@]}" >"$LLAMA_LOG_FILE" 2>&1 &
echo $! >"$LLAMA_PID_FILE"
echo "llama serve pid $(cat "$LLAMA_PID_FILE")  log $LLAMA_LOG_FILE"
