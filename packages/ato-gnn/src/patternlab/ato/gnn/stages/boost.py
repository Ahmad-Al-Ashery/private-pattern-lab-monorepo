"""Step 7: the paper's tree ensembles (XGBoost, Gradient Boosting) on the tabular features, same CV folds.

They see the Freeman / account / login / graph-aggregate features of the analysed login (no graph).
Their out-of-fold scores are soft-voted with the GNN in ``evaluate``, like the paper's ensemble.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import numpy as np
import polars as pl

from ..config import CONTEXT_DIR, MODELS_DIR, SEED
from ..metrics import ranking_metrics, sigmoid
from ..sampling import fold_parts
from ..utils import read_json, setup_logging, write_json

log = logging.getLogger(__name__)


def _xgb(args, device: str):
    from xgboost import XGBClassifier

    return XGBClassifier(
        n_estimators=args.xgb_trees,
        max_depth=args.xgb_depth,
        learning_rate=args.xgb_lr,
        subsample=0.8,
        colsample_bytree=0.8,
        min_child_weight=2.0,
        reg_lambda=2.0,
        objective="binary:logistic",
        eval_metric="aucpr",
        tree_method="hist",
        device=device,
        importance_type="gain",
        random_state=args.seed,
        n_jobs=-1,
    )


def _gb(args):
    from sklearn.ensemble import HistGradientBoostingClassifier

    return HistGradientBoostingClassifier(
        max_iter=args.gb_iter,
        max_depth=args.gb_depth,
        learning_rate=args.gb_lr,
        l2_regularization=1.0,
        early_stopping=False,
        random_state=args.seed,
    )


def _device(name: str) -> str:
    if name != "auto":
        return name
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except ImportError:
        return "cpu"


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--context", type=Path, default=CONTEXT_DIR)
    p.add_argument("--out", type=Path, default=MODELS_DIR)
    p.add_argument("--models", nargs="+", choices=("xgb", "gb"), default=["xgb", "gb"])
    p.add_argument("--folds", type=int, nargs="*", help="folds to run (default: all)")
    p.add_argument("--pos-weight", choices=("sqrt", "balanced", "none"), default="sqrt",
                   help="ATO sample weight: sqrt(neg/pos), neg/pos or 1")
    p.add_argument("--no-attack-ip", action="store_true", help="drop every attack-IP feature")
    p.add_argument("--xgb-trees", type=int, default=600)
    p.add_argument("--xgb-depth", type=int, default=5)
    p.add_argument("--xgb-lr", type=float, default=0.05)
    p.add_argument("--gb-iter", type=int, default=300)
    p.add_argument("--gb-depth", type=int, default=4)
    p.add_argument("--gb-lr", type=float, default=0.05)
    p.add_argument("--device", default="auto", help="xgboost device: auto, cuda or cpu")
    p.add_argument("--seed", type=int, default=SEED)
    args = p.parse_args(argv)
    setup_logging()

    meta = read_json(args.context / "meta.json")
    names = list(meta["feature_names"])
    keep = [i for i, n in enumerate(names) if not (args.no_attack_ip and "attack" in n)]
    names = [names[i] for i in keep]
    x = np.load(args.context / "target_features.npy")[:, keep]
    targets = pl.read_parquet(args.context / "targets.parquet")
    y = targets["label"].to_numpy().astype(np.int8)
    fold, inner_val = targets["fold"].to_numpy(), targets["inner_val"].to_numpy()
    folds = args.folds if args.folds else list(range(meta["n_folds"]))
    device = _device(args.device)
    log.info("%d targets x %d features, folds %s, xgboost device %s", *x.shape, folds, device)

    for name in args.models:
        out = args.out / name
        out.mkdir(parents=True, exist_ok=True)
        frames, importance = [], np.zeros(len(names))
        for k in folds:
            ids = fold_parts(fold, inner_val, k)
            y_train = y[ids["train"]]
            n_pos = max(int(y_train.sum()), 1)
            ratio = (len(y_train) - n_pos) / n_pos
            w_pos = {"sqrt": np.sqrt(ratio), "balanced": ratio, "none": 1.0}[args.pos_weight]
            weight = np.where(y_train == 1, w_pos, 1.0)
            model = _xgb(args, device) if name == "xgb" else _gb(args)
            model.fit(x[ids["train"]], y_train, sample_weight=weight)
            if name == "xgb":
                importance += model.feature_importances_
            for part in ("val", "test"):
                rows = ids[part]
                score = (model.predict(x[rows], output_margin=True) if name == "xgb"
                         else model.decision_function(x[rows]))
                frames.append(pl.DataFrame({"target": rows, "fold": np.full(len(rows), k, np.int8),
                                            "part": part, "score": score.astype(np.float32)}))
                m = ranking_metrics(y[rows], sigmoid(score))
                log.info("%s fold %d %-4s roc_auc %.4f  pr_auc %.4f  (%d ATO)",
                         name, k, part, m["roc_auc"], m["pr_auc"], int(y[rows].sum()))
        pl.concat(frames).write_parquet(out / "predictions.parquet")
        if name == "xgb":
            ranked = sorted(zip(names, importance / len(folds)), key=lambda kv: -kv[1])
            write_json(out / "feature_importance.json", dict(ranked))
            log.info("xgb top features (gain):\n%s", "\n".join(f"  {n:32s} {v:.4f}" for n, v in ranked[:25]))
        log.info("out-of-fold scores -> %s", out / "predictions.parquet")


if __name__ == "__main__":
    main()
