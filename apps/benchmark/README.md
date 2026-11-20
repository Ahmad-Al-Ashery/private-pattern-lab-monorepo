# Benchmark: GNN (GraphSAGE, GAT) + isomorphism layer, and sequence baselines

Self-contained benchmark over `BuildingDataSet/OUTPUT`:

| input | rows | used for |
|---|---|---|
| `transactions.parquet` | 44.3M txns, 2 partners (AMLNET-2025, PhantomLedger) | graph, features, sequences |
| `txn_labels.parquet` | `is_laundering` = 1 on 3,508 txns | **AML** task (is this txn laundering?) |
| `account_labels.parquet` | `is_mule` = 1 on 70 of 318,870 accounts (28 rings, PhantomLedger) | **Mule** task (is this account a mule?) |

Nothing outside `benchmark/` is written. Inputs are only read.

```
benchmark/
  common/            shared code
    prepare.py       parquet -> cache/ (numpy arrays, per-account event stream, pair edges)
    txn_features.py  AML Algorithm-2 txn features   (port of training/AML/ETL/extract.py)
    account_features.py  account profile features  (port of training/Mule/ETL/extract.py)
    graph.py         account graph for PyG (direction-aware, edge attributes)
    ato_data.py      RBA login store, same sample + user-grouped folds as training/ATO
    ato_features.py  ATO Freeman / account / connection features + causal ego graph per login
    models.py        GraphSAGE / GAT encoders, GRU / Transformer sequence models
    isomorphism.py   He et al. 2021 topology isomorphism layer
    doubt.py         doubt gate + stage-2 re-scoring
    metrics.py, train.py, report.py, seq.py, data.py, config.py
  AML/run.py         transaction-level benchmark   -> AML/results/
  Mule/run.py        account-level benchmark       -> Mule/results/
  ATO/run.py         login-level account takeover  -> ATO/results/<reorder|original>/
  Seq/run.py         sequence baselines, same data -> Seq/results/
  run_all.sh         everything, in order
  cache/             generated (git-ignored)
```

## Run

```bash
cd benchmark
./run_all.sh                     # prepare (once, ~1 min) + AML + Mule + Seq
# or one at a time
python -m common.prepare
python -m AML.run  [--models sage,gat --epochs 12 --skip-xgb ...]
python -m Mule.run [--folds 5 --epochs 15 ...]
python -m Seq.run  [--task aml,mule --models gru,transformer ...]
```

Each task writes `results/summary.md` (tables), `results/metrics.json` (everything,
including training curves and gate statistics), `results/predictions.parquet`
(scores per txn / account, joinable on `txn_idx` -> `cache/txn_ids.parquet` or
`account_id`) and, for the graph tasks, `results/isomorphism_features.parquet`.

## Pipeline

```
           all txns / accounts
                   |
   Stage 1   GNN (GraphSAGE | GAT) on the account graph  --> score s
                   |
          s >= tau ?  ("doubt" gate, tau picked on validation)
           |                      |
          no                     yes  (0.2%-5% of the population)
           |                      |
   keep GNN score       Stage 2   isomorphism layer on the item's local
                                  transaction graph -> topology features
                                  z = logit(s) + lambda * topology_logit
                                  score = tau + (1 - tau) * sigmoid(z)
```

The isomorphism layer is **not** run for everyone: only items the GNN already
doubts. `tau` is the highest validation score that still keeps 95% of
validation positives, but never more than 5% of the population
(`IsoConfig.gate_recall`, `IsoConfig.max_gate_frac`).

### Stage 1 - graph models

* Nodes = every account (329,870). Node features = the Mule ETL profile per
  account (day / week / month / quarter activity, pass-through, send pace,
  gap regularity, hour shift, size vs history, near-threshold splits, shared
  devices / IPs, multi-shared accounts, ...) + partner one-hot.
* Edges = 8.7M unique payer -> payee pairs, added in both directions with a
  `forward` flag. Each layer has one convolution over "who pays me" and one over
  "whom I pay" (+ root). Edge attributes: log count, log total, log max,
  active span, reverse-pair count.
