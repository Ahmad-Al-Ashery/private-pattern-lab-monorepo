# ClickHouse port-forward
nohup kubectl -n clickhouse port-forward \
  svc/chi-clickhouse-cluster-clickhouse-0-0 8123:8123 \
  > /tmp/clickhouse-port-forward.log 2>&1 &
CLICKHOUSE_PF_PID=$!
echo "ClickHouse port-forward started (PID: $CLICKHOUSE_PF_PID)"


# PostgreSQL port-forward
nohup kubectl -n postgres port-forward \
  svc/postgres-rw 15432:5432 \
  > /tmp/postgres-port-forward.log 2>&1 &
POSTGRES_PF_PID=$!
echo "PostgreSQL port-forward started (PID: $POSTGRES_PF_PID)"