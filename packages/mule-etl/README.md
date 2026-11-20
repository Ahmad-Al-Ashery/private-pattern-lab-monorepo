# Account mule ETL

Reads `accounts_labels.parquet` and `transactions.parquet` from `data_csv/` (relative to the working directory, `apps/training/Mule`) and writes one JSON object per customer account (`is_external == False`). Device and IP use (`device_id`, `ip_id`) is counted from the sending account on each payment.

`signals.neighborhood` holds the account's top 8 devices and top 8 IPs, plus up to 32 linked accounts: other accounts that sent from those devices and IPs, each listing which ones it shares (`via_devices`, `via_addresses`). Linked accounts are ranked by the resource-allocation index, where each shared endpoint adds `1 / (1 + other accounts on it)`, so accounts on rare shared devices come first. Their labels are never written. `endpoints.multi_shared_accounts` counts accounts on two or more of the kept endpoints. `graph_stats` is computed on this two-hop graph, and `cluster_score` is square clustering, because an account-to-endpoint graph has no triangles.

`is_mule == 1` becomes `verdict.call = mule`, but only after `onset_ts_ms`. Every payment the account sent or received before onset is normal:

- a mule with activity before and after onset writes two records with the same `account_id`: a `not_mule` snapshot of its pre-onset history (`observed_through` is its last pre-onset payment, and shared devices / IPs only count accounts that used them before onset), then the `mule` snapshot of its full history
- a mule with no activity after onset is `not_mule`
- a mule without an onset is `mule`

`mule_ring_id` is not used yet.

```bash
python run.py training/Mule python -m patternlab.mule.etl --max-accounts 20   # from the repo root
```

Outputs:

- `ETL/data/account_features.csv` — every profiled account
- `ETL/data/accounts.jsonl` — mule accounts plus a capped `not_mule` sample

`--undersample-not-mule 0` keeps mule accounts only. Pre-onset snapshots of mule accounts are always kept and do not count against the cap. Raise the cap to keep more `not_mule` accounts. `--max-accounts` limits who is profiled and still reserves one `not_mule` account when the cap is at least 2.

Amounts are already OMR. Near-threshold detection uses the generator's USD cash band multiplied by `384.49 / 1000`. `verdict.marks` is a list of short tokens and does not repeat those amounts.
