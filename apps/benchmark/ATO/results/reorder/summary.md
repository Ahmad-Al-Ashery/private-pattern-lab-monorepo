# ATO benchmark - account takeover (reorder timestamps)

## Data

2,000,117 successful logins scored out-of-fold, 140 ATO; folds [0, 1, 2, 3, 4] (same sample and user-grouped folds as training/ATO). Excluded columns: Round-Trip Time, Country, Region, City, Is Attack IP. IP / ASN are opaque nodes (connections only).

## Out-of-fold metrics

| model | pr_auc | fold_pr_auc_mean | fold_pr_auc_std | roc_auc | best_f1 | recall@0.1% | recall@1% | precision@val_thr | recall@val_thr | f1@val_thr |
|---|---|---|---|---|---|---|---|---|---|---|
| sage | 0.3670 | 0.4101 | 0.1059 | 0.9524 | 0.4275 | 0.7143 | 0.7929 | 0.4909 | 0.3857 | 0.4320 |
| gat | 0.3896 | 0.4249 | 0.0936 | 0.9576 | 0.4820 | 0.6643 | 0.7643 | 0.5130 | 0.4214 | 0.4627 |
| sage + isomorphism | 0.3805 | 0.4174 | 0.1173 | 0.9531 | 0.4261 | 0.7143 | 0.7929 | 0.4667 | 0.4000 | 0.4308 |
| gat + isomorphism | 0.3894 | 0.4270 | 0.0930 | 0.9577 | 0.4806 | 0.6643 | 0.7500 | 0.5385 | 0.4000 | 0.4590 |
| xgboost (no graph) | 0.4439 | 0.4692 | 0.1496 | 0.8990 | 0.5199 | 0.7357 | 0.7500 | 0.5833 | 0.3500 | 0.4375 |

## Doubt gate + isomorphism layer

- fold0-sage: tau=0.0000, test gated 19,518 (4.89%) holding 26/28 ATO; topology scorer fit on 5097 gated train logins (97 ATO); lambda=0.0
- fold0-gat: tau=0.0000, test gated 19,686 (4.93%) holding 26/28 ATO; topology scorer fit on 5097 gated train logins (97 ATO); lambda=0.0
- fold1-sage: tau=0.0008, test gated 20,594 (5.13%) holding 28/28 ATO; topology scorer fit on 5098 gated train logins (98 ATO); lambda=0.0
- fold1-gat: tau=0.0025, test gated 20,459 (5.10%) holding 28/28 ATO; topology scorer fit on 5098 gated train logins (98 ATO); lambda=0.1
- fold2-sage: tau=0.0000, test gated 20,614 (5.15%) holding 26/29 ATO; topology scorer fit on 5102 gated train logins (102 ATO); lambda=0.25
- fold2-gat: tau=0.0000, test gated 20,473 (5.12%) holding 26/29 ATO; topology scorer fit on 5102 gated train logins (102 ATO); lambda=0.0
- fold3-sage: tau=0.0432, test gated 313 (0.08%) holding 12/28 ATO; topology scorer fit on 1160 gated train logins (101 ATO); lambda=0.0
- fold3-gat: tau=0.2299, test gated 201 (0.05%) holding 11/28 ATO; topology scorer fit on 758 gated train logins (100 ATO); lambda=0.1
- fold4-sage: tau=0.0000, test gated 20,302 (5.08%) holding 26/27 ATO; topology scorer fit on 5101 gated train logins (101 ATO); lambda=0.75
- fold4-gat: tau=0.0000, test gated 20,399 (5.10%) holding 27/27 ATO; topology scorer fit on 5101 gated train logins (101 ATO); lambda=0.1

## Topology profile of gated logins (mean)

| feature | ATO | benign |
|---|---|---|
| iso_d_chain | 0.1543 | 0.1381 |
| iso_d_smurf_split | 0.1243 | 0.1549 |
| iso_d_smurf_merge | 0.2468 | 0.2079 |
| iso_d_parallel | 0.2252 | 0.2073 |
| iso_d_star | 0.217 | 0.2232 |
| iso_d_reticular_incomplete | 0.1619 | 0.151 |
| iso_d_cycle | 0.2199 | 0.2048 |
| iso_d_reticular_complete | 0.4949 | 0.4823 |
| iso_d_tree | 0.1605 | 0.1573 |
| iso_match_chain | 0.0 | 0.0 |
| iso_match_smurf_split | 8.6522 | 3.796 |
| iso_match_smurf_merge | 0.0145 | 0.4967 |
| iso_match_parallel | 0.029 | 0.1325 |
| iso_match_star | 0.0 | 0.0 |
| iso_match_reticular_incomplete | 0.0 | 0.0 |
| iso_match_cycle | 0.0 | 0.0 |
| iso_match_reticular_complete | 0.0 | 0.0 |
| iso_match_tree | 0.0 | 0.0 |
| iso_best_distance | 0.098 | 0.0968 |
| iso_any_match | 0.6159 | 0.376 |
| iso_local_nodes | 39.7174 | 36.306 |
| iso_local_edges | 47.471 | 42.778 |
| iso_local_triangles | 0.0 | 0.0 |
| iso_local_clustering | 0.0 | 0.0 |
| iso_cycle_through_seed | 0.0 | 0.0 |
| iso_reciprocity | 0.0 | 0.0 |
| iso_seed_fan_out | 5.3116 | 3.7216 |
| iso_seed_fan_in | 0.0 | 0.0 |
| iso_subgraphs_tested | 224.7029 | 226.497 |

## Run

1240s, args: `{'models': 'sage,gat', 'folds': '0,1,2,3,4', 'epochs': 15, 'patience': 5, 'hidden': 128, 'batch': 512, 'neg_per_epoch': 100000, 'pos_repeat': 10, 'lr': 0.001, 'dropout': 0.3, 'weight_decay': 0.01, 'iso_train_neg': 5000, 'workers': 16, 'seed': 42, 'no_reorder': False, 'skip_xgb': False}`
