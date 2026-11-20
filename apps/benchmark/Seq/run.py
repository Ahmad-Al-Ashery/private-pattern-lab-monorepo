"""Sequence benchmark on the same data, targets, splits and side features as AML / Mule.

    cd benchmark && python -m Seq.run --task aml
    cd benchmark && python -m Seq.run --task mule

AML  : last ``--aml-len`` events of the sender up to the target txn + the target's
       Algorithm-2 features (same rows, same time split as AML/run.py).
Mule : last ``--mule-len`` events of the account + its profile features
       (same 5 ring-grouped folds as Mule/run.py).
Models: GRU and Transformer encoder (self-attention). No graph, so no
isomorphism layer; these are the non-graph baselines to compare against.
"""

from __future__ import annotations

import argparse
import logging
import time

import numpy as np
import polars as pl
import torch

from AML.run import load_targets
from Mule.run import folds
from common import report, txn_features
from common.config import BENCH_DIR, SplitConfig
from common.data import Store
from common.graph import node_matrix, signed_log_standardize
from common.metrics import at_threshold, best_f1, evaluate
from common.models import SeqClassifier
from common.seq import ATO_TOKEN_NUM, N_TOKEN_NUM, AtoSeqBuilder, SeqBuilder
from common.train import bce, device, fit, seed_everything, write_json

log = logging.getLogger("Seq")
OUT = BENCH_DIR / "Seq" / "results"


def batches(rows: np.ndarray, size: int):
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


def make_model(kind, builder, side_num, side_cards, hidden, length):
    return SeqClassifier(kind, N_TOKEN_NUM, builder.cards, side_num, side_cards, hidden=hidden, max_len=length)


def run_aml(args, store: Store, builder: SeqBuilder, dev) -> dict:
    targets = load_targets(store, SplitConfig(seed=args.seed))
    idx = targets["txn_idx"].to_numpy()
    feats = txn_features.cached(store, idx, "aml_txn_features", workers=args.workers)
    split = targets["split"].to_numpy()
    y = targets["y"].to_numpy().astype(np.int64)
    w = targets["weight"].to_numpy()
    tr, va, te = split == "train", split == "val", split == "test"
    raw = feats.select(txn_features.numeric_columns(feats)).to_numpy().astype(np.float64)
    _, stats = signed_log_standardize(raw[tr])
    x_num, _ = signed_log_standardize(raw, stats)
    x_cat = feats.select(txn_features.categorical_columns(feats)).to_numpy().astype(np.int64)
    cards = [int(x_cat[:, i].max()) + 1 for i in range(x_cat.shape[1])]
    anchor = np.asarray(store.ev("pos_out"))[idx]
    tcp = np.asarray(store.dst)[idx]
    xn_t, xc_t, y_t = torch.from_numpy(x_num), torch.from_numpy(x_cat), torch.from_numpy(y)
    rng = np.random.default_rng(args.seed)
    tr_pos, tr_neg = np.flatnonzero(tr & (y == 1)), np.flatnonzero(tr & (y == 0))
    va_rows, te_rows = np.flatnonzero(va), np.flatnonzero(te)
    L = args.aml_len

    def fwd(model, rows):
        num, cat, mask = builder.batch(anchor[rows], L, tcp[rows])
        return model(num.to(dev), cat.to(dev), mask.to(dev), xn_t[rows].to(dev), xc_t[rows].to(dev))

    def predict(model, rows):
        out = []
        model.eval()
        with torch.no_grad():
            for b in batches(rows, 4096):
                out.append(torch.sigmoid(fwd(model, b)).cpu().numpy())
        return np.concatenate(out)

    def epoch_batches(ep):
        neg = rng.choice(tr_neg, size=min(args.neg_per_epoch, len(tr_neg)), replace=False)
        return batches(rng.permutation(np.concatenate([np.repeat(tr_pos, args.pos_repeat), neg])), args.batch)

    def loss_fn(model, rows):
        return bce(fwd(model, rows), y_t[rows].to(dev))

    metrics, hist, scores = {}, {}, {}
    for kind in args.models.split(","):
        seed_everything(args.seed)
        model = make_model(kind, builder, x_num.shape[1], cards, args.hidden, L).to(dev)
        hist[kind] = fit(model, epoch_batches, loss_fn, lambda m: predict(m, va_rows), y[va_rows], w[va_rows],
                         epochs=args.epochs, patience=args.patience, lr=args.lr, name=f"Seq-AML-{kind}")
        sv, st = predict(model, va_rows), predict(model, te_rows)
        _, thr = best_f1(sv, y[va_rows], w[va_rows])
        metrics[kind] = evaluate(st, y[te_rows], w[te_rows], threshold=thr)
        scores[kind] = np.concatenate([sv, st])
        log.info("AML %s test %s", kind, {k: round(v, 4) for k, v in metrics[kind].items() if isinstance(v, float)})
    pred = pl.DataFrame({"txn_idx": np.concatenate([idx[va_rows], idx[te_rows]]),
                         "split": ["val"] * len(va_rows) + ["test"] * len(te_rows),
                         "y": np.concatenate([y[va_rows], y[te_rows]]), "weight": np.concatenate([w[va_rows], w[te_rows]])})
    for k, s in scores.items():
        pred = pred.with_columns(pl.Series(f"score_{k}", s))
    pred.write_parquet(OUT / "aml_predictions.parquet")
    return {"test": metrics, "training": hist}