* **GraphSAGE**: `SAGEConv` mean aggregation. **GAT**: `GATv2Conv`, 4 heads,
  attention uses the edge attributes.
* Mini-batch training with neighbor sampling (`[15, 10]`, `pyg_lib`).
* AML: a transaction is the edge (src, dst): head on `[h_src, h_dst, h_src*h_dst, txn_features]`.
  Mule: node head on `[h_account, x_account]`.
* XGBoost on the same tabular features (no graph) is reported as a reference.

### Stage 2 - isomorphism layer (He et al., IEEE Intelligent Systems 2021)

For each gated item, build its **local transaction graph** from transactions in
a time window (AML: 14 days before to 7 days after the txn; Mule: last 90 days of
the account): seed account(s), the 6 strongest counterparties per direction,
and their 3 strongest; at most 24 nodes.

Then, as in the paper's Fig. 11, enumerate connected induced subgraphs that
contain the seed ("combination for all subgraphs") and compare each with the
paper's topologies:

| template | paper | size |
|---|---|---|
| chain | Fig. 3 | 5 |
| smurf_split / smurf_merge | Fig. 4 (both directions) | 5 |
| parallel | Fig. 5 | 5 |
| star | Fig. 6 | 7 |
| reticular_incomplete | Fig. 7 | 6 |
| cycle | Fig. 8 | 6 |
| reticular_complete | Fig. 9 | 5 |
| tree | Fig. 10 | 7 |

Isomorphism test per pair (paper steps 1-13):

1. add a universal vertex connected to every vertex;
2. count closed triangles over all 3-vertex combinations (= trace(A^3)/6) and
   the global clustering coefficient (eq. 2-5);
3. build the vertex adjacency and edge adjacency (line graph) matrices;
4. degree sequences (row sums) must be permutations of each other;
5. singular value spectra of both matrices must be equinumerous;
6. plus the sorted (out-degree, in-degree) pairs, because money flow is directed.

All invariants equal means isomorphic (distance 0). Otherwise the distance is
the mean Bray-Curtis dissimilarity of the invariants, in [0, 1] (step 13).
The paper's step 12 (comparing linearly independent singular-vector systems
for repeated singular values) is not implemented. So "isomorphic" here means
all of the paper's invariants agree. In checks, relabelled templates give
distance 0, and the classic same-degree-sequence pair (one 6-cycle vs two
triangles) is still separated (0.034).

Features per item: minimum distance to each template, number of exact matches
per template, best distance, local nodes / edges / triangles / clustering,
a directed cycle through the seed, reciprocity, seed fan-in / fan-out.

