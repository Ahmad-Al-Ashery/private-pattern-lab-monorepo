"""Scores -> metrics. Weighted versions of the paper metrics (benign logins may be subsampled and carry
inverse-probability weights), out-of-fold reports with per-fold calibration / thresholds, soft voting
with other models, and the GTEval-style instruction / structure report."""

from __future__ import annotations

import numpy as np
import polars as pl
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score, roc_curve

from patternlab.ato.gnn.metrics import PlattCalibrator, fpr_threshold, youden_threshold

from .constants import ABLATIONS


def _both(y: np.ndarray) -> bool:
    return 0 < y.sum() < len(y)


def weighted_ranking(y: np.ndarray, p: np.ndarray, w: np.ndarray) -> dict:
    if not _both(y):
        return {"roc_auc": float("nan"), "pr_auc": float("nan"), "eer": float("nan")}
    fpr, tpr, _ = roc_curve(y, p, sample_weight=w)
    i = int(np.nanargmin(np.abs((1 - tpr) - fpr)))
    return {
        "roc_auc": float(roc_auc_score(y, p, sample_weight=w)),
        "pr_auc": float(average_precision_score(y, p, sample_weight=w)),
        "eer": float((fpr[i] + 1 - tpr[i]) / 2),
    }


def weighted_bootstrap(y: np.ndarray, p: np.ndarray, w: np.ndarray, reps: int, seed: int = 0) -> dict:
    """95% CI of ROC-AUC / PR-AUC by resampling the positives; weighted negatives are kept fixed."""
    pos = np.sort(p[y == 1])
    order = np.argsort(p[y == 0])
    neg, neg_w = p[y == 0][order], w[y == 0][order]
    if pos.size == 0 or neg.size == 0 or reps <= 0:
        return {}
    cum = np.r_[0.0, np.cumsum(neg_w)]
    total = cum[-1]
    left = cum[np.searchsorted(neg, pos, "left")]
    right = cum[np.searchsorted(neg, pos, "right")]
    below = (left + right) / (2 * total)
    neg_above = total - left
    draw = np.random.default_rng(seed).integers(0, pos.size, size=(reps, pos.size))
    counts = np.bincount((draw + pos.size * np.arange(reps)[:, None]).ravel(), minlength=reps * pos.size)
    at_or_above = counts.reshape(reps, pos.size)[:, ::-1].cumsum(1)[:, ::-1]
    r = np.take_along_axis(at_or_above, np.searchsorted(pos, pos, "left")[draw], axis=1)
    auc = below[draw].mean(1)
    ap = (r / (r + neg_above[draw])).mean(1)
    return {
        "roc_auc_ci": [float(np.quantile(auc, 0.025)), float(np.quantile(auc, 0.975))],
        "pr_auc_ci": [float(np.quantile(ap, 0.025)), float(np.quantile(ap, 0.975))],
    }


def weighted_best_f1_threshold(y: np.ndarray, p: np.ndarray, w: np.ndarray) -> float:
    if not _both(y):
        return 0.5
    precision, recall, thr = precision_recall_curve(y, p, sample_weight=w)
    f1 = 2 * precision[:-1] * recall[:-1] / np.maximum(precision[:-1] + recall[:-1], 1e-12)
    return float(thr[int(np.argmax(f1))])


def weighted_binary(y: np.ndarray, pred: np.ndarray, w: np.ndarray) -> dict:
    y, pred = y.astype(bool), pred.astype(bool)
    tp, fp = float(w[pred & y].sum()), float(w[pred & ~y].sum())
    tn, fn = float(w[~pred & ~y].sum()), float(w[~pred & y].sum())
    precision = tp / max(tp + fp, 1e-12)
    recall = tp / max(tp + fn, 1e-12)
    denom = np.sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn))
    n = tp + fp + tn + fn
    return {
        "accuracy": (tp + tn) / max(n, 1e-12),
        "precision": precision,
        "recall": recall,
        "f1": 2 * precision * recall / max(precision + recall, 1e-12),
        "mcc": float((tp * tn - fp * fn) / denom) if denom > 0 else 0.0,
        "fpr": fp / max(fp + tn, 1e-12),
        "alerts_per_10k": 1e4 * (tp + fp) / max(n, 1e-12),
        "tp": round(tp), "fp": round(fp), "tn": round(tn), "fn": round(fn),
    }


