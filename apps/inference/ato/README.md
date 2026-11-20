# ATO (account takeover)

Production login scoring: ClickHouse logins → login graph + per-login features → graph-token LLM on CPU → Postgres. There is no training here. The model comes from the graphToken project (`ATO/gnn2/graphToken`).

| Folder | Role |
|---|---|
| `ETL/` | `clickhouse.py` reads the login table, `context.py` builds the graph context of every batch login |
| `GraphToken/` | `tools/export_bundle.py` packs a trained fold into the model dir. The model code is the `patternlab-ato-gnn` and `patternlab-ato-graphtoken` packages, the same releases training uses |
| `inference/` | Batch job: watermark, context, scoring, `ato_batch` / `ato_result` |
| `tests/` | Parity with the training pipeline |

```bash
./ato/inference/run.sh      # standalone
./cron/run.sh               # in the cron, ATO runs first
```

In the cron, ATO runs before llama.cpp and the transaction layers. If it fails, the whole run stops. It has its own watermark in `ato_batch` (`start_login_id` / `end_login_id` and their timestamps). Only status `finished` advances it.

## Login table

`CLICKHOUSE_LOGIN_TABLE` (default `logins`) has the RBA dataset columns in snake_case. `id` is a UUID4. The mapping is the `COLUMNS` dict in `ETL/clickhouse.py`.

`id, login_timestamp, user_id, round_trip_time_ms, ip_address, country, region, city, asn, user_agent_string, browser_name_and_version, os_name_and_version, device_type, login_successful, is_attack_ip`

`round_trip_time_ms` and `is_attack_ip` are optional. `is_account_takeover` is never read. Every login in the batch is scored, failed ones too. The analysed login's own success flag is masked, as in training.

## Batch

1. Next `ATO_BATCH_SIZE` logins after the last finished `(login_timestamp, id)`.
2. The frame is every login in the 30 days before the batch, plus each batch account's own logins over the past 730 days. That gives the global Freeman statistics (30 d), the IP/UA neighbourhood (14 d), the own history window (90 d) and the whole-past "seen before" counts. The windows come from the bundle, not from env.
3. `ETL/context.py` writes the same files `atognn.stages.context` writes, and the unchanged `GraphStore` builds each graph. Features are standardised with the training mean and std.
4. Qwen2.5-1.5B + LoRA scores `Is the highlighted login an account takeover?` with 23 graph tokens. `score = logit(Yes) − logit(No)`. llama.cpp cannot serve this model, because the graph tokens are embeddings, so it runs in PyTorch.
5. Each login gets one row in `ato_result`: `score`, `probability` (Platt-calibrated on the bundle's fold), `risk_band` (0.3 / 0.5 / 0.7), `is_ato` (probability ≥ `ATO_THRESHOLD`, default 0.93), `label_mass`, graph size and `freeman_score`.

## Model bundle

`ATO_MODEL_DIR` (default `ato/inference/models/ato-graphtoken`, not committed):

```bash
python ato/GraphToken/tools/export_bundle.py \
  --project /path/to/ATO/gnn2/graphToken --fold 0 --select last \
  --out ato/inference/models/ato-graphtoken
```

It holds the checkpoint (`adapter/`, `tokenizer/`, `structured_modules.safetensors`, `metadata.json`), `context_meta.json` (training feature statistics and windows), `vocab/` (the browser / OS / device values that have an identity embedding) and `calibration.json`. To swap the LoRA, export the new checkpoint into the same dir. If `ATO_HF_REPO` is set, `run.sh` downloads a missing bundle from that repo.

The base LLM is the name in `metadata.json` (override with `ATO_BASE_MODEL`). It is cached under `HF_HOME`; the cron mounts that on the models PVC (`subPath: ato`).

## Cost

CPU, float32, about 7 GB RAM. On 24 cores it scored 3.6 logins/s, so 1000 logins take about 5 minutes there. Expect several times longer at the CronJob's 4-CPU limit.

## Tests

```bash
python -m pytest ato/tests
```

`test_parity.py` runs the same synthetic logins through the training pipeline (`ingest` + `stages.context`) and through `ETL/`, and requires identical memberships, features and graph tensors. It also checks that the copied modules are byte-identical. It needs the training project (`ATO_SOURCE`) and is skipped without it.
