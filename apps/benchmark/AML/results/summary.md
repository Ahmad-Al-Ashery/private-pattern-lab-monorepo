# AML benchmark - transaction laundering

## Data

Targets (rows, positives): {train: 401945/1945, val: 200599/599, test: 200964/964}. Negatives are uniform samples; metrics are weighted by 1/sampling-rate so precision and alert-budget numbers estimate the full population.

## Test metrics

| model | pr_auc | roc_auc | best_f1 | recall@0.1% | precision@0.1% | recall@1% | precision@1% | precision@val_thr | recall@val_thr | f1@val_thr |
|---|---|---|---|---|---|---|---|---|---|---|
| sage | 0.9671 | 0.9997 | 0.9281 | 0.9907 | 0.1081 | 0.9979 | 0.0109 | 1.0000 | 0.8174 | 0.8995 |
| gat | 0.9707 | 0.9997 | 0.9309 | 0.9959 | 0.1086 | 0.9979 | 0.0109 | 1.0000 | 0.8039 | 0.8913 |
| xgboost (no graph) | 0.9388 | 1.0000 | 0.8597 | 1.0000 | 0.1090 | 1.0000 | 0.0109 | 1.0000 | 0.6546 | 0.7912 |
| sage + isomorphism | 0.9671 | 0.9997 | 0.9281 | 0.9907 | 0.1081 | 0.9979 | 0.0109 | 1.0000 | 0.8174 | 0.8995 |
| gat + isomorphism | 0.9868 | 0.9997 | 0.9723 | 0.9959 | 0.1086 | 0.9979 | 0.0109 | 1.0000 | 0.9004 | 0.9476 |

## Doubt gate + isomorphism layer

- **sage**: tau=0.0014; test gated 1,062 rows (0.06% of population) holding 954 of 964 positives; topology scorer fitted on 2,374 gated train txns (1945 positive); lambda=0.0 (val gated AP by lambda: {'0.0': 0.9044, '0.1': 0.9066, '0.25': 0.907, '0.5': 0.9052, '0.75': 0.9047, '1.0': 0.9004, '1.5': 0.8892, '2.0': 0.8688})
- **gat**: tau=0.6987; test gated 1,007 rows (0.03% of population) holding 959 of 964 positives; topology scorer fitted on 2,086 gated train txns (1945 positive); lambda=0.25 (val gated AP by lambda: {'0.0': 0.9239, '0.1': 0.9299, '0.25': 0.9353, '0.5': 0.9333, '0.75': 0.9259, '1.0': 0.9158, '1.5': 0.8852, '2.0': 0.8582})

## Topology profile of gated test transactions (mean)

| feature | laundering | normal |
|---|---|---|
| iso_d_chain | 0.1783 | 0.0624 |
| iso_d_smurf_split | 0.1868 | 0.0711 |
| iso_d_smurf_merge | 0.2466 | 0.105 |
| iso_d_parallel | 0.1796 | 0.1513 |
| iso_d_star | 0.276 | 0.1004 |
| iso_d_reticular_incomplete | 0.301 | 0.1169 |
| iso_d_cycle | 0.2046 | 0.1299 |
| iso_d_reticular_complete | 0.2165 | 0.4296 |
| iso_d_tree | 0.273 | 0.0723 |
| iso_match_chain | 0.0073 | 0.2583 |
| iso_match_smurf_split | 0.6903 | 1.5 |
| iso_match_smurf_merge | 0.6131 | 1.4667 |
| iso_match_parallel | 0.0 | 0.0 |
| iso_match_star | 0.0052 | 0.325 |
| iso_match_reticular_incomplete | 0.0 | 0.0 |
| iso_match_cycle | 0.0 | 0.0 |
| iso_match_reticular_complete | 1.4692 | 0.0 |
| iso_match_tree | 0.0 | 0.0417 |
| iso_best_distance | 0.0289 | 0.0289 |
| iso_any_match | 0.5036 | 0.4 |
| iso_local_nodes | 23.9572 | 24.0 |
| iso_local_edges | 77.4964 | 27.225 |
| iso_local_triangles | 114.122 | 1.15 |
| iso_local_clustering | 0.397 | 0.0303 |
| iso_cycle_through_seed | 0.8279 | 0.4167 |
| iso_reciprocity | 0.4963 | 0.1467 |
| iso_seed_fan_out | 8.8081 | 7.325 |
| iso_seed_fan_in | 7.2565 | 3.9667 |
| iso_subgraphs_tested | 287.5287 | 288.0 |

## Run

290s, args: `{'models': 'sage,gat', 'epochs': 12, 'patience': 3, 'hidden': 128, 'batch': 1024, 'neighbors': '15,10', 'neg_per_epoch': 150000, 'pos_repeat': 4, 'lr': 0.002, 'workers': 16, 'seed': 7, 'skip_xgb': False, 'iso_train_neg': 20000}`
