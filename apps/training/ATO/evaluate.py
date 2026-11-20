"""Score every fold's held-out logins with its own checkpoint, then report.

Per fold k (checkpoint ``models/fold{k}/<training.select>``):
  val      original instruction: per-fold calibration and decision thresholds
  test     original instruction: the out-of-fold metrics (paper metrics + PR-AUC, recall at fixed FPR, CIs)
  gteval   held-out instruction variants (rephrase / relabel / reverse / random) and structure probes
           (no_structure / no_feature_tokens / no_graph_tokens) on a test subsample

Outputs in ``models/``: scores.parquet (every score), predictions.parquet (target, fold, part, score of the
original instruction; same format as the gnn_ensemble models) and metrics.json.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

import numpy as np  # noqa: E402
import polars as pl  # noqa: E402
import torch  # noqa: E402

from patternlab.ato.gnn.metrics import youden_threshold  # noqa: E402
from patternlab.ato.gnn.utils import resolve_device, setup_logging, write_json  # noqa: E402
from patternlab.ato.graphtoken.checkpoint import fold_dir, load_checkpoint  # noqa: E402
from patternlab.ato.graphtoken.constants import CONFIG_PATH, variant_keys  # noqa: E402
from patternlab.ato.graphtoken.graph import open_store, subsample  # noqa: E402
from patternlab.ato.graphtoken.output import attach_external, calibrate_folds, comparison_table, gteval_report, oof_report  # noqa: E402
from patternlab.ato.graphtoken.schema import Config, load_config  # noqa: E402
from patternlab.ato.graphtoken.training import autocast_dtype, make_loader, score  # noqa: E402

log = logging.getLogger("evaluate")

PROBES = {
    "no_structure": {"drop_sessions": 1.0},
    "no_feature_tokens": {"drop": frozenset({"features"})},
    "no_graph_tokens": {"drop": frozenset({"structure"})},
}


def score_fold(cfg: Config, store, fold: int, device) -> pl.DataFrame:
    checkpoint = fold_dir(cfg, fold) / cfg.training.select
    model, bank, metadata = load_checkpoint(checkpoint, device)
    if metadata["feature_names"] != store.feature_names:
        raise ValueError(f"{checkpoint} was trained on different features than {cfg.data.context_dir}")
    e, seed, amp = cfg.evaluation, cfg.training.seed, autocast_dtype(cfg)
    ids = store.fold_ids(fold)
    val_ids, val_w = subsample(store, ids["val"], e.val_negatives, seed + fold)
    test_ids, test_w = subsample(store, ids["test"], e.test_negatives, seed + 100 + fold)
    gte_ids, rel_w = subsample(store, test_ids, e.gteval_negatives, seed + 200 + fold)
    gte_w = rel_w * test_w[np.searchsorted(test_ids, gte_ids)]
    log.info("fold %d (%s, epoch %d): scoring val %d, test %d, gteval %d x %d variants", fold, checkpoint,
             metadata["epoch"], len(val_ids), len(test_ids), len(gte_ids), len(e.variants))

    frames = []

    def run(target_ids, weights, part, variant, keys=("orig",), drop=frozenset(), drop_sessions=0.0):
        loader = make_loader(store, target_ids, bank, e.batch_size, cfg.training.num_workers, keys=list(keys),
                             drop_sessions=drop_sessions, pin_memory=device.type == "cuda")
        r = score(model, loader, device, amp, drop)
        frames.append(pl.DataFrame({
            "target": r["target"], "fold": np.full(len(r["target"]), fold, np.int8), "part": part, "variant": variant,
            "key": r["key"], "score": r["score"], "label_mass": r["label_mass"],
            "weight": weights[np.searchsorted(target_ids, r["target"])],
        }))
        log.info("  fold %d %-6s %-18s %d scored", fold, part, variant, len(r["target"]))

    run(val_ids, val_w, "val", "original")
    run(test_ids, test_w, "test", "original")
    in_gte = np.isin(frames[-1]["target"].to_numpy(), gte_ids)
    frames.append(frames[-1].filter(pl.Series(in_gte)).with_columns(
        pl.lit("gteval").alias("part"),
        pl.Series("weight", gte_w[np.searchsorted(gte_ids, frames[-1]["target"].to_numpy()[in_gte])]),
    ))
    for variant in e.variants:
        if variant in PROBES:
            run(gte_ids, gte_w, "gteval", variant, **PROBES[variant])
        else:
            run(gte_ids, gte_w, "gteval", variant, keys=variant_keys(variant))
    del model
    torch.cuda.empty_cache()
    return pl.concat(frames)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=CONFIG_PATH)
    p.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")
    p.add_argument("--folds", type=int, nargs="+", help="shortcut for --set training.folds=[...]")
    p.add_argument("--reuse-scores", action="store_true", help="recompute metrics from models/scores.parquet only")
    args = p.parse_args(argv)
    setup_logging()
    overrides = args.overrides + ([f"training.folds={json.dumps(args.folds)}"] if args.folds else [])
    cfg = load_config(args.config, overrides)
    e = cfg.evaluation
    out = cfg.path(cfg.output.models_dir)
    store = open_store(cfg)
    folds = cfg.training.folds or list(range(store.n_folds))

    if args.reuse_scores:
        scores = pl.read_parquet(out / "scores.parquet")
    else:
        device = resolve_device(cfg.training.device)
        scores = pl.concat([score_fold(cfg, store, k, device) for k in folds])
        scores = scores.join(store.targets.select("target", "label", "scenario", "row_id"), on="target", how="left")
        scores.write_parquet(out / "scores.parquet")
        (scores.filter((pl.col("variant") == "original") & pl.col("part").is_in(["val", "test"]))
         .select("target", "fold", "part", "score").write_parquet(out / "predictions.parquet"))

    # ---- out-of-fold metrics (original instruction), alone and soft-voted with other models
    main_rows = scores.filter((pl.col("variant") == "original") & pl.col("part").is_in(["val", "test"]))
    main_rows = main_rows.rename({"score": "score_gtoken"})
    models = ["gtoken"]
    for path in e.ensemble_with:
        name = Path(path).parent.name
        main_rows = attach_external(main_rows, cfg.path(path), name)
        models.append(name)
    probs = {m: calibrate_folds(main_rows, f"score_{m}") for m in models}
    candidates = {m: probs[m][0] for m in models}
    if len(models) > 1:
        candidates["ensemble"] = np.mean([probs[m][0] for m in models], axis=0)
    reports = {name: oof_report(main_rows, prob, name, e.fprs, e.risk_thresholds, e.bootstrap)
               for name, prob in candidates.items()}

    # ---- GTEval: calibrated with the original instruction's per-fold calibrator / Youden threshold
    prob_gt, calibrators = probs["gtoken"]
    val = main_rows.with_columns(pl.Series("prob", prob_gt)).filter(pl.col("part") == "val")
    youden = {k: youden_threshold(g["label"].to_numpy(), g["prob"].to_numpy())
              for (k,), g in val.group_by("fold")}
    gte = scores.filter(pl.col("part") == "gteval")
    folds_g, scores_g = gte["fold"].to_numpy(), gte["score"].to_numpy()
    prob = np.empty(gte.height)
    for k in np.unique(folds_g):
        prob[folds_g == k] = calibrators[int(k)](scores_g[folds_g == k])
    gte = gte.with_columns(pl.Series("prob", prob))
    gte = gte.with_columns((pl.col("prob") >= pl.col("fold").replace_strict(youden, return_dtype=pl.Float64)).alias("decision"))
    gtable = gteval_report(gte) if gte.height else pl.DataFrame()

    write_json(out / "metrics.json", {"models": reports, "gteval": gtable.to_dicts(), "config": cfg.to_dict()})
    with pl.Config(tbl_cols=20, tbl_width_chars=250, float_precision=4, tbl_rows=30):
        log.info("out-of-fold test (%d folds; benign logins weighted to the full population)\n%s",
                 len(folds), comparison_table(reports, e.fprs))
        best = max(reports, key=lambda c: reports[c]["pr_auc"])
        r = reports[best]
        for key in ("youden", "best_f1", *[f"fpr_{f:g}" for f in e.fprs]):
            m = r[f"at_{key}"]
            log.info("%s @%-10s thr~%.4f  prec %.4f  rec %.4f  f1 %.4f  mcc %.4f  tp %d fp %d fn %d", best, key,
                     m["threshold_mean"], m["precision"], m["recall"], m["f1"], m["mcc"], m["tp"], m["fp"], m["fn"])
        log.info("%s risk bands:\n%s", best, pl.DataFrame(r["risk_bands"]))
        log.info("%s ATO by scenario:\n%s", best, pl.DataFrame(r["scenarios"]))
        if gtable.height:
            log.info("GTEval (graph-token understanding, test subsample):\n%s", gtable)
    log.info("metrics -> %s", out / "metrics.json")


if __name__ == "__main__":
    main()
