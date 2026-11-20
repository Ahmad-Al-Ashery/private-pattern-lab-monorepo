# Production CPU inference

ClickHouse batch → ETL JSONL (no gold) → GraphToken tokenize → llama.cpp GGUF+LoRA → Postgres. Then the process exits so CPU and RAM are released.

## Run

Set env from `env/inference.env.example` (repo root). Paths are relative to `apps/inference`. Missing GGUFs are downloaded from private `AhmadAlAshery/graphToken`. Put a read token in `HF_TOKEN` in `env/inference.env` (create one at https://huggingface.co/settings/tokens). Do not commit it.

In-cluster:

```bash
kubectl create secret generic huggingface --from-literal=token=hf_YOUR_TOKEN
```

```bash
./inference/run.sh
```

That starts llama.cpp on CPU, scores one batch, then kills llama.cpp.

Schedule:

```bash
kubectl apply -f inference/k8s/cronjob.yaml
```

## Hosts

| | |
|---|---|
| ClickHouse | `chi-clickhouse-cluster-clickhouse-0-0.clickhouse.svc.cluster.local:8123` |
| Postgres | `postgres-rw.postgres.svc.cluster.local:5432` |

Localhost is rejected for both.

## Batch

1. Next `INFERENCE_BATCH_SIZE` txs after the last finished `(txn_timestamp, txn_id)`.
2. Write `start_txn_id` / `end_txn_id` to `inference_batch`.
3. History: last 90 days scraped from each row's `nameOrig_source` / `nameDest_source` column (payer↔payee reverse for ACCOUNT ids). Not a full-table 90-day scan.
4. Graph join is typed `nameOrig` / `nameDest` (`TYPE:id`). `nameOrig_source` names the ledger column that won. `customer_id` is `main_entity` only.
5. GraphToken CPU tokenize (`GraphToken/graph_tokenize.py`) → prompts in `ETL/prompts/` → llama.cpp.
6. Rows go to `inference_result`. `reason_codes` holds the reason-code ids the row supports (see the repo README).

Copy `clickhouse-credentials` and `postgres-app` into the CronJob namespace (those Secrets live in `clickhouse` and `postgres` by default).

TCP user is `app`, not `postgres`. The password is generated in Secret `postgres-app`. Print it (does not change anything):

```bash
kubectl get secret postgres-app -n postgres -o jsonpath='{.data.password}' | base64 -d
```

Put that value in `POSTGRES_PASSWORD`. To make the local `app` password match another cluster, set it in Postgres **and** in the Secret:

```bash
kubectl exec -n postgres -c postgres postgres-1 -- \
  psql -U postgres -d postgres \
  -c "ALTER ROLE app PASSWORD 'YOUR_PASSWORD';"

NEW=$(printf '%s' 'YOUR_PASSWORD' | base64 -w0)
kubectl patch secret postgres-app -n postgres \
  --type='json' \
  -p="[{\"op\":\"replace\",\"path\":\"/data/password\",\"value\":\"$NEW\"}]"
```

Then set the same value in `.env`. Do not commit it.

Create `inference_batch` and `inference_result` as `postgres` (not `app`), then grant DML. `app` cannot create those tables.

```bash
kubectl exec -i -n postgres postgres-1 -- psql -U postgres -d postgres \
  < inference/schema/inference.sql
```

After that, the job connects as `app` over TCP and only reads/writes those tables.

## Swap the model

Change `LLAMA_MODEL` and `LLAMA_LORA` (repo-relative `.gguf` paths). `run.sh` downloads the filename from `LLAMA_HF_REPO` if the file is missing. If `LLAMA_LORA` points at `GraphToken/models/best`, convert that PEFT adapter to GGUF first (`convert_lora_to_gguf.py`).
