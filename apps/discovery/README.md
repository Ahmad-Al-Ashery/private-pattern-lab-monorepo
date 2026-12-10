# apps/discovery

Laundering-pattern discovery on one customer's real transactions (PRD row 8, "Ability for an
analyst to review ranked, evidence-backed laundering patterns found in a real customer's data").

One command does the whole run and brings back **only `report.md`**:

```bash
cp env/discovery.env.example env/discovery.env    # then fill SSH_JUMP_PASS, SSH_PASS, CLICKHOUSE_PASSWORD, HASH_SECRET
apps/discovery/run.sh --dry-run                    # check the SQL window and the Job manifest; connects to nothing
apps/discovery/run.sh                              # the real run
```

## What a run does

| # | Step | Where | Notes |
| --- | --- | --- | --- |
| 1 | load `env/discovery.env` | local | `ENV_FILE=...` to use another file |
| 2 | build the bundle | local | code + linux/py3.12 dependencies (`uv pip install --target --python-platform`), so the server needs no internet; deps cached in `.build/` by lock hash |
| 3 | VPN | local | commented out in `run.sh` (the server is reached through the jump host) |
| 4 | ssh + host checks | server | `ssh -J $SSH_JUMP $SSH_USER@$SSH_HOST`; both passwords (`SSH_JUMP_PASS`, `SSH_PASS`) come from the env file through `SSH_ASKPASS`, never on a command line; one ControlMaster connection; CPU, load, free memory, disk, kubectl rights, ClickHouse pod, node name |
| 5 | run folder | server | `$REMOTE_BASE/<run id>/{in,out,work,code}`, mode 700, made with `sudo` (`SSH_PASS` on stdin) |
| 6 | ClickHouse preflight | server | schema, PII coverage, engine (FINAL only for Replacing-type engines), row count, HMAC test vector, rows per hour → time batches that fit `JOB_MEMORY`, disk |
| 7 | batches, one at a time | server | extract the batch's hours of Q1 (`window.year` in config, 2025): `SELECT * REPLACE (hashed columns)`, `max_threads=2`, `priority=10`, memory cap, external sort, written with `nice -n 19 ionice -c3`; a Kubernetes Job runs `discovery.main --batch` on it; then the batch's extract and cache are deleted |
| 8 | merge Job | server | `discovery.batches merge` joins the batch candidates into one `report.md`, see below |
| 9 | download | local | `report.md` only, into `runs/<customer>/<date>/<run id>/` with `run.log`, `config.yaml`, `job.log`, `batches.tsv` |
| 10 | cleanup | both | always (also on error / Ctrl-C): delete the running Job, `in/` (the extracts), `work/`, `code/`; `out/` stays on the server; close ssh |

kubectl runs as the ssh user (`REMOTE_USER`, default `SSH_USER`), the same way as by hand:
`KUBECTL_REMOTE_COMMAND_WEBSOCKETS=false kubectl ...`. When `REMOTE_USER` is another user, it is
`sudo su - $REMOTE_USER -c ...`. The ClickHouse password and the SQL go over **stdin**, never on a
command line on your machine.

### Hashing

Every column in `hash_columns` (config) that exists in the table is replaced inside ClickHouse by
`hex(HMAC_SHA256(value, HASH_SECRET))`, so its raw values never leave ClickHouse. The list holds the
ten asked-for columns (`id, customer_id, primary_account_number, merchant_name, customer_name,
payer_name, payer_account_number, payee_name, payee_account_number, payee_account_type`). The PRD forbids
raw account numbers in any output, so these are hashed too: `account_id, counter_account_number,
wallet_id, card_acceptor_id, ip_address`. `HASH_COLUMNS` in `env/discovery.env` replaces the whole list.

aml-etl takes each payment's payer and payee from the columns in `entity_columns` (config). If one of
them is not hashed in place (for example `HASH_COLUMNS` holds only the ten asked-for columns), it stays
as it is in the extract and also gets a hashed copy, `<column>__hmac`. The Job names accounts from the
copy only, so the report never shows a raw account number. A Job that finds a raw account id anyway
stops.

The expression is built from SHA256 alone (RFC 2104), so it works on every ClickHouse version and equals
`hex(HMAC_SHA256(value, secret))`. Preflight checks one test vector against Python's `hmac` before
extracting anything. It also stops the run when the table has a column that looks personal and is in
neither `hash_columns` nor `KEEP_COLUMNS`. Use the same `HASH_SECRET` for every run, so hashed ids match
across runs and the analyst side can find a known account by hashing it.

