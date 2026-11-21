#!/usr/bin/env bash
# Build the merged dataset in OUTPUT/:
#   1. AMLNet: download (AUD) and write the OMR copy with txn ids into INPUT/
#   2. PhantomLedger: start its Postgres and generate the 2025 mule-temporal ledger
#   3. merge_pipeline: extract, label, merge and check (an argument starts at that step)
#
#   ./run.sh                 every step
#   ./run.sh merge           steps 1-2, then merge_pipeline from its merge step onward
#   ./run.sh --ato           also download the account-takeover login dataset
#
# --ato (or ato) is not an input to the AML merge. The CSV lands in OUTPUT/;
# the zip and the rest of the archive land in OUTPUT/ato/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Settings: env/BuildingDataSet.env at the repo root (copy env/BuildingDataSet.env.example).
ENV_FILE="${ENV_FILE:-${ROOT}/../../env/BuildingDataSet.env}"
if [[ -f "${ENV_FILE}" ]]; then set -a; source "${ENV_FILE}"; set +a; fi

DOWNLOAD_ATO=0
PIPELINE_ARGS=()
for arg in "$@"; do
  case "${arg}" in
    --ato|ato)
      DOWNLOAD_ATO=1
      ;;
    *)
      PIPELINE_ARGS+=("${arg}")
      ;;
  esac
done

download_ato() {
  local output="${PIPELINE_OUTPUT:-${ROOT}/OUTPUT}"
  local bundle="${output}/ato"
  local url="https://zenodo.org/records/6782156/files/rba-dataset.zip?download=1"
  local zip="${bundle}/rba-dataset.zip"
  local extract_root="${bundle}"

  command -v curl >/dev/null || { echo "curl is required to download the ATO dataset" >&2; exit 1; }
  command -v unzip >/dev/null || { echo "unzip is required to unpack the ATO dataset" >&2; exit 1; }

  mkdir -p "${bundle}"
  echo "=== ato: downloading rba-dataset.zip (about 1.1 GB)"
  curl -fL --retry 3 --retry-delay 2 -o "${zip}.partial" "${url}"
  mv -f "${zip}.partial" "${zip}"

  echo "=== ato: unpacking"
  unzip -q -o "${zip}" -d "${bundle}"

  if [[ ! -f "${bundle}/rba-dataset.csv" ]]; then
    local dirs=()
    while IFS= read -r dir; do
      dirs+=("${dir}")
    done < <(find "${bundle}" -mindepth 1 -maxdepth 1 -type d)
    if [[ ${#dirs[@]} -eq 1 && -f "${dirs[0]}/rba-dataset.csv" ]]; then
      extract_root="${dirs[0]}"
    else
      echo "rba-dataset.csv not found in the archive" >&2
      exit 1
    fi
  fi

  mv -f "${extract_root}/rba-dataset.csv" "${output}/rba-dataset.csv"

  if [[ "${extract_root}" != "${bundle}" ]]; then
    local item name
    shopt -s dotglob nullglob
    for item in "${extract_root}"/*; do
      name="$(basename "${item}")"
      rm -rf "${bundle}/${name}"
      mv "${item}" "${bundle}/"
    done
    shopt -u dotglob nullglob
    rmdir "${extract_root}"
  fi

  echo "ATO csv: ${output}/rba-dataset.csv"
  echo "ATO archive and extras: ${bundle}"
}

cd "${ROOT}"

echo "=== AMLNet"
python3 1-AML-NET.py

echo "=== PhantomLedger"
bash PhantomLedger/run.sh

echo "=== merge_pipeline"
bash merge_pipeline/run.sh ${PIPELINE_ARGS[@]+"${PIPELINE_ARGS[@]}"}

if [[ "${DOWNLOAD_ATO}" -eq 1 ]]; then
  download_ato
fi
