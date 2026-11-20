# Mule benchmark - account mule detection

## Data

318,870 labelled accounts, 70 mules in 27 rings. 5-fold StratifiedGroupKFold by ring; metrics are out-of-fold over every labelled account.

## Out-of-fold metrics

| model | pr_auc | fold_pr_auc_mean | fold_pr_auc_std | roc_auc | best_f1 | recall@0.1% | recall@1% | precision@val_thr | recall@val_thr | f1@val_thr |
|---|---|---|---|---|---|---|---|---|---|---|
| sage | 0.0241 | 0.0298 | 0.0289 | 0.9163 | 0.0659 | 0.0857 | 0.2000 | 0.0476 | 0.0143 | 0.0220 |
| gat | 0.0129 | 0.0364 | 0.0333 | 0.8942 | 0.0777 | 0.1000 | 0.2000 | 0.0385 | 0.0286 | 0.0328 |
| sage + isomorphism | 0.0115 | 0.0298 | 0.0290 | 0.9162 | 0.0619 | 0.0857 | 0.2000 | 0.0769 | 0.0143 | 0.0241 |
| gat + isomorphism | 0.0129 | 0.0364 | 0.0333 | 0.8944 | 0.0777 | 0.1000 | 0.1857 | 0.0385 | 0.0286 | 0.0328 |
| xgboost (no graph) | 0.0326 | 0.0584 | 0.0452 | 0.7364 | 0.0870 | 0.1714 | 0.3714 | 0.0480 | 0.0857 | 0.0615 |

## Doubt gate + isomorphism layer

- fold0-sage: tau=0.0064, test gated 3,166/63,774 accounts holding 6/14 mules, lambda=0.0
- fold0-gat: tau=0.0000, test gated 3,243/63,774 accounts holding 4/14 mules, lambda=0.0
- fold1-sage: tau=0.0000, test gated 3,217/63,774 accounts holding 5/14 mules, lambda=0.0
- fold1-gat: tau=0.0000, test gated 3,059/63,774 accounts holding 7/14 mules, lambda=0.0
- fold2-sage: tau=0.0000, test gated 3,026/63,774 accounts holding 7/14 mules, lambda=2.0
- fold2-gat: tau=0.0000, test gated 3,204/63,774 accounts holding 5/14 mules, lambda=0.0
- fold3-sage: tau=0.0000, test gated 3,287/63,774 accounts holding 9/14 mules, lambda=0.0
- fold3-gat: tau=0.0001, test gated 3,281/63,774 accounts holding 9/14 mules, lambda=0.0
- fold4-sage: tau=0.0213, test gated 3,144/63,774 accounts holding 8/14 mules, lambda=0.0
- fold4-gat: tau=0.0544, test gated 3,074/63,774 accounts holding 9/14 mules, lambda=0.0

## Run

482s, args: `{'models': 'sage,gat', 'folds': 5, 'epochs': 15, 'patience': 4, 'hidden': 128, 'batch': 1024, 'neighbors': '15,10', 'neg_per_epoch': 40000, 'pos_repeat': 40, 'lr': 0.002, 'iso_window_days': 90.0, 'iso_train_neg': 5000, 'workers': 16, 'seed': 7, 'skip_xgb': False}`