**Stage-2 fit.** A logistic regression on those features only (the "topology
scorer") is fitted on gated **training** items. Validation then picks a single
blend weight `lambda` from a small grid, preferring the smallest within 0.5% of
the best, so `lambda = 0` (GNN unchanged) is used whenever topology does not
help. An earlier version fitted the whole stage 2 on gated validation rows.
It overfit that period and lost badly on test, which is why the two parts are
now separate.

### Sequence benchmark (Seq)

Same targets, splits and side features as the graph tasks, but the context is
the account's own **event sequence** instead of the graph: the sender's last
64 events up to the txn (AML), or the account's last 256 events (Mule). Token
features: amount, direction, time gaps, hour / weekday, same counterparty as
the payee, and txn type / transfer type / channel / device type embeddings.
Models: 2-layer **GRU** and 2-layer **Transformer** encoder (4 heads). There
is no graph here, so there is no isomorphism layer.

## Evaluation protocol

* **AML**: time split per partner (timestamp quantiles 60 / 20 / 20). Every
  laundering txn is kept. Negatives are uniform samples (400k / 200k / 200k)
  with weight = 1 / sampling rate, so PR-AUC, precision and alert budgets are
  **estimates for the full population**: test is about 8.9M txns with 964
  positives, a base rate of about 0.01%.
* **Mule**: 5-fold StratifiedGroupKFold grouped by `mule_ring_id`, so a ring
  never spans train and test. Fold k: test = k, validation = k+1, train = the
  rest. Metrics are out-of-fold over all 318,870 labelled accounts, plus the
  fold mean and std of PR-AUC. With 70 positives (about 14 per fold), expect
  high variance.
* Metrics: PR-AUC (primary), ROC-AUC, best F1, recall / precision when alerting
  on the top 0.1% / 0.5% / 1% of the population, and precision / recall / F1 at
  the threshold chosen on validation (best validation F1).

## Caveats

* Transductive: node features and the aggregated graph use the whole year,
  including periods after the target txn. The per-transaction features
  (`txn_features.py`) are strictly causal. The isomorphism window for AML
  looks 7 days past the txn, as in an investigation and not real-time
  scoring. Set `IsoConfig.window_after_days = 0` for a strictly causal layer.
* Mule labels ignore `onset_time`: the whole account is the unit, as in the
  "mule" snapshot of training/Mule/ETL.
* The two partners are disjoint graphs. Mule labels exist only for PhantomLedger.

## ATO - account takeover (RBA login dataset)

Input (read only): `training/ATO/data/store/store.parquet` (31.3M logins, 4.3M
accounts) and, by default, `training/ATO/data/reorder/overrides.parquet`, the
ATO timestamp rewrite the training pipeline uses (`--no-reorder` for the
original timestamps). That store is the integer encoding of
`BuildingDataSet/OUTPUT/rba-dataset.csv`, the RBA dataset (zenodo 6782156); the
CSV it was built from is byte-identical to that file. Analysed logins, sample and folds are identical to
training/ATO, checked at build time: 2,000,117 successful logins (140 ATO),
5 folds grouped by user, and 10% of users per fold as inner validation for
early stopping, gate and stage-2 lambda.

**Never used:** Round-Trip Time, Country, Region, City, Is Attack IP (not even
loaded). IPs and ASNs are opaque node ids: no embedding and no address-derived
value. The models only see how accounts connect through them.

* **Ego graph per login.** Everything in it is strictly before the login,
  apart from the login's own IP / UA edge. Nodes: the account, the login's IP,
  UA and ASN, the account's recent IPs / UAs (90 days), up to 16 other accounts
  seen on that IP / UA or the account's latest IPs in the last 14 days, and
  their IPs / UAs. Edges: account -> IP, account -> UA (aggregated logins:
  count, failure share, recency, first use within 24h, target-edge flag),
  IP -> ASN. Node features are only type and connection statistics (logins and
  distinct accounts in 14 days, degree, failure share, hours since last seen).
  Averages: 42 nodes and 51 edges.
* **Tabular.** A port of training/ATO Freeman / account features for ip, asn,
  ua, browser, os, device, without rtt / attack / country / region / city, plus
  connection counts: distinct accounts and logins on the IP / UA in 1 / 14 days,
  distinct IPs / UAs of the account, and linked accounts and their failure share.
* **GNN.** GraphSAGE / GAT (direction-aware, as above) on the ego graphs.
  Readout = account node, IP node, UA node, mean pool, plus tabular features.
* **Doubt gate -> isomorphism.** Logins scoring >= tau go through the
  isomorphism layer on their own ego graph, with seeds = account + login IP.
  A credential-stuffing IP shows up as a smurf-merge / star around the IP, and
  a hijacked account as a fan-out to new IPs.
* **Seq.** The account's last 64 logins: time cycles, gaps, success (masked for
  the analysed login), "IP / UA / ASN changed vs previous login", and "first
  time in window" flags, plus device / browser / os codes. GRU and Transformer.

## Results (run 2026-11-15, seed 7, defaults of `run_all.sh`)

### AML - transaction laundering (test period, about 8.9M txns, 964 positives)

| model | PR-AUC | best F1 | precision / recall @ val threshold |
|---|---|---|---|
| XGBoost (no graph) | 0.939 | 0.860 | 1.00 / 0.65 |
| GraphSAGE | 0.967 | 0.928 | 1.00 / 0.82 |
| GraphSAGE + isomorphism | 0.967 | 0.928 | 1.00 / 0.82 (lambda = 0 chosen: unchanged) |
| GAT | 0.971 | 0.931 | 1.00 / 0.80 |
| **GAT + isomorphism** | **0.987** | **0.972** | **1.00 / 0.90** |
| Seq GRU | 0.982 | 0.964 | 0.95 / 0.96 |
| Seq Transformer | 0.977 | 0.957 | 0.95 / 0.93 |

