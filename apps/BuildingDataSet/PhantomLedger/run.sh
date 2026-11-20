#!/usr/bin/env bash
# Start the local Postgres container, then generate the mule-account dataset
# for the whole of 2025 (1 Jan through 31 Dec; 2025 is not a leap year).
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cd "$root"

# The project lives on a network share. Docker Desktop's bind of that share
# is only ~784 MB, so Postgres fills it and COPY fails. Keep a fresh cluster
# on the local disk. Do not reuse pgdata: that older cluster listens on 5433.
local_data="${HOME}/.local/share/phantomledger/phantomledger-pg"
mkdir -p "${local_data}"
data_link="${root}/postgres/data"
if [[ -L "${data_link}" ]]; then
  ln -sfn "${local_data}" "${data_link}"
elif [[ -d "${data_link}" && -z "$(ls -A "${data_link}")" ]]; then
  rmdir "${data_link}"
  ln -s "${local_data}" "${data_link}"
elif [[ ! -e "${data_link}" ]]; then
  ln -s "${local_data}" "${data_link}"
fi
if docker ps -a --format '{{.Names}}' | grep -qx phantomledger-postgres; then
  mounted=$(docker inspect phantomledger-postgres --format '{{range .Mounts}}{{.Source}}{{end}}')
  if [[ "${mounted}" != "${local_data}" ]]; then
    docker rm -f phantomledger-postgres >/dev/null
  fi
fi

"$root/postgres/run.sh"

avail_kb=$(docker exec phantomledger-postgres df -P /var/lib/postgresql/data | awk 'NR==2 {print $4}')
if [[ "${avail_kb}" -lt 10485760 ]]; then
  echo "Postgres data directory has only ${avail_kb} KB free." >&2
  docker exec phantomledger-postgres df -h /var/lib/postgresql/data >&2
  exit 1
fi

# Trust auth on 127.0.0.1, as printed by postgres/run.sh.
export PL_PG='host=127.0.0.1 port=5432 dbname=phantomledger user=postgres'

# libpq-dev is not installed, so CMake cannot find the client on its own.
# Headers live in the local pgdev tree; the runtime library is the system libpq.
pg_include="${HOME}/.local/share/phantomledger/pgdev/usr/include/postgresql"
pg_library=/usr/lib/x86_64-linux-gnu/libpq.so.5
if [[ ! -f "${pg_include}/libpq-fe.h" || ! -e "${pg_library}" ]]; then
  echo "PostgreSQL client not found." >&2
  echo "Expected headers at ${pg_include}/libpq-fe.h" >&2
  echo "Expected library at ${pg_library}" >&2
  exit 1
fi

# std::ranges::to needs GCC 14. The default g++ on this machine is 13.3.
cxx=/usr/bin/g++-14
if [[ ! -x "${cxx}" ]]; then
  echo "g++-14 is required and was not found at ${cxx}" >&2
  exit 1
fi

cache="${root}/build/CMakeCache.txt"
if [[ -f "${cache}" ]] && ! grep -q "CMAKE_CXX_COMPILER:FILEPATH=${cxx}" "${cache}"; then
  rm -rf "${root}/build"
fi

cmake -S "$root" -B "$root/build" \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_CXX_COMPILER="${cxx}" \
  -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
  -DPL_BUILD_TESTS=OFF \
  -DPostgreSQL_INCLUDE_DIR="${pg_include}" \
  -DPostgreSQL_LIBRARY="${pg_library}"

# mule-ml writes one row per account (mule label and identity), the transfer
# ledger, and account-to-device and account-to-IP usage.
# make run TESTS=OFF ARGS="--usecase mule-ml --start 2025-01-01 --days 365 --population 20000 --seed 42"
# make run TESTS=OFF ARGS="--usecase standard --start 2025-01-01 --days 365 --population 70000 --seed 42"
make run TESTS=OFF ARGS="--usecase mule-temporal --start 2025-01-01 --days 365 --population 70000 --seed 42"
