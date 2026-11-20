"""Step 6: train the heterogeneous GNN with grouped cross-validation and write out-of-fold scores.

For every fold k: train on the train part, then score the fold's inner-validation part (used later
for calibration and thresholds) and its test part. ``evaluate`` turns these scores into metrics.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import numpy as np
import polars as pl
import torch

from ..config import CONTEXT_DIR, MODELS_DIR, SEED
from ..graph import GraphStore
from ..metrics import ranking_metrics, sigmoid
from ..training import fit_fold, make_loader, model_args, predict
from ..utils import resolve_device, seed_everything, setup_logging, write_json

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--context", type=Path, default=CONTEXT_DIR)
    p.add_argument("--out", type=Path, default=MODELS_DIR / "gnn")
    p.add_argument("--folds", type=int, nargs="*", help="folds to run (default: all)")
    p.add_argument("--epochs", type=int, default=8)
    p.add_argument("--epoch-size", type=int, default=200_000, help="graphs drawn per epoch (0 = size of the train part)")
    p.add_argument("--batch-size", type=int, default=256)
    p.add_argument("--hidden", type=int, default=96)
    p.add_argument("--layers", type=int, default=2)
    p.add_argument("--dropout", type=float, default=0.3)
    p.add_argument("--conv", choices=("sage", "gatv2"), default="sage")
    p.add_argument("--heads", type=int, default=4, help="attention heads (gatv2)")
    p.add_argument("--lr", type=float, default=2e-3)
    p.add_argument("--weight-decay", type=float, default=1e-3)
    p.add_argument("--pos-fraction", type=float, default=0.05, help="share of ATO graphs per epoch")
    p.add_argument("--hard-weight", type=float, default=3.0, help="oversampling of hard benign logins")
    p.add_argument("--drop-sessions", type=float, default=0.15, help="augmentation: drop this share of non-target logins")
    p.add_argument("--tab-noise", type=float, default=0.05, help="augmentation: gaussian noise on standardised tabular features")
    p.add_argument("--swa-start", type=float, default=0.5, help="average the weights from this fraction of the epochs on")
    p.add_argument("--no-attack-ip", action="store_true", help="drop the 'Is Attack IP' feature everywhere")
    p.add_argument("--show-target-success", action="store_true",
                   help="let the model see whether the analysed login succeeded (masked by default)")
    p.add_argument("--num-workers", type=int, default=8)
    p.add_argument("--device", default="auto")
    p.add_argument("--amp", action="store_true", help="bfloat16 autocast")
    p.add_argument("--seed", type=int, default=SEED)
    args = p.parse_args(argv)
    setup_logging()
    device = resolve_device(args.device)

    graph_args = {"use_attack_ip": not args.no_attack_ip, "mask_target_success": not args.show_target_success}
    store = GraphStore(args.context, **graph_args)
    folds = args.folds if args.folds else list(range(store.n_folds))
    log.info("device %s, folds %s, %d tabular features", device, folds, store.tab.shape[1])

    args.out.mkdir(parents=True, exist_ok=True)
    frames, histories = [], []
    for fold in folds:
        seed_everything(args.seed + fold)
        model, history = fit_fold(store, fold, args, device)
        histories += history
        torch.save(
            {
                "model_args": model_args(store, args),
                "graph_args": graph_args,
                "train_args": {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
                "fold": fold,
                "state_dict": model.state_dict(),
            },
            args.out / f"fold{fold}.pt",
        )
        ids = store.fold_ids(fold)
        for part in ("val", "test"):
            loader = make_loader(store, ids[part], args.batch_size * 2, args.num_workers, pin_memory=device.type == "cuda")
            target, y, logit = predict(model, loader, device, args.amp)
            frames.append(pl.DataFrame({"target": target, "fold": np.full(len(target), fold, np.int8),
                                        "part": part, "score": logit}))
            m = ranking_metrics(y, sigmoid(logit))
            log.info("fold %d %-4s roc_auc %.4f  pr_auc %.4f  (%d ATO)", fold, part, m["roc_auc"], m["pr_auc"], int(y.sum()))
        del model
        torch.cuda.empty_cache()

    pl.concat(frames).write_parquet(args.out / "predictions.parquet")
    write_json(args.out / "history.json", histories)
    log.info("out-of-fold scores -> %s", args.out / "predictions.parquet")


if __name__ == "__main__":
    main()
