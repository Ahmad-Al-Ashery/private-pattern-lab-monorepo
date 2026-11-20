import io

import numpy as np
import polars as pl
import pytest
from sklearn.metrics import average_precision_score, roc_auc_score

from patternlab.ato.graphtoken.output import (
    attach_external,
    calibrate_folds,
    gteval_report,
    oof_report,
    weighted_binary,
    weighted_bootstrap,
    weighted_ranking,
)


def _population(n_neg=200_000, n_pos=60, seed=0):
    rng = np.random.default_rng(seed)
    y = np.r_[np.ones(n_pos), np.zeros(n_neg)].astype(int)
    score = np.r_[rng.normal(3.0, 1.0, n_pos), rng.normal(0.0, 1.0, n_neg)]
    return y, score, rng


def test_unit_weights_match_sklearn():
    y, s, _ = _population(20_000)
    m = weighted_ranking(y, s, np.ones(len(y)))
    assert m["roc_auc"] == pytest.approx(roc_auc_score(y, s))
    assert m["pr_auc"] == pytest.approx(average_precision_score(y, s))


def test_weighted_negative_subsample_estimates_the_population():
    y, s, rng = _population()
    full = weighted_ranking(y, s, np.ones(len(y)))
    neg = np.flatnonzero(y == 0)
    kept = np.r_[np.flatnonzero(y == 1), rng.choice(neg, len(neg) // 2, replace=False)]
    w = np.where(y[kept] == 1, 1.0, 2.0)
    sub = weighted_ranking(y[kept], s[kept], w)
    assert sub["roc_auc"] == pytest.approx(full["roc_auc"], abs=0.01)
    assert sub["pr_auc"] == pytest.approx(full["pr_auc"], abs=0.06)  # PR-AUC is only approximately unbiased
    unweighted = weighted_ranking(y[kept], s[kept], np.ones(len(kept)))
    assert unweighted["pr_auc"] > sub["pr_auc"]  # ignoring the weights overstates precision


def test_bootstrap_interval_contains_the_estimate():
    y, s, _ = _population(30_000)
    s = np.round(s, 1)  # ties on purpose
    w = np.ones(len(y))
    point = weighted_ranking(y, s, w)
    ci = weighted_bootstrap(y, s, w, reps=2000)
    assert ci["roc_auc_ci"][0] <= point["roc_auc"] <= ci["roc_auc_ci"][1]
    assert ci["pr_auc_ci"][0] <= point["pr_auc"] <= ci["pr_auc_ci"][1]


def test_weighted_binary_counts():
    y = np.array([1, 1, 0, 0, 0])
    pred = np.array([1, 0, 1, 0, 0])
    m = weighted_binary(y, pred, np.array([1, 1, 10, 10, 10]))
    assert (m["tp"], m["fn"], m["fp"], m["tn"]) == (1, 1, 10, 20)
    assert m["precision"] == pytest.approx(1 / 11)
    assert m["fpr"] == pytest.approx(10 / 30)


def _cv_frame(seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for fold in range(2):
        for part in ("val", "test"):
            y = np.r_[np.ones(15), np.zeros(3000)].astype(int)
            rows.append(pl.DataFrame({
                "target": np.arange(len(y)) + 10_000 * (2 * fold + (part == "test")),
                "fold": np.full(len(y), fold, np.int8),
                "part": part,
                "label": y,
                "weight": np.where(y == 1, 1.0, 5.0),
                "scenario": np.where(y == 1, "mid_end", None),
                "score_gtoken": np.r_[rng.normal(4, 1, 15), rng.normal(0, 1, 3000)],
            }))
    return pl.concat(rows)


def test_oof_report_uses_val_for_thresholds_and_pools_test():
    frame = _cv_frame()
    prob, calibrators = calibrate_folds(frame, "score_gtoken")
    assert set(calibrators) == {0, 1} and ((prob >= 0) & (prob <= 1)).all()
    report = oof_report(frame, prob, "gtoken", [1e-3], [0.3, 0.5, 0.7], bootstrap=200)
    assert report["n_scored"] == 2 * 3015 and report["n_ato"] == 30
    assert report["n_population"] == 30 + 2 * 3000 * 5
    assert report["roc_auc"] > 0.95
    assert {"at_youden", "at_best_f1", "at_fpr_0.001", "risk_bands", "scenarios"} <= set(report)
    assert sum(b["n_ato"] for b in report["risk_bands"]) == 30


def _parquet(frame: pl.DataFrame) -> io.BytesIO:
    buffer = io.BytesIO()
    frame.write_parquet(buffer)
    buffer.seek(0)
    return buffer


def test_attach_external_checks_sample_and_folds():
    frame = _cv_frame()
    other = frame.select("target", "fold", "part", pl.col("score_gtoken").alias("score"))
    joined = attach_external(frame, _parquet(other), "xgb")
    assert joined["score_xgb"].equals(frame["score_gtoken"].alias("score_xgb"))
    with pytest.raises(ValueError, match="fold"):
        attach_external(frame, _parquet(other.with_columns((1 - pl.col("fold")).alias("fold"))), "xgb")
    with pytest.raises(ValueError, match="missing"):
        attach_external(frame, _parquet(other.head(100)), "xgb")


def test_gteval_report_compares_variants_with_the_original():
    rng = np.random.default_rng(0)
    y = np.r_[np.ones(20), np.zeros(500)].astype(int)
    base = rng.normal(0, 1, len(y)) + 3 * y
    rows = []
    for variant, s in (("original", base), ("rephrase", base + rng.normal(0, 0.1, len(y))), ("reverse", -base)):
        p = 1 / (1 + np.exp(-s))
        rows.append(pl.DataFrame({"variant": variant, "target": np.arange(len(y)), "label": y, "weight": 1.0,
                                  "prob": p, "decision": p >= 0.5, "label_mass": 0.9}))
    table = gteval_report(pl.concat(rows)).sort("variant")
    by = {r["variant"]: r for r in table.to_dicts()}
    assert by["original"]["agreement"] == 1.0 and by["original"]["delta_roc_auc"] == 0.0
    assert by["rephrase"]["rank_corr"] > 0.9
    assert by["reverse"]["roc_auc"] < 0.5  # a model ignoring the reversed question
