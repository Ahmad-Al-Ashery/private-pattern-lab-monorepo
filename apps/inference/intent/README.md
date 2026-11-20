# first-model-deployment

Production scoring: ClickHouse → ETL JSONL (no gold) → GraphToken tokenize → llama.cpp CPU → Postgres.

| Folder | Role |
|---|---|
| `ETL/` | ClickHouse → features → JSONL. Typed `nameOrig`/`nameDest` join (`TYPE:id`). `customer_id` is `main_entity` only. |
| `GraphToken/` | CPU graph tokenization (`graph_tokenize.py`). No fine-tuning in production. |
| `inference/` | Batch job: start llama.cpp, score, write Postgres, stop the model. |

```bash
./inference/run.sh
```

Env: `env/inference.env.example` at the repo root. Hosts are in-cluster DNS (`chi-clickhouse-cluster-clickhouse-0-0.clickhouse.svc.cluster.local`, `postgres-rw.postgres.svc.cluster.local`). Never localhost. Postgres TCP user is `app`; password comes from Secret `postgres-app` (see `inference/README.md`).

Cron every 12h: `kubectl apply -f inference/k8s/cronjob.yaml`.

Swap the model with repo-relative `LLAMA_MODEL` / `LLAMA_LORA`. Missing files are pulled from Hugging Face `AhmadAlAshery/graphToken`. Details: `inference/README.md`.

## Transaction entity mapping

Ledger rows often lack `payer_account_number` / `payee_account_number`. ETL picks the first non-empty field per type and writes `TYPE:id` plus the source column name (`nameOrig_source` / `nameDest_source`).

`nameOrig` = source. `nameDest` = destination. History scrapes **that source column** for the raw id (`CARD` → `primary_account_number`, not payer). Payer/payee (and account/counter) also match the reverse column.

| Type | Source priority | Destination priority |
|---|---|---|
| `LOAD` | `CARD:PAN`, `ACCOUNT:payer` | `WALLET:wallet_id`, `ACCOUNT:account_id`, `CUSTOMER:customer_id` |
| `ACH_DEBIT` | `ACCOUNT:payer`, `ACCOUNT:account_id`, `CARD:PAN`, `CUSTOMER:customer_id` | `ACCOUNT:payee`, `ACCOUNT:counter`, `MERCHANT:card_acceptor_id`, `MERCHANT:merchant_name` |
| Other | `ACCOUNT:payer`, `ACCOUNT:account_id`, `CARD:PAN`, `CUSTOMER:customer_id` | `ACCOUNT:payee`, `ACCOUNT:counter`, `MERCHANT:card_acceptor_id` |

