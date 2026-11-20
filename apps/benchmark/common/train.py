"""Training loop with early stopping on validation PR-AUC, and the XGBoost reference."""

from __future__ import annotations

import copy
import json
import logging
import random
import time
from pathlib import Path
from typing import Callable, Iterable

import numpy as np
import torch
from sklearn.metrics import average_precision_score

log = logging.getLogger("train")


def seed_everything(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)


def device() -> torch.device:
    return torch.device("cuda" if torch.cuda.is_available() else "cpu")


def fit(
    model: torch.nn.Module,
    epoch_batches: Callable[[int], Iterable],
    loss_fn: Callable[[torch.nn.Module, object], torch.Tensor],
    predict_val: Callable[[torch.nn.Module], np.ndarray],
    val_y: np.ndarray,
    val_w: np.ndarray | None = None,
    *,
    epochs: int = 12,
    patience: int = 3,
    lr: float = 2e-3,
    weight_decay: float = 1e-4,
    name: str = "model",
) -> dict:
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    best, best_state, bad, history = -1.0, None, 0, []
    for ep in range(epochs):
        t0 = time.time()
        model.train()
        total, nb = 0.0, 0
        for batch in epoch_batches(ep):
            opt.zero_grad(set_to_none=True)
            loss = loss_fn(model, batch)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            total += float(loss.detach())
            nb += 1
        sched.step()
        model.eval()
        with torch.no_grad():
            score = predict_val(model)
        ap = float(average_precision_score(val_y, score, sample_weight=val_w))
        history.append({"epoch": ep + 1, "loss": total / max(nb, 1), "val_pr_auc": ap, "secs": round(time.time() - t0, 1)})
        log.info("%s epoch %d loss %.4f val PR-AUC %.4f (%.0fs)", name, ep + 1, total / max(nb, 1), ap, time.time() - t0)
        if ap > best:
            best, best_state, bad = ap, copy.deepcopy(model.state_dict()), 0
        else:
            bad += 1
            if bad >= patience:
                break
    if best_state is not None:
        model.load_state_dict(best_state)
    return {"best_val_pr_auc": best, "history": history}


def bce(logit: torch.Tensor, y: torch.Tensor) -> torch.Tensor:
    return torch.nn.functional.binary_cross_entropy_with_logits(logit, y.float())


def xgb_scores(
    x_train: np.ndarray, y_train: np.ndarray, x_val: np.ndarray, y_val: np.ndarray, x_eval: list[np.ndarray], seed: int = 7
) -> tuple[list[np.ndarray], dict]:
    import xgboost as xgb

    spw = float((y_train == 0).sum() / max((y_train == 1).sum(), 1))
    model = xgb.XGBClassifier(
        n_estimators=2000,
        learning_rate=0.05,
        max_depth=6,
        subsample=0.8,
        colsample_bytree=0.8,
        min_child_weight=2,
        scale_pos_weight=min(spw, 100.0),
        eval_metric="aucpr",
        early_stopping_rounds=100,
        tree_method="hist",
        device="cuda" if torch.cuda.is_available() else "cpu",
        random_state=seed,
    )
    model.fit(x_train, y_train, eval_set=[(x_val, y_val)], verbose=False)
    out = [model.predict_proba(x)[:, 1] for x in x_eval]
    return out, {"best_iteration": int(model.best_iteration)}


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, default=float))