def weighted_bands(y: np.ndarray, p: np.ndarray, w: np.ndarray, thresholds: list[float]) -> list[dict]:
    edges = [0.0, *sorted(thresholds), 1.0]
    band = np.clip(np.searchsorted(edges, p, side="right") - 1, 0, len(edges) - 2)
    return [
        {
            "band": f"[{edges[b]:.2f}, {edges[b + 1]:.2f}{']' if b == len(edges) - 2 else ')'}",
            "n": round(float(w[band == b].sum())),
            "n_ato": int(y[band == b].sum()),
            "n_benign": round(float(w[(band == b) & (y == 0)].sum())),
        }
        for b in range(len(edges) - 1)
    ]


def calibrate_folds(frame: pl.DataFrame, score_col: str) -> tuple[np.ndarray, dict[int, PlattCalibrator]]:
    """Balanced Platt calibration per fold, fitted on that fold's val rows; returns probabilities for all rows."""
    prob = np.zeros(frame.height)
    calibrators = {}
    folds, parts = frame["fold"].to_numpy(), frame["part"].to_numpy()
    scores, labels = frame[score_col].to_numpy(), frame["label"].to_numpy()
    for k in np.unique(folds):
        val = (folds == k) & (parts == "val")
        calibrators[int(k)] = cal = PlattCalibrator().fit(scores[val], labels[val])
        rows = folds == k
        prob[rows] = cal(scores[rows])
    return prob, calibrators


def oof_report(frame: pl.DataFrame, prob: np.ndarray, name: str, fprs: list[float], risk_thresholds: list[float],
               bootstrap: int) -> dict:
    """Thresholds chosen per fold on val, applied to that fold's test rows; test rows pooled over folds.

    ``frame`` needs: fold, part (val/test), label, weight, scenario.
    """
    folds, parts = frame["fold"].to_numpy(), frame["part"].to_numpy()
    y, w = frame["label"].to_numpy().astype(int), frame["weight"].to_numpy()
    test = parts == "test"
    preds: dict[str, np.ndarray] = {}
    chosen: dict[str, list[float]] = {}
    for k in np.unique(folds):
        val, tst = (folds == k) & (parts == "val"), (folds == k) & test
        thresholds = {
            "youden": youden_threshold(y[val], prob[val]),
            "best_f1": weighted_best_f1_threshold(y[val], prob[val], w[val]),
            **{f"fpr_{f:g}": fpr_threshold(y[val], prob[val], f) for f in fprs},
        }
        for key, thr in thresholds.items():
            preds.setdefault(key, np.zeros(len(y), dtype=bool))[tst] = prob[tst] >= thr
            chosen.setdefault(key, []).append(thr)

    yt, pt, wt, ft = y[test], prob[test], w[test], folds[test]
    report = {"model": name, "n_scored": int(test.sum()), "n_population": round(float(wt.sum())), "n_ato": int(yt.sum()),
              **weighted_ranking(yt, pt, wt), **weighted_bootstrap(yt, pt, wt, bootstrap)}
    per_fold = [weighted_ranking(yt[ft == k], pt[ft == k], wt[ft == k]) for k in np.unique(ft)]
    for key in ("roc_auc", "pr_auc"):
        values = np.array([m[key] for m in per_fold])
        report[f"{key}_fold_mean"], report[f"{key}_fold_std"] = float(np.nanmean(values)), float(np.nanstd(values))
    for key, pred in preds.items():
        report[f"at_{key}"] = {"threshold_mean": float(np.mean(chosen[key])), **weighted_binary(yt, pred[test], wt)}
    report["risk_bands"] = weighted_bands(yt, pt, wt, risk_thresholds)
    scenario = frame["scenario"].fill_null("original").to_numpy()[test]
    report["scenarios"] = [
        {
            "scenario": s,
            "n_ato": int(((yt == 1) & (scenario == s)).sum()),
            **{f"recall_at_{k}": float(preds[k][test][(yt == 1) & (scenario == s)].mean()) for k in ("youden", *[f"fpr_{f:g}" for f in fprs])},
            "roc_auc": weighted_ranking(yt[((yt == 1) & (scenario == s)) | (yt == 0)],
                                        pt[((yt == 1) & (scenario == s)) | (yt == 0)],
                                        wt[((yt == 1) & (scenario == s)) | (yt == 0)])["roc_auc"],
        }
        for s in sorted(set(scenario[yt == 1]))
    ]
    return report


