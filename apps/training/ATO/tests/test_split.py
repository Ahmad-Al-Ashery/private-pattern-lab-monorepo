import numpy as np

from patternlab.ato.gnn.sampling import assign_folds, fold_parts, inner_validation
from tools.split_jsonl import select


def _synthetic(n_users=400, seed=0):
    rng = np.random.default_rng(seed)
    users = rng.integers(0, n_users, 5000)
    labels = np.zeros(len(users), dtype=np.int8)
    labels[rng.choice(len(users), 60, replace=False)] = 1
    return users, labels, rng


def test_fold_parts_partition_every_fold_without_account_leaks():
    users, labels, rng = _synthetic()
    fold = assign_folds(labels, users, 5, rng)
    inner_val = inner_validation(labels, users, 0.1, rng)
    for k in range(5):
        parts = fold_parts(fold, inner_val, k)
        joined = np.concatenate(list(parts.values()))
        assert len(joined) == len(users) and len(np.unique(joined)) == len(users)
        u = {name: set(users[ids]) for name, ids in parts.items()}
        assert not (u["train"] & u["test"]) and not (u["val"] & u["test"]) and not (u["train"] & u["val"])
        assert labels[parts["test"]].sum() > 0


def test_folds_are_stratified():
    users, labels, rng = _synthetic()
    fold = assign_folds(labels, users, 5, rng)
    positive_users = np.unique(users[labels == 1])
    per_fold = [len(np.intersect1d(np.unique(users[fold == k]), positive_users)) for k in range(5)]
    assert max(per_fold) - min(per_fold) <= 1


def test_jsonl_selection_keeps_positives_and_caps_negatives():
    users, labels, _ = _synthetic()
    ids = np.arange(len(labels))
    picked = select(ids, labels, 100, np.random.default_rng(1))
    assert labels[picked].sum() == labels.sum()
    assert (labels[picked] == 0).sum() == 100
    assert np.array_equal(picked, select(ids, labels, 100, np.random.default_rng(1)))
    assert len(select(ids, labels, 0, np.random.default_rng(1))) == len(ids)
