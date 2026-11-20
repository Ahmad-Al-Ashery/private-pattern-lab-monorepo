#!/usr/bin/env bash
# Build the Postgres image in this folder and run it on localhost.
# Database files stay in ./data, which is bind-mounted into the container.
set -euo pipefail

dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
name=phantomledger-postgres
image=phantomledger-postgres
port=5432

mkdir -p "$dir/data"

docker build -t "$image" "$dir"

if docker ps -a --format '{{.Names}}' | grep -qx "$name"; then
  docker start "$name" >/dev/null
else
  docker run -d \
    --name "$name" \
    --restart unless-stopped \
    -p "127.0.0.1:${port}:5432" \
    -v "$dir/data:/var/lib/postgresql/data" \
    "$image" >/dev/null
fi

for _ in $(seq 1 60); do
  if docker exec "$name" pg_isready -U postgres -d phantomledger >/dev/null 2>&1; then
    echo "Postgres is ready on 127.0.0.1:${port}"
    echo "Data directory: $dir/data"
    echo "PL_PG='host=127.0.0.1 port=${port} dbname=phantomledger user=postgres'"
    exit 0
  fi
  sleep 1
done

echo "Postgres did not become ready. Recent container logs:" >&2
docker logs --tail 40 "$name" >&2
exit 1