def comparison_table(reports: dict[str, dict], fprs: list[float]) -> pl.DataFrame:
    rows = []
    for name, r in reports.items():
        rows.append({
            "model": name,
            "roc_auc": r["roc_auc"],
            "roc_auc_95ci": "[{:.3f}, {:.3f}]".format(*r.get("roc_auc_ci", [np.nan, np.nan])),
            "pr_auc": r["pr_auc"],
            "pr_auc_95ci": "[{:.3f}, {:.3f}]".format(*r.get("pr_auc_ci", [np.nan, np.nan])),
            "eer": r["eer"],
            **{f"recall@fpr_{f:g}": r[f"at_fpr_{f:g}"]["recall"] for f in fprs},
            "f1@best_f1": r["at_best_f1"]["f1"],
            "mcc@best_f1": r["at_best_f1"]["mcc"],
            "recall@youden": r["at_youden"]["recall"],
            "alerts/10k@youden": r["at_youden"]["alerts_per_10k"],
        })
    return pl.DataFrame(rows)


def attach_external(frame: pl.DataFrame, path, name: str) -> pl.DataFrame:
    """Join another model's out-of-fold scores (target, fold, part, score) onto our scored rows."""
    other = pl.read_parquet(path).select("target", "part", pl.col("fold").alias("other_fold"), pl.col("score").alias(f"score_{name}"))
    joined = frame.join(other, on=["target", "part"], how="left", maintain_order="left")
    if joined[f"score_{name}"].null_count():
        raise ValueError(f"{path}: {joined[f'score_{name}'].null_count()} scored logins missing (different sample?)")
    if (joined["other_fold"] != joined["fold"].cast(joined["other_fold"].dtype)).any():
        raise ValueError(f"{path}: fold assignment differs from this context (different sample / folds)")
    return joined.drop("other_fold")


def gteval_report(scores: pl.DataFrame) -> pl.DataFrame:
    """Per instruction / structure variant on the GTEval subsample, compared with the original instruction.
    ``scores`` needs: variant, target, label, weight, prob (per-fold calibrated), decision, label_mass.

    roc_auc / pr_auc     ranking quality under the variant (reverse uses the reversed answer words, so a
                         model that ignores the instruction falls below 0.5)
    agreement            share of logins whose ATO decision (per-fold Youden threshold of the original
                         instruction) is unchanged; low for rephrasing = over-sensitive
    rank_corr            Spearman correlation of scores with the original instruction
    label_mass           probability mass on the two answer words; for random instructions an
                         instruction-following model should put little mass there
    """
    base = scores.filter(pl.col("variant") == "original").select("target", pl.col("prob").alias("prob_original"),
                                                                 pl.col("decision").alias("decision_original"))
    rows = []
    for variant in scores["variant"].unique(maintain_order=True):
        v = scores.filter(pl.col("variant") == variant).join(base, on="target", how="inner")
        y, p, w = v["label"].to_numpy(), v["prob"].to_numpy(), v["weight"].to_numpy()
        ranking = weighted_ranking(y, p, w)
        rank_corr = pl.DataFrame({"a": p, "b": v["prob_original"].to_numpy()}).select(
            pl.corr("a", "b", method="spearman")).item()
        rows.append({
            "variant": variant,
            "probe": "structure" if variant in ABLATIONS else "instruction",
            "n_scored": v.height,
            "roc_auc": ranking["roc_auc"],
            "pr_auc": ranking["pr_auc"],
            "agreement": float((v["decision"] == v["decision_original"]).mean()),
            "rank_corr": rank_corr,
            "label_mass": float(v["label_mass"].mean()),
        })
    table = pl.DataFrame(rows)
    original = table.filter(pl.col("variant") == "original")
    if original.height:
        table = table.with_columns((pl.col("roc_auc") - original["roc_auc"][0]).alias("delta_roc_auc"))
    return table
