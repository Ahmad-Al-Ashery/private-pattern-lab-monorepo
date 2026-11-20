# Sequence benchmark

## AML (transaction) - test metrics

| model | pr_auc | roc_auc | best_f1 | recall@0.1% | precision@0.1% | recall@1% | precision@1% | precision@val_thr | recall@val_thr | f1@val_thr |
|---|---|---|---|---|---|---|---|---|---|---|
| gru | 0.9817 | 0.9979 | 0.9640 | 0.9896 | 0.1080 | 0.9979 | 0.0109 | 0.9542 | 0.9575 | 0.9558 |
| transformer | 0.9765 | 0.9981 | 0.9573 | 0.9927 | 0.1083 | 0.9979 | 0.0109 | 0.9529 | 0.9284 | 0.9405 |

## Mule (account) - out-of-fold metrics

| model | pr_auc | fold_pr_auc_mean | fold_pr_auc_std | roc_auc | best_f1 | recall@0.1% | recall@1% | precision@val_thr | recall@val_thr | f1@val_thr |
|---|---|---|---|---|---|---|---|---|---|---|
| gru | 0.0046 | 0.0126 | 0.0131 | 0.8913 | 0.0417 | 0.0571 | 0.2143 | 0.0171 | 0.0857 | 0.0286 |
| transformer | 0.0274 | 0.0428 | 0.0551 | 0.9257 | 0.0674 | 0.0714 | 0.2429 | 0.0526 | 0.0286 | 0.0370 |

## Run

1846s, args: `{'task': 'aml,mule', 'models': 'gru,transformer', 'epochs': 12, 'patience': 3, 'hidden': 128, 'batch': 512, 'lr': 0.001, 'aml_len': 64, 'mule_len': 256, 'neg_per_epoch': 150000, 'pos_repeat': 4, 'mule_neg_per_epoch': 40000, 'mule_pos_repeat': 40, 'folds': 5, 'workers': 16, 'seed': 7}`
