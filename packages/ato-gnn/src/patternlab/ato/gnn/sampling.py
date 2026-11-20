"""Paper-style sampling (random subset of logins) and grouped, stratified cross-validation folds."""

from __future__ import annotations

import numpy as np


def rba_sample(
    labels: np.ndarray,
    eligible: np.ndarray,
    n_rows: int,
    include_all_ato: bool,
    rng: np.random.Generator,
) -> np.ndarray:
    """Positions of a uniform random subset of ``n_rows`` eligible logins (the paper's 2M subset).

    ATO is ~1 in 200k logins, so a purely random 2M subset holds only a handful of positives;
    ``include_all_ato`` adds every eligible ATO login on top of the random draw.
    """
    pool = np.flatnonzero(eligible)
    picked = pool if n_rows <= 0 or n_rows >= len(pool) else rng.choice(pool, size=n_rows, replace=False)
    if include_all_ato:
        picked = np.union1d(picked, np.flatnonzero(labels & eligible))
    return np.sort(picked)


def _group_positive(labels: np.ndarray, groups: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    uniq, inv = np.unique(groups, return_inverse=True)
    positive = np.zeros(len(uniq), dtype=bool)
    positive[inv[labels.astype(bool)]] = True
    return positive, inv


def assign_folds(labels: np.ndarray, groups: np.ndarray, n_folds: int, rng: np.random.Generator) -> np.ndarray:
    """Fold id per row; whole groups go to one fold, stratified on "group has a positive".

    With ``groups`` = user ids no account appears in two folds (its history is part of every graph).
    """
    positive, inv = _group_positive(labels, groups)
    fold = np.zeros(len(positive), dtype=np.int8)
    offset = 0
    for cls in (True, False):
        ids = rng.permutation(np.flatnonzero(positive == cls))
        fold[ids] = (np.arange(len(ids)) + offset) % n_folds
        offset += len(ids)  # continue the round-robin so fold sizes stay balanced
    return fold[inv]


def fold_parts(fold: np.ndarray, inner_val: np.ndarray, k: int) -> dict[str, np.ndarray]:
    """Target indices of the train / val / test parts of CV fold k."""
    test = fold == k
    return {
        "train": np.flatnonzero(~test & ~inner_val),
        "val": np.flatnonzero(~test & inner_val),
        "test": np.flatnonzero(test),
    }


def inner_validation(labels: np.ndarray, groups: np.ndarray, val_size: float, rng: np.random.Generator) -> np.ndarray:
    """Per-row flag: the group is held out from training for calibration / thresholds (stratified)."""
    positive, inv = _group_positive(labels, groups)
    flag = np.zeros(len(positive), dtype=bool)
    for cls in (True, False):
        ids = rng.permutation(np.flatnonzero(positive == cls))
        flag[ids[: int(round(len(ids) * val_size))]] = True
    return flag[inv]
