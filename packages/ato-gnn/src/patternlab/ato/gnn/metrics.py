"""Paper metrics (accuracy, precision, recall, F1, MCC, EER, ROC-AUC, Youden threshold, risk bands) plus
the ones that matter at ~1 ATO per 15k logins: PR-AUC, recall at a fixed false-positive rate,
bootstrap confidence intervals, and Platt calibration."""

from __future__ import annotations

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score, roc_curve


def _both_classes(y: np.ndarray) -> bool:
    return len(np.unique(y)) == 2


def sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -50, 50)))


def ranking_metrics(y: np.ndarray, p: np.ndarray) -> dict:
    if not _both_classes(y):
        return {"roc_auc": float("nan"), "pr_auc": float("nan"), "eer": float("nan")}
    fpr, tpr, _ = roc_curve(y, p)
    fnr = 1.0 - tpr
    i = int(np.nanargmin(np.abs(fnr - fpr)))
    return {
        "roc_auc": float(roc_auc_score(y, p)),
        "pr_auc": float(average_precision_score(y, p)),
        "eer": float((fpr[i] + fnr[i]) / 2),
    }


def youden_threshold(y: np.ndarray, p: np.ndarray) -> float:
    if not _both_classes(y):
        return 0.5
    fpr, tpr, thr = roc_curve(y, p)
    return float(np.clip(thr[int(np.argmax(tpr - fpr))], 0.0, 1.0))


def best_f1_threshold(y: np.ndarray, p: np.ndarray) -> float:
    if not _both_classes(y):
        return 0.5
    precision, recall, thr = precision_recall_curve(y, p)
    f1 = 2 * precision[:-1] * recall[:-1] / np.maximum(precision[:-1] + recall[:-1], 1e-12)
    return float(thr[int(np.argmax(f1))])


def fpr_threshold(y: np.ndarray, p: np.ndarray, fpr: float) -> float:
    """Smallest score threshold whose false-positive rate on (y, p) is <= fpr."""
    negatives = np.sort(p[y == 0])
    if negatives.size == 0:
        return 0.5
    k = int(np.floor(fpr * negatives.size))  # negatives allowed above the threshold
    return float(np.nextafter(negatives[-k - 1], np.inf)) if k < negatives.size else float(negatives[0])


def binary_metrics(y: np.ndarray, pred: np.ndarray) -> dict:
    y = y.astype(bool)
    pred = pred.astype(bool)
    tp = int((pred & y).sum())
    fp = int((pred & ~y).sum())
    tn = int((~pred & ~y).sum())
    fn = int((~pred & y).sum())
    precision = tp / max(tp + fp, 1)
    recall = tp / max(tp + fn, 1)
    denom = np.sqrt(float(tp + fp) * (tp + fn) * (tn + fp) * (tn + fn))
    return {
        "accuracy": (tp + tn) / max(len(y), 1),
        "precision": precision,
        "recall": recall,
        "f1": 2 * precision * recall / max(precision + recall, 1e-12),
        "mcc": float((tp * tn - fp * fn) / denom) if denom > 0 else 0.0,
        "fpr": fp / max(fp + tn, 1),
        "alerts_per_10k": 1e4 * (tp + fp) / max(len(y), 1),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
    }


def bootstrap_ci(y: np.ndarray, p: np.ndarray, reps: int = 2000, seed: int = 0, level: float = 0.95) -> dict:
    """CI of ROC-AUC and PR-AUC by resampling the positives (negatives are ~10^6 and kept fixed;
    with a few dozen positives their resampling dominates the variance by orders of magnitude)."""
    pos = np.sort(p[y == 1])
    neg = np.sort(p[y == 0])
    if pos.size == 0 or neg.size == 0:
        return {}
    # per positive: share of negatives scored below (ties count half) and negatives scored at or above
    below = (np.searchsorted(neg, pos, "left") + np.searchsorted(neg, pos, "right")) / (2 * neg.size)
    neg_above = neg.size - np.searchsorted(neg, pos, "left")
    rng = np.random.default_rng(seed)
    draw = rng.integers(0, pos.size, size=(reps, pos.size))
    auc = below[draw].mean(1)
    # average precision of a resample = mean over its positives of precision at their score, where
    # precision counts every resampled positive and every negative scored >= it (sklearn's tie handling)
    counts = np.bincount((draw + pos.size * np.arange(reps)[:, None]).ravel(), minlength=reps * pos.size)
    at_or_above = counts.reshape(reps, pos.size)[:, ::-1].cumsum(1)[:, ::-1]  # drawn positives with index >= i
    tie_start = np.searchsorted(pos, pos, "left")
    r = np.take_along_axis(at_or_above, tie_start[draw], axis=1)
    ap = (r / (r + neg_above[draw])).mean(1)
    lo, hi = (1 - level) / 2, 1 - (1 - level) / 2
    return {
        "roc_auc_ci": [float(np.quantile(auc, lo)), float(np.quantile(auc, hi))],
        "pr_auc_ci": [float(np.quantile(ap, lo)), float(np.quantile(ap, hi))],
    }


def risk_bands(y: np.ndarray, p: np.ndarray, thresholds: list[float]) -> list[dict]:
    """Logins per risk band (e.g. allow / step-up / deny), as in the paper's threshold analysis."""
    edges = [0.0, *sorted(thresholds), 1.0]
    band = np.clip(np.searchsorted(edges, p, side="right") - 1, 0, len(edges) - 2)
    out = []
    for b in range(len(edges) - 1):
        m = band == b
        out.append(
            {
                "band": f"[{edges[b]:.2f}, {edges[b + 1]:.2f}{']' if b == len(edges) - 2 else ')'}",
                "n": int(m.sum()),
                "n_ato": int(y[m].sum()),
                "n_benign": int((1 - y[m]).sum()),
            }
        )
    return out


class PlattCalibrator:
    """Logistic calibration of a score, fitted with balanced class weights.

    Balanced weights make the output a probability under a 50/50 prior: comparable between models
    (needed for soft voting) and spread over [0, 1] so the paper's 0.3 / 0.5 / 0.7 bands mean something.
    """

    def __init__(self) -> None:
        self.a, self.b = 1.0, 0.0

    def fit(self, score: np.ndarray, y: np.ndarray) -> "PlattCalibrator":
        if _both_classes(y):
            lr = LogisticRegression(C=1e4, class_weight="balanced", max_iter=1000)
            lr.fit(score.reshape(-1, 1), y.astype(int))
            self.a, self.b = float(lr.coef_[0, 0]), float(lr.intercept_[0])
        return self

    def __call__(self, score: np.ndarray) -> np.ndarray:
        return sigmoid(self.a * score + self.b)
