"""Step 8: calibrate, soft-vote and score every model on the out-of-fold test predictions.

Per fold, each model's scores are Platt-calibrated on that fold's inner-validation part and the decision
thresholds (Youden, best F1, fixed false-positive rates) are chosen there too, then applied unchanged to
the fold's test part. The paper's soft-voting ensemble averages the calibrated probabilities.
All folds' test parts are pooled, so every analysed ATO login is scored exactly once, by a model that
never saw its account.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import numpy as np
import polars as pl

from ..config import CONTEXT_DIR, EVAL_DIR, MODELS_DIR
from ..metrics import (
    PlattCalibrator,
    best_f1_threshold,
    binary_metrics,
    bootstrap_ci,
    fpr_threshold,
    ranking_metrics,
    risk_bands,
    youden_threshold,
)
from ..utils import setup_logging, write_json

log = logging.getLogger(__name__)


def _load_scores(models_dir: Path, names: list[str]) -> pl.DataFrame:
    wide = None
    for name in names:
        frame = pl.read_parquet(models_dir / name / "predictions.parquet").rename({"score": f"score_{name}"})
        wide = frame if wide is None else wide.join(frame, on=["target", "fold", "part"], how="inner")
    return wide.sort("target", "fold", "part")


def _thresholds(y: np.ndarray, p: np.ndarray, fprs: list[float]) -> dict[str, float]:
    out = {"youden": youden_threshold(y, p), "best_f1": best_f1_threshold(y, p)}
    out.update({f"fpr_{f:g}": fpr_threshold(y, p, f) for f in fprs})
    return out


def _report(name: str, y: np.ndarray, p: np.ndarray, fold: np.ndarray, preds: dict[str, np.ndarray],
            thresholds: dict[str, list[float]], scenario: np.ndarray, args) -> dict:
    report = {"model": name, "n": int(len(y)), "n_ato": int(y.sum()), **ranking_metrics(y, p)}
    report.update(bootstrap_ci(y, p, reps=args.bootstrap))
    per_fold = [ranking_metrics(y[fold == k], p[fold == k]) for k in np.unique(fold)]
    for key in ("roc_auc", "pr_auc"):
        values = np.array([m[key] for m in per_fold])
        report[f"{key}_fold_mean"] = float(np.nanmean(values))
        report[f"{key}_fold_std"] = float(np.nanstd(values))
    for key, pred in preds.items():
        report[f"at_{key}"] = {"threshold_mean": float(np.mean(thresholds[key])), **binary_metrics(y, pred)}
    report["risk_bands"] = risk_bands(y, p, args.risk_thresholds)

    benign = y == 0
    scenarios = []
    for s in sorted(set(scenario[y == 1])):
        pos = (y == 1) & (scenario == s)
        subset = pos | benign
        scenarios.append({
            "scenario": s,
            "n_ato": int(pos.sum()),
            "recall_at_youden": float(preds["youden"][pos].mean()),
            **{f"recall_at_fpr_{f:g}": float(preds[f"fpr_{f:g}"][pos].mean()) for f in args.fprs},
            "roc_auc": ranking_metrics(y[subset], p[subset])["roc_auc"],
        })
    report["scenarios"] = scenarios
    return report


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--context", type=Path, default=CONTEXT_DIR)
    p.add_argument("--models-dir", type=Path, default=MODELS_DIR)
    p.add_argument("--models", nargs="+", default=["gnn", "xgb", "gb"], help="models to evaluate and soft-vote (missing ones are skipped)")
    p.add_argument("--weights", type=float, nargs="*", help="soft-voting weights, same order as --models (default: equal)")
    p.add_argument("--fprs", type=float, nargs="+", default=[1e-3, 1e-4], help="false-positive-rate operating points")
    p.add_argument("--risk-thresholds", type=float, nargs="+", default=[0.3, 0.5, 0.7], help="paper's optimised thresholds")
    p.add_argument("--bootstrap", type=int, default=2000, help="bootstrap resamples for the confidence intervals")
    p.add_argument("--out", type=Path, default=EVAL_DIR)
    args = p.parse_args(argv)
    setup_logging()

    names = [m for m in args.models if (args.models_dir / m / "predictions.parquet").exists()]
    if not names:
        raise SystemExit(f"no predictions under {args.models_dir} for {args.models}")
    weights = dict(zip(args.models, args.weights)) if args.weights else {}
    weights = np.array([weights.get(n, 1.0) for n in names])
    targets = pl.read_parquet(args.context / "targets.parquet")
    labels = targets["label"].to_numpy().astype(np.int8)
    scenario_of = targets["scenario"].fill_null("original").to_numpy()
    scores = _load_scores(args.models_dir, names)
    log.info("models: %s  (weights %s)", names, weights.tolist())

    candidates = names + (["ensemble"] if len(names) > 1 else [])
    test_prob = {c: [] for c in candidates}
    test_pred = {c: {} for c in candidates}
    chosen = {c: {} for c in candidates}
    test_target, test_fold = [], []
    for k in np.unique(scores["fold"].to_numpy()):
        val = scores.filter((pl.col("fold") == k) & (pl.col("part") == "val"))
        test = scores.filter((pl.col("fold") == k) & (pl.col("part") == "test"))
        y_val = labels[val["target"].to_numpy()]
        test_target.append(test["target"].to_numpy())
        test_fold.append(np.full(test.height, k))
        val_p, tst_p = {}, {}
        for n in names:
            cal = PlattCalibrator().fit(val[f"score_{n}"].to_numpy(), y_val)
            val_p[n], tst_p[n] = cal(val[f"score_{n}"].to_numpy()), cal(test[f"score_{n}"].to_numpy())
        if "ensemble" in candidates:
            val_p["ensemble"] = np.average(np.stack([val_p[n] for n in names]), axis=0, weights=weights)
            tst_p["ensemble"] = np.average(np.stack([tst_p[n] for n in names]), axis=0, weights=weights)
        for c in candidates:
            test_prob[c].append(tst_p[c])
            for key, thr in _thresholds(y_val, val_p[c], args.fprs).items():
                test_pred[c].setdefault(key, []).append(tst_p[c] >= thr)
                chosen[c].setdefault(key, []).append(thr)

    target = np.concatenate(test_target)
    fold = np.concatenate(test_fold)
    y = labels[target]
    scenario = scenario_of[target]
    reports = {}
    for c in candidates:
        prob = np.concatenate(test_prob[c])
        preds = {key: np.concatenate(v) for key, v in test_pred[c].items()}
        reports[c] = _report(c, y, prob, fold, preds, chosen[c], scenario, args)

    args.out.mkdir(parents=True, exist_ok=True)
    write_json(args.out / "metrics.json", reports)
    (targets.select(pl.all().gather(target))
     .with_columns(pl.Series("cv_fold", fold), *[pl.Series(f"prob_{c}", np.concatenate(test_prob[c])) for c in candidates])
     .write_parquet(args.out / "predictions_oof.parquet"))

    fpr_keys = [f"fpr_{f:g}" for f in args.fprs]
    table = pl.DataFrame([
        {
            "model": c,
            "roc_auc": r["roc_auc"],
            "roc_auc_95ci": "[{:.3f}, {:.3f}]".format(*r.get("roc_auc_ci", [np.nan, np.nan])),
            "pr_auc": r["pr_auc"],
            "pr_auc_95ci": "[{:.3f}, {:.3f}]".format(*r.get("pr_auc_ci", [np.nan, np.nan])),
            "eer": r["eer"],
            **{f"recall@{k}": r[f"at_{k}"]["recall"] for k in fpr_keys},
            "f1@best_f1": r["at_best_f1"]["f1"],
            "mcc@best_f1": r["at_best_f1"]["mcc"],
            "recall@youden": r["at_youden"]["recall"],
            "alerts/10k@youden": r["at_youden"]["alerts_per_10k"],
        }
        for c, r in reports.items()
    ])
    with pl.Config(tbl_cols=20, tbl_width_chars=250, float_precision=4):
        log.info("out-of-fold test: %d logins, %d ATO, %d folds\n%s", len(y), int(y.sum()), len(np.unique(fold)), table)
        best = max(reports, key=lambda c: reports[c]["pr_auc"])
        r = reports[best]
        for key in ("youden", "best_f1", *fpr_keys):
            m = r[f"at_{key}"]
            log.info("%s @%-9s thr~%.4f  acc %.5f  prec %.4f  rec %.4f  f1 %.4f  mcc %.4f  tp %d fp %d fn %d",
                     best, key, m["threshold_mean"], m["accuracy"], m["precision"], m["recall"], m["f1"], m["mcc"],
                     m["tp"], m["fp"], m["fn"])
        log.info("%s risk bands (balanced-calibrated probability):\n%s", best, pl.DataFrame(r["risk_bands"]))
        log.info("%s ATO by scenario:\n%s", best, pl.DataFrame(r["scenarios"]))
    log.info("metrics -> %s", args.out / "metrics.json")


if __name__ == "__main__":
    main()