def run_mule(args, store: Store, builder: SeqBuilder, dev) -> dict:
    ids, y, fold = folds(store.nodes, args.folds, args.seed)
    x_all, _ = node_matrix(store)
    ptr = np.asarray(store.ev_ptr)
    has = ptr[1:] > ptr[:-1]
    keep = has[ids]  # accounts with no events cannot form a sequence: score them 0
    anchor_all = np.maximum(ptr[1:] - 1, 0)
    xn_t = torch.from_numpy(x_all)
    y_node = torch.zeros(len(x_all), dtype=torch.float32)
    y_node[torch.from_numpy(ids)] = torch.from_numpy(y).float()
    rng = np.random.default_rng(args.seed)
    L = args.mule_len
    kinds = args.models.split(",")
    oof = {k: np.zeros(len(ids)) for k in kinds}
    oof_pred = {k: np.zeros(len(ids), dtype=bool) for k in kinds}
    fold_m = {k: [] for k in kinds}
    hist = {}

    def fwd(model, nodes):
        num, cat, mask = builder.batch(anchor_all[nodes], L)
        empty = torch.zeros((len(nodes), 0), dtype=torch.long)
        return model(num.to(dev), cat.to(dev), mask.to(dev), xn_t[nodes].to(dev), empty.to(dev))

    def predict(model, nodes):
        out = np.zeros(len(nodes))
        ok = has[nodes]
        model.eval()
        with torch.no_grad():
            parts = [torch.sigmoid(fwd(model, b)).cpu().numpy() for b in batches(nodes[ok], 4096)]
        if parts:
            out[ok] = np.concatenate(parts)
        return out

    for f in range(args.folds):
        te_m, va_m = fold == f, fold == (f + 1) % args.folds
        tr_m = ~(te_m | va_m)
        tr_pos = ids[tr_m & keep & (y == 1)]
        tr_neg = ids[tr_m & keep & (y == 0)]

        def epoch_batches(ep):
            neg = rng.choice(tr_neg, size=min(args.mule_neg_per_epoch, len(tr_neg)), replace=False)
            return batches(rng.permutation(np.concatenate([np.repeat(tr_pos, args.mule_pos_repeat), neg])), args.batch)

        def loss_fn(model, nodes):
            return bce(fwd(model, nodes), y_node[nodes].to(dev))

        for kind in kinds:
            seed_everything(args.seed + f)
            model = make_model(kind, builder, x_all.shape[1], [], args.hidden, L).to(dev)
            hist[f"fold{f}-{kind}"] = fit(model, epoch_batches, loss_fn, lambda m: predict(m, ids[va_m]), y[va_m],
                                          epochs=args.epochs, patience=args.patience, lr=args.lr, name=f"Seq-Mule-f{f}-{kind}")
            sv, st = predict(model, ids[va_m]), predict(model, ids[te_m])
            _, thr = best_f1(sv, y[va_m])
            oof[kind][te_m] = st
            oof_pred[kind][te_m] = st >= thr
            m = evaluate(st, y[te_m])
            m.update({f"{k}@val_thr": v for k, v in at_threshold(st, y[te_m], thr).items()})
            fold_m[kind].append(m)
            log.info("Mule fold %d %s PR-AUC %.4f ROC-AUC %.4f", f, kind, m["pr_auc"], m["roc_auc"])

    metrics = {}
    for k in kinds:
        m = evaluate(oof[k], y)
        tp = float((oof_pred[k] & (y == 1)).sum()); fp = float((oof_pred[k] & (y == 0)).sum()); fn = float((~oof_pred[k] & (y == 1)).sum())
        p, r = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
        m.update({"precision@val_thr": p, "recall@val_thr": r, "f1@val_thr": 2 * p * r / max(p + r, 1e-12), "alerts@val_thr": tp + fp})
        pr = [fm["pr_auc"] for fm in fold_m[k]]
        m["fold_pr_auc_mean"], m["fold_pr_auc_std"] = float(np.mean(pr)), float(np.std(pr))
        metrics[k] = m
        log.info("Mule OOF %s %s", k, {a: round(v, 4) for a, v in m.items() if isinstance(v, float)})
    pred = pl.DataFrame({"node": ids, "fold": fold, "y": y})
    for k in kinds:
        pred = pred.with_columns(pl.Series(f"score_{k}", oof[k]))
    pred.write_parquet(OUT / "mule_predictions.parquet")
    return {"oof": metrics, "folds": fold_m, "training": hist}


