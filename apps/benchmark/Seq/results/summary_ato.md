# Sequence benchmark

## ATO (login, reorder timestamps) - out-of-fold metrics

| model | pr_auc | fold_pr_auc_mean | fold_pr_auc_std | roc_auc | best_f1 | recall@0.1% | recall@1% | precision@val_thr | recall@val_thr | f1@val_thr |
|---|---|---|---|---|---|---|---|---|---|---|
| gru | 0.3333 | 0.3565 | 0.1340 | 0.9679 | 0.4493 | 0.6643 | 0.8143 | 0.4054 | 0.3214 | 0.3586 |
| transformer | 0.2972 | 0.3595 | 0.1117 | 0.9865 | 0.4200 | 0.6786 | 0.8286 | 0.3867 | 0.4143 | 0.4000 |

## Run

1229s, args: `{'task': 'ato', 'models': 'gru,transformer', 'epochs': 12, 'patience': 3, 'hidden': 128, 'batch': 512, 'lr': 0.001, 'aml_len': 64, 'mule_len': 256, 'neg_per_epoch': 150000, 'pos_repeat': 4, 'mule_neg_per_epoch': 40000, 'mule_pos_repeat': 40, 'folds': 5, 'ato_len': 64, 'ato_neg_per_epoch': 100000, 'ato_pos_repeat': 10, 'no_reorder': False, 'workers': 16, 'seed': 7}`
