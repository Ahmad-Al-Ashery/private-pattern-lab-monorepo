"""Ranking metrics for heavily imbalanced, possibly negative-subsampled, evaluation sets.

``weight`` is 1 / sampling rate per row (1 for positives), so weighted metrics
estimate what the model would score on the full population.
"""

from __future__ import annotations

import numpy as np
from sklearn.metrics import average_precision_score, roc_auc_score


def _w(weight, n):
    return np.ones(n) if weight is None else np.asarray(weight, dtype=np.float64)


def alert_budget(score, y, weight=None, budgets=(0.001, 0.005, 0.01)) -> dict[str, float]:
    """Recall and precision when alerting on the top ``b`` share of the population."""

    w = _w(weight, len(y))
    order = np.argsort(-score, kind="stable")
    cw = np.cumsum(w[order])
    cpos = np.cumsum((y[order] == 1).astype(np.float64))
    total_w, total_pos = cw[-1], max(cpos[-1], 1.0)
    out = {}
    for b in budgets:
        k = int(np.searchsorted(cw, b * total_w, side="right"))
        k = max(min(k, len(y)), 1)
        tp = cpos[k - 1]
        tag = f"{b * 100:g}%"
        out[f"recall@{tag}"] = float(tp / total_pos)
        out[f"precision@{tag}"] = float(tp / cw[k - 1])
    return out


def best_f1(score, y, weight=None) -> tuple[float, float]:
    w = _w(weight, len(y))
    order = np.argsort(-score, kind="stable")
    tp = np.cumsum((y[order] == 1) * 1.0)
    fp = np.cumsum((y[order] == 0) * w[order])
    p = tp / np.maximum(tp + fp, 1e-12)
    r = tp / max(tp[-1], 1.0)
    f1 = 2 * p * r / np.maximum(p + r, 1e-12)
    i = int(np.argmax(f1))
    return float(f1[i]), float(score[order][i])


def at_threshold(score, y, thr, weight=None) -> dict[str, float]:
    w = _w(weight, len(y))
    pred = score >= thr
    tp = float(((y == 1) & pred).sum())
    fp = float((w * ((y == 0) & pred)).sum())
    fn = float(((y == 1) & ~pred).sum())
    p = tp / max(tp + fp, 1e-12)
    r = tp / max(tp + fn, 1e-12)
    return {"precision": p, "recall": r, "f1": 2 * p * r / max(p + r, 1e-12), "alerts": tp + fp}


def evaluate(score, y, weight=None, threshold: float | None = None) -> dict[str, float]:
    score = np.asarray(score, dtype=np.float64)
    y = np.asarray(y).astype(np.int64)
    w = _w(weight, len(y))
    out = {
        "n": int(len(y)),
        "positives": int((y == 1).sum()),
        "pr_auc": float(average_precision_score(y, score, sample_weight=w)) if y.any() else float("nan"),
        "roc_auc": float(roc_auc_score(y, score, sample_weight=w)) if 0 < y.sum() < len(y) else float("nan"),
    }
    f1, thr = best_f1(score, y, w)
    out["best_f1"] = f1
    out.update(alert_budget(score, y, w))
    if threshold is not None:
        out.update({f"{k}@val_thr": v for k, v in at_threshold(score, y, threshold, w).items()})
    return out