### The Kubernetes Job

- `JOB_CPU` (2) / `JOB_MEMORY` (8Gi) limits, and requests of 500m / 2Gi.
- `nice -n 10`, with thread pools capped to `JOB_CPU`.
- `backoffLimit: 0`, `activeDeadlineSeconds` = `JOB_TIMEOUT`, `ttlSecondsAfterFinished`.
- It runs as `REMOTE_USER`'s uid, with no privilege escalation and all capabilities dropped. It is pinned to the node that holds the run folder (hostPath).
- `JOB_PRIORITY_CLASS` sets an existing low PriorityClass. No cluster objects are created.
- The image is `JOB_IMAGE` (default `python:3.12-slim`). If the node cannot pull it, the run stops with a clear message. Set any Python 3.12 image the cluster already has.
- One Job per batch (`discovery-<run id>-b<n>`), then the merge Job (`discovery-<run id>-merge`). Each is deleted once it has finished; its log goes to `job.log`.

### Time batches

A Job holds its whole batch in memory: about 4 KB per row (3.6 KB measured). Preflight counts the rows per
UTC hour and cuts the quarter into contiguous batches of whole hours that each fit `JOB_MEMORY`.
`BATCH_ROWS` can make them smaller. For example, 12.3 million rows at `JOB_MEMORY=4Gi` give about 14
batches of up to about 917,000 rows. The plan is saved locally as `batches.tsv`. If a single hour has
more rows than fit, the run stops before extracting and asks for more `JOB_MEMORY`.

Batches run one after the other. Each is extracted just before its Job and deleted after it, so the
server holds one batch on disk at a time. The seed budget of the whole quarter (`gate.frac`, at least
`gate.min_seeds`, at most `gate.max_seeds`) is split over the batches by row count. Each batch Job keeps
its candidates (hashed accounts, flows, sums) in `work/batches/<n>/`.

The merge Job joins candidates of the same shape from different batches when they share at least
`rank.merge_overlap` accounts. It then re-ranks them, applies `rank.min_accounts` and writes one report.
The report says how many batches were used. The features (for example "passed on within 7 days") only
see the batch they are computed in. So a pattern that crosses a batch boundary is found when each side
looks unusual on its own.

## How candidates are found (no labels needed)

It reuses the benchmark code (`apps/benchmark/common`) on the customer extract:

1. **Adapter:** the hashed CSV goes through aml-etl `map_transactions`, from the **live `packages/aml-etl`
   source** (path + editable in `pyproject.toml`, not a release tag), which picks the payer and payee entity.
   The result is written in the benchmark `transactions.parquet` schema, with empty label files.
2. `common.prepare` builds the cache, then `common.txn_features` computes causal per-payment features.
3. **Seed gate** (`discovery/seeds.py`): robust z-scores of money passed through in 7 days, the
   pass-through ratio, payee pass-through, fan-out, fan-in, structuring, velocity and payment size. The
   best payment per sending account is kept.
4. **Shapes** (`discovery/rank.py`): the benchmark isomorphism layer matches the accounts around each
   seed against the nine laundering templates (chain, smurf split/merge, parallel, star,
   reticular, cycle, tree). Unlike `describe_graph`, it **keeps the matched accounts**.
5. Matches of the same shape that share accounts become one candidate. Candidates are ranked by
   unusualness × shape fit × money × accounts. Everything is deterministic, so a rerun gives the same top 3.

Outputs on the server (`out/`): `report.md`, `candidates.parquet`, `evidence/<candidate_id>.json`,
`config.yaml` (the saved run config), `run_meta.json`, `jobs/<job name>.yaml`. The report is self-contained. It has
the data summary and column fill, the ranked table, and per candidate at least 5 hashed accounts with
money in/out, flows and example payments. It also has analyst verdict boxes, the precision line
(`__ of N confirmed`) and the top-3 fingerprint for the rerun check. It never names models or scores
like PR-AUC, and it is checked for that before it is written.

Tune in `config/default.yaml`:
- `gate.frac` and `gate.weights`;
- `iso.max_distance`;
- `rank.top_k` and `rank.shape_weight`;
- `cash_bands`: set the customer's reporting threshold once it is known.

## Other modes

```bash
apps/discovery/run.sh --local some_hashed.csv     # discovery step only, on this machine
python run.py test discovery                       # HMAC equivalence, planted smurf split + cycle in top 3, rerun stability
```
