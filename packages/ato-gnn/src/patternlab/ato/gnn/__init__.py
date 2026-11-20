"""Graph neural network for account-takeover detection on the RBA login dataset.

Pipeline (each step is a module under ``atognn.stages`` with its own launch config):

1. ingest         CSV -> integer-coded Parquet store (+ vocabularies)
2. sample         paper-style random subset of successful logins (+ every ATO login), grouped CV folds
3. reorder        (optional) move ATO logins to the middle/end of the account history or make them the first login
4. context        per analysed login: own 90-day history + accounts linked through shared IP/UA in 14 days,
                  plus Freeman-style novelty / popularity and account-behaviour features
5. inspect_graph  build and print / plot a single heterogeneous graph (debugging aid)
6. train          heterogeneous GNN (PyTorch Geometric), cross-validated
7. boost          XGBoost + Gradient Boosting on the tabular features (the paper's models), same folds
8. evaluate       per-fold calibration, soft-voting ensemble, out-of-fold metrics with confidence intervals
"""