def run_ato(args, dev) -> dict:
    """Same sample, folds and tabular features as ATO/run.py; context = the account's login sequence."""

    from common import ato_features
    from common.ato_data import AtoStore, prepare

    prepare(reorder=not args.no_reorder)
    store = AtoStore(reorder=not args.no_reorder)
    targets = store.targets
    feats, _ = ato_features.cached(store, args.workers)
    tab, _ = signed_log_standardize(feats.select([c for c in feats.columns if c != "row"]).to_numpy().astype(np.float64))
    rows = targets["row"].to_numpy()
    y = targets["label"].to_numpy().astype(np.int64)
    fold = targets["fold"].to_numpy()
    inner = targets["inner_val"].to_numpy()
    builder = AtoSeqBuilder(store)
    tab_t, y_t = torch.from_numpy(tab), torch.from_numpy(y).float()
    rng = np.random.default_rng(args.seed)
    L = args.ato_len
    kinds = args.models.split(",")
    oof = {k: np.zeros(len(y)) for k in kinds}
    oof_pred = {k: np.zeros(len(y), dtype=bool) for k in kinds}
    fold_m = {k: [] for k in kinds}
    hist = {}

    def fwd(model, g):
        num, cat, mask = builder.batch(rows[g], L)
        empty = torch.zeros((len(g), 0), dtype=torch.long)
        return model(num.to(dev), cat.to(dev), mask.to(dev), tab_t[g].to(dev), empty.to(dev))

    def predict(model, g):
        model.eval()
        with torch.no_grad():
            return np.concatenate([torch.sigmoid(fwd(model, b)).cpu().numpy() for b in batches(g, 4096)])

    for f in range(5):
        te = np.flatnonzero(fold == f)
        va = np.flatnonzero((fold != f) & inner)
        tr = np.flatnonzero((fold != f) & ~inner)
        tr_pos, tr_neg = tr[y[tr] == 1], tr[y[tr] == 0]

        def epoch_batches(ep):
            neg = rng.choice(tr_neg, size=min(args.ato_neg_per_epoch, len(tr_neg)), replace=False)
            return batches(rng.permutation(np.concatenate([np.repeat(tr_pos, args.ato_pos_repeat), neg])), args.batch)

        def loss_fn(model, g):
            return bce(fwd(model, g), y_t[g].to(dev))

        for kind in kinds:
            seed_everything(args.seed + f)
            model = SeqClassifier(kind, ATO_TOKEN_NUM, builder.cards, tab.shape[1], [], hidden=args.hidden, max_len=L).to(dev)
            hist[f"fold{f}-{kind}"] = fit(model, epoch_batches, loss_fn, lambda m: predict(m, va), y[va],
                                          epochs=args.epochs, patience=args.patience, lr=args.lr, name=f"Seq-ATO-f{f}-{kind}")
            sv, st = predict(model, va), predict(model, te)
            _, thr = best_f1(sv, y[va])
            oof[kind][te] = st
            oof_pred[kind][te] = st >= thr
            m = evaluate(st, y[te])
            m.update({f"{k}@val_thr": v for k, v in at_threshold(st, y[te], thr).items()})
            fold_m[kind].append(m)
            log.info("ATO fold %d %s PR-AUC %.4f ROC-AUC %.4f", f, kind, m["pr_auc"], m["roc_auc"])

    metrics = {}
    for k in kinds:
        m = evaluate(oof[k], y)
        tp = float((oof_pred[k] & (y == 1)).sum()); fp = float((oof_pred[k] & (y == 0)).sum()); fn = float((~oof_pred[k] & (y == 1)).sum())
        p, r = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
        m.update({"precision@val_thr": p, "recall@val_thr": r, "f1@val_thr": 2 * p * r / max(p + r, 1e-12), "alerts@val_thr": tp + fp})
        pr = [fm["pr_auc"] for fm in fold_m[k]]
        m["fold_pr_auc_mean"], m["fold_pr_auc_std"] = float(np.mean(pr)), float(np.std(pr))
        metrics[k] = m
        log.info("ATO OOF %s %s", k, {a: round(v, 4) for a, v in m.items() if isinstance(v, float)})
    pred = pl.DataFrame({"row": rows, "fold": fold, "label": y})
    for k in kinds:
        pred = pred.with_columns(pl.Series(f"score_{k}", oof[k]))
    pred.write_parquet(OUT / f"ato_{'original' if args.no_reorder else 'reorder'}_predictions.parquet")
    return {"oof": metrics, "folds": fold_m, "training": hist}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", default="aml,mule")
    ap.add_argument("--models", default="gru,transformer")
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--patience", type=int, default=3)
    ap.add_argument("--hidden", type=int, default=128)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--aml-len", type=int, default=64)
    ap.add_argument("--mule-len", type=int, default=256)
    ap.add_argument("--neg-per-epoch", type=int, default=150_000)
    ap.add_argument("--pos-repeat", type=int, default=4)
    ap.add_argument("--mule-neg-per-epoch", type=int, default=40_000)
    ap.add_argument("--mule-pos-repeat", type=int, default=40)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--ato-len", type=int, default=64)
    ap.add_argument("--ato-neg-per-epoch", type=int, default=100_000)
    ap.add_argument("--ato-pos-repeat", type=int, default=10)
    ap.add_argument("--no-reorder", action="store_true", help="ATO: original timestamps instead of training's reorder")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    t0 = time.time()
    OUT.mkdir(parents=True, exist_ok=True)
    dev = device()
    tasks = args.task.split(",")
    sections = []
    if "aml" in tasks or "mule" in tasks:
        store = Store()
        builder = SeqBuilder(store)
    if "aml" in tasks:
        res = run_aml(args, store, builder, dev)
        write_json(OUT / "aml_metrics.json", {**res, "args": vars(args)})
        sections.append(("AML (transaction) - test metrics", report.table(res["test"])))
    if "mule" in tasks:
        res = run_mule(args, store, builder, dev)
        write_json(OUT / "mule_metrics.json", {**res, "args": vars(args)})
        cols = ("pr_auc", "fold_pr_auc_mean", "fold_pr_auc_std", "roc_auc", "best_f1", "recall@0.1%", "recall@1%",
                "precision@val_thr", "recall@val_thr", "f1@val_thr")
        sections.append(("Mule (account) - out-of-fold metrics", report.table(res["oof"], cols)))
    if "ato" in tasks:
        res = run_ato(args, dev)
        variant = "original" if args.no_reorder else "reorder"
        write_json(OUT / f"ato_{variant}_metrics.json", {**res, "args": vars(args)})
        cols = ("pr_auc", "fold_pr_auc_mean", "fold_pr_auc_std", "roc_auc", "best_f1", "recall@0.1%", "recall@1%",
                "precision@val_thr", "recall@val_thr", "f1@val_thr")
        sections.append((f"ATO (login, {variant} timestamps) - out-of-fold metrics", report.table(res["oof"], cols)))
    sections.append(("Run", f"{time.time() - t0:.0f}s, args: `{vars(args)}`"))
    report.write(OUT / f"summary_{'_'.join(tasks)}.md", "Sequence benchmark", sections)
    log.info("done in %.0fs", time.time() - t0)


if __name__ == "__main__":
    main()