The isomorphism layer ran on about 0.035-0.065% of test txns (about 1,000 rows).
Gated laundering txns look very different from gated normal ones: they sit in
dense reticular neighbourhoods (complete-reticular matches 1.47 vs 0; local
clustering 0.40 vs 0.03; about 114 vs 1 triangles), and a directed cycle runs
through the seed 83% vs 42% of the time.

### Mule - account mule (out-of-fold, 70 mules / 318,870 accounts)

| model | fold PR-AUC mean +/- std | pooled PR-AUC | ROC-AUC |
|---|---|---|---|
| XGBoost (no graph) | **0.058 +/- 0.045** | 0.033 | 0.736 |
| GraphSAGE | 0.030 +/- 0.029 | 0.024 | 0.916 |
| GraphSAGE + isomorphism | 0.030 +/- 0.029 | 0.012 | 0.916 |
| GAT | 0.036 +/- 0.033 | 0.013 | 0.894 |
| GAT + isomorphism | 0.036 +/- 0.033 | 0.013 | 0.894 |
| Seq GRU | 0.013 +/- 0.013 | 0.005 | 0.891 |
| Seq Transformer | 0.043 +/- 0.055 | 0.027 | 0.926 |

The base rate is 0.00022, so every model is 50-250 times random, but none is
usable yet. With about 14 mules per validation fold, early stopping and the
gate are noisy. The 5% gate held only 4-9 of the 14 test mules per fold, and
the layer chose lambda = 0 in 9 of 10 fold/model runs. Pooled out-of-fold
scores are less comparable across folds (each fold has its own gate band),
so read the fold mean.

### ATO - account takeover (out-of-fold over 2,000,117 successful logins, 140 ATO; reordered timestamps)

| model | fold PR-AUC mean +/- std | pooled PR-AUC | ROC-AUC | recall @ top 0.1% |
|---|---|---|---|---|
| XGBoost (no graph) | **0.469 +/- 0.150** | **0.444** | 0.899 | 0.736 |
| GraphSAGE | 0.410 +/- 0.106 | 0.367 | 0.952 | 0.714 |
| GraphSAGE + isomorphism | 0.417 +/- 0.117 | 0.381 | 0.953 | 0.714 |
| GAT | 0.425 +/- 0.094 | 0.390 | 0.958 | 0.664 |
| GAT + isomorphism | 0.427 +/- 0.093 | 0.389 | 0.958 | 0.664 |
| Seq GRU | 0.357 +/- 0.134 | 0.333 | 0.968 | 0.664 |
| Seq Transformer | 0.360 +/- 0.112 | 0.297 | 0.987 | 0.679 |

* The gate sent about 5% of test logins to the isomorphism layer, and they held
  26-28 of about 28 ATO per fold. The exception is fold 3, where the gate was
  only 0.05-0.08% of logins and held 11-12 of 28.
* Topology does separate gated ATO from gated benign logins, but adds little on
  top of the GNN: validation chose lambda <= 0.25 in 9 of 10 fold/model runs
  (0.75 once).
  The account fans out to many IPs / UAs (smurf_split matches 8.7 vs 3.8; any
  template match 62% vs 38%; seed fan-out 5.3 vs 3.7).
* GNN vs XGBoost depends on the fold: the GNNs win on folds 2-4 and XGBoost on
  folds 0-1, so with 140 positives the gap is within fold noise. The GNNs have
  a clearly higher ROC-AUC (0.95-0.96 vs 0.90).
* GNN hyperparameters (pos-repeat 10, lr 1e-3, dropout 0.3, weight decay 1e-2)
  were chosen from two trials on fold 0, so fold 0 is slightly optimistic.
  The first default (60x positive repeats) memorised the 97 training positives.
