"""Data loaders, class-balanced / hard-negative sampling, GNN training per fold and batched prediction."""

from __future__ import annotations

import argparse
import logging
import time

import numpy as np
import torch
import torch.nn.functional as F
from torch.optim.swa_utils import AveragedModel
from torch.utils.data import WeightedRandomSampler
from torch_geometric.loader import DataLoader

from .graph import ALL_EDGE_TYPES, NODE_DIMS, GraphDataset, GraphStore
from .metrics import ranking_metrics, sigmoid
from .model import HeteroATOGNN

log = logging.getLogger(__name__)


def epoch_sampler(
    labels: np.ndarray, hard: np.ndarray, pos_fraction: float, hard_weight: float, num_samples: int, seed: int
) -> WeightedRandomSampler:
    """Draw ``num_samples`` graphs per epoch with replacement: ~pos_fraction ATO, and among the benign
    ones, "hard" logins (attack IP or a country new for the account) ``hard_weight`` times more often."""
    pos = labels > 0.5
    neg_weight = np.where(hard, hard_weight, 1.0) * ~pos
    weights = np.where(pos, pos_fraction / max(pos.sum(), 1), (1 - pos_fraction) * neg_weight / max(neg_weight.sum(), 1e-12))
    generator = torch.Generator().manual_seed(seed)
    return WeightedRandomSampler(torch.from_numpy(weights), num_samples=num_samples, replacement=True, generator=generator)


def make_loader(
    store: GraphStore,
    target_ids: np.ndarray,
    batch_size: int,
    num_workers: int,
    *,
    sampler=None,
    pin_memory: bool = False,
    drop_sessions: float = 0.0,
    tab_noise: float = 0.0,
) -> DataLoader:
    return DataLoader(
        GraphDataset(store, target_ids, drop_sessions, tab_noise),
        batch_size=batch_size,
        sampler=sampler,
        shuffle=False,
        num_workers=num_workers,
        persistent_workers=num_workers > 0,
        prefetch_factor=4 if num_workers > 0 else None,
        pin_memory=pin_memory,
    )


def train_epoch(model, loader, optimizer, scheduler, device, amp: bool, log_every: int = 200) -> float:
    model.train()
    total, seen, start = 0.0, 0, time.perf_counter()
    for step, batch in enumerate(loader, 1):
        batch = batch.to(device, non_blocking=True)
        with torch.autocast(device.type, dtype=torch.bfloat16, enabled=amp):
            logits = model(batch)
        loss = F.binary_cross_entropy_with_logits(logits.float(), batch.y)
        optimizer.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimizer.step()
        scheduler.step()
        total += loss.item() * batch.num_graphs
        seen += batch.num_graphs
        if step % log_every == 0:
            log.info("  step %5d/%d  loss %.4f  %.0f graphs/s",
                     step, len(loader), total / seen, seen / (time.perf_counter() - start))
    return total / max(seen, 1)


@torch.no_grad()
def predict(model, loader, device, amp: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(target ids, labels, logits) in loader order."""
    model.eval()
    ids, ys, out = [], [], []
    for batch in loader:
        batch = batch.to(device, non_blocking=True)
        with torch.autocast(device.type, dtype=torch.bfloat16, enabled=amp):
            logits = model(batch)
        ids.append(batch.target_id.cpu())
        ys.append(batch.y.cpu())
        out.append(logits.float().cpu())
    return torch.cat(ids).numpy(), torch.cat(ys).numpy(), torch.cat(out).numpy()


def model_args(store: GraphStore, args: argparse.Namespace) -> dict:
    return {
        "node_dims": NODE_DIMS,
        "vocab_sizes": store.vocab_sizes,
        "edge_types": list(ALL_EDGE_TYPES),
        "tab_dim": store.tab.shape[1],
        "hidden": args.hidden,
        "layers": args.layers,
        "dropout": args.dropout,
        "conv": args.conv,
        "heads": args.heads,
    }


def fit_fold(store: GraphStore, fold: int, args: argparse.Namespace, device) -> tuple[torch.nn.Module, list[dict]]:
    """Train on the fold's train part for a fixed number of epochs; return the weight-averaged model.

    No early stopping: with ~10 validation ATO it picks noise. Instead the weights of the last
    epochs are averaged (SWA), which is both more stable and usually better.
    """
    ids = store.fold_ids(fold)
    y_train = store.labels[ids["train"]]
    log.info("fold %d  train %d (%d ATO)  val %d (%d ATO)  test %d (%d ATO)", fold,
             len(ids["train"]), int(y_train.sum()), len(ids["val"]), int(store.labels[ids["val"]].sum()),
             len(ids["test"]), int(store.labels[ids["test"]].sum()))

    epoch_size = min(args.epoch_size or len(ids["train"]), len(ids["train"]))
    sampler = epoch_sampler(y_train, store.hard[ids["train"]], args.pos_fraction, args.hard_weight,
                            epoch_size, args.seed + fold)
    pin = device.type == "cuda"
    train_loader = make_loader(store, ids["train"], args.batch_size, args.num_workers, sampler=sampler,
                               pin_memory=pin, drop_sessions=args.drop_sessions, tab_noise=args.tab_noise)
    val_loader = make_loader(store, ids["val"], args.batch_size * 2, args.num_workers, pin_memory=pin)

    model = HeteroATOGNN(**model_args(store, args)).to(device)
    averaged = AveragedModel(model)
    swa_from = min(max(1, int(np.ceil(args.epochs * args.swa_start))), args.epochs)
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    scheduler = torch.optim.lr_scheduler.OneCycleLR(
        optimizer, max_lr=args.lr, total_steps=args.epochs * len(train_loader), pct_start=0.1
    )
    history = []
    for epoch in range(1, args.epochs + 1):
        loss = train_epoch(model, train_loader, optimizer, scheduler, device, args.amp)
        if epoch >= swa_from:
            averaged.update_parameters(model)
        _, y_val, logit_val = predict(model, val_loader, device, args.amp)
        val = ranking_metrics(y_val, sigmoid(logit_val))
        history.append({"fold": fold, "epoch": epoch, "loss": loss, **val})
        log.info("fold %d epoch %2d  loss %.4f  val roc_auc %.4f  pr_auc %.4f%s", fold, epoch, loss,
                 val["roc_auc"], val["pr_auc"], "  (averaged)" if epoch >= swa_from else "")
    return averaged.module, history
