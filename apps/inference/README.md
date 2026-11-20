# RaptorX batch runtime

One cron first scores the next ClickHouse login batch for account takeover, then scores a single ClickHouse transaction batch in three steps and writes a motif. Each step commits its own Postgres rows. A later failure leaves the earlier rows in place. The watermark advances only when `inference_batch.status` is `finished`.

| Step | What it does | Postgres table |
|---|---|---|
| 0 ato | Login graph, then the graph-token LLM (PyTorch, CPU) on its own login watermark. A failure stops the run | `ato_batch`, `ato_result` |
| 1 intent | Baseline path: features, GraphToken, llama.cpp with the intent LoRA | `inference_result` |
| 2 mule | Account profiles, then llama.cpp with the mule LoRA | `mule_result` |
| 3 sequence | SEPAGen next-payment likelihood | `sequence_result` |
| motif | Symbolic journey for each entity in the batch | `motif` |

```bash
./cron/run.sh
```

Schedule and secrets match the baseline job: `kubectl apply -f cron/k8s/cronjob.yaml` (every 12 hours). Copy `env/inference.env.example` (repo root) to `env/inference.env` for a local run. Hosts stay on in-cluster DNS.

## Layout

- `llama.cpp/` is shared. One server loads the base GGUF plus two LoRA adapters: intent is id 0, mule is id 1.
- `ato/` scores logins for account takeover (`ETL`, `GraphToken`, `inference`). It runs first, as its own process, before llama.cpp starts. See `ato/README.md`.
- `intent/` is the baseline scorer (`ETL`, `GraphToken`, `inference`).
- `mule/` builds the account profile from the shared batch and asks llama.cpp for the verdict. It does not train.
- `sequence/` is SEPAGen (`src/model/phase4_transformer.py`) plus `score.py`, which turns the shared batch into that model's eight fields.
- `motif/` turns the payments into the journey vocabulary.
- `cron/` fetches one batch and runs the steps as separate processes (each step commits its own rows).
- Shared code comes from the pinned `patternlab-*` packages in `pyproject.toml`: `aml-etl` 1.1.0 and `aml-graphtoken` for intent, `mule-etl`/`mule-graphtoken` for mule, `ato-gnn`/`ato-graphtoken` for ATO, `sequence` for SEPAGen.

## New beneficiary

There is no beneficiary-addition table. A payment is `new_beneficiary_payment` when that entity has not paid that counterparty earlier in the loaded history (the same window as `INFERENCE_HISTORY_DAYS`, default 90). Sequence novelty uses the same rule: first time, seen before, or unknown when the counterparty id is empty.

## Mule cash bands

`patternlab.mule.etl.config` still has the PhantomLedger OMR thresholds. The batch job does not apply them unless `MULE_REPORTING_LINE`, `MULE_SPLIT_LOW`, and `MULE_SPLIT_HIGH` are all set, in the ledger currency.

Mule inference uses `MULE_LORA` (`mule/GraphToken/models/graphToken-lora-mule-f16.gguf`) on the same llama.cpp process as the intent adapter. The server is started with `--lora-init-without-apply`, and each request turns on only its own adapter. That file is the GGUF conversion of `mule-detection` `models_dev-3`, trained on the two-hop neighbourhood (`signals.neighborhood.accounts`, `endpoints.multi_shared_accounts`). Linked accounts are every other sender on the account's devices and IPs in the loaded history, not only accounts in the batch. If the file is missing, `cron/run.sh` downloads it from the same Hugging Face repo as the intent LoRA.

## Intent reason codes

The intent LoRA is v1.3 (`intent/inference/models/graphToken-lora-f16.gguf`). Its `reason` is a list of ids from `patternlab.aml.etl` `prompts/reason_codes.json`, not prose. A code is kept only when it is in that list and the row's features support it (`patternlab.aml.etl.programmatic_reason.supported_code_ids`); anything else is logged and dropped, and `raw_output` still has it. Kept codes go to `inference_result.reason_codes` (JSONB) and, comma-joined, to `reason`. Production rows have no `velocity_threshold`, so the two velocity codes are never kept.

The ETL adds `repeat_payee` and `reverse_payee` (has this originator paid this destination, or the reverse, on any earlier row) and drops `high_risk_category`. In production "earlier" means within the loaded history (`INFERENCE_HISTORY_DAYS`). `GRAPHTOKEN_METADATA`, when set, must be a 43-feature v1.3 `metadata.json`; the v1.2 one has 41 and will not load.

`docs/dev-sync-2026-11-01.md` lists what came from each dev repo.

## Sequence model

The sequence step loads `sequence/sepagen_model.pt` and `sequence/data/tokeniser.json` (override with `SEQUENCE_MODEL` and `SEQUENCE_TOKENISER`). It scores an outbound payment only when that entity already has 20 earlier outbound payments. The likelihood is SEPAGen's mean field log-probability; the anomaly score stored in Postgres is the negation of that, so a larger value is more surprising. Payments with a shorter history, and inbound payments, are still written with the novelty flag and null model scores.

`country_type` is domestic unless the channel or type says SEPA (EU) or SWIFT / international / cross-border (non-EU). `remittance_category` is read from `category`; anything SEPAGen does not name becomes `other`. Amounts use the checkpoint's euro buckets as ledger units.

## Motif row

`motif` stores `motif_id`, `sequence`, `window`, `start_event`, `end_event`, `conditions`, `intent_label`, `tactic_stage`, `reason_codes`, and `evidence` (mule score, sequence scores, amount moved, duration, how many entities in the batch share the motif). Episodes split when the gap between payments is longer than 72 hours.
