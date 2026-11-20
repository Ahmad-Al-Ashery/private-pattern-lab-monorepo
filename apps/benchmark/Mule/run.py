"""Mule benchmark: is this account a mule? (account_labels.is_mule)

    cd benchmark && python -m Mule.run

Only 70 mule accounts (28 rings) exist, so evaluation is 5-fold
StratifiedGroupKFold over labelled accounts, grouped by ``mule_ring_id`` so a
ring never spans train and test. Fold k: test = fold k, validation = fold k+1,
train = the other three. Every labelled account is scored out-of-fold once.

Stage 1: GraphSAGE / GAT node classifiers on the account graph with the
training/Mule/ETL profile features (+ XGBoost on the same features, no graph).
Stage 2: doubt gate -> isomorphism layer (He et al. 2021) on the account's local
transaction graph (last 90 days of its activity) -> topology re-scoring.
"""

from __future__ import annotations

import argparse
import logging
import time

import numpy as np
import polars as pl
import torch
from sklearn.model_selection import StratifiedGroupKFold
from torch_geometric.loader import NeighborLoader
from torch_geometric.sampler import NeighborSampler

from common import isomorphism as iso
from common import report
from common.config import BENCH_DIR, IsoConfig
from common.data import Store
from common.doubt import Stage2, choose_tau
from common.graph import build_data
from common.metrics import at_threshold, best_f1, evaluate
from common.models import NodeClassifier
from common.train import bce, device, fit, seed_everything, write_json, xgb_scores

log = logging.getLogger("Mule")
OUT = BENCH_DIR / "Mule" / "results"


def folds(nodes: pl.DataFrame, k: int, seed: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    lab = nodes.filter(pl.col("is_mule") >= 0)
    ids = lab["node"].to_numpy().astype(np.int64)
    y = lab["is_mule"].to_numpy().astype(np.int64)
    ring = lab["mule_ring_id"].fill_null(-1).to_numpy()
    groups = np.where(ring >= 0, ring, 1_000_000 + np.arange(len(ids)))
    fold = np.zeros(len(ids), dtype=np.int64)
    for f, (_, test) in enumerate(StratifiedGroupKFold(k, shuffle=True, random_state=seed).split(ids, y, groups)):
        fold[test] = f
    return ids, y, fold


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="sage,gat")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--epochs", type=int, default=15)
    ap.add_argument("--patience", type=int, default=4)
    ap.add_argument("--hidden", type=int, default=128)
    ap.add_argument("--batch", type=int, default=1024)
    ap.add_argument("--neighbors", default="15,10")
    ap.add_argument("--neg-per-epoch", type=int, default=40_000)
    ap.add_argument("--pos-repeat", type=int, default=40)
    ap.add_argument("--lr", type=float, default=2e-3)
    ap.add_argument("--iso-window-days", type=float, default=90.0)
    ap.add_argument("--iso-train-neg", type=int, default=5_000)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--skip-xgb", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    seed_everything(args.seed)
    t_start = time.time()

    store = Store()
    iso_cfg = IsoConfig(workers=args.workers, window_before_days=args.iso_window_days, window_after_days=0.0)
    ids, y, fold = folds(store.nodes, args.folds, args.seed)
    log.info("labelled accounts %s, mules %s, folds %s", f"{len(ids):,}", int(y.sum()),
             [(int((fold == f).sum()), int(y[fold == f].sum())) for f in range(args.folds)])

    data = build_data(store)
    dev = device()
    fanout = [int(k) for k in args.neighbors.split(",")]
    sampler = NeighborSampler(data, num_neighbors=fanout)
    rng = np.random.default_rng(args.seed)
    ptr = np.asarray(store.ev_ptr)
    ev_ts = np.asarray(store.ev_ts)
    has = ptr[1:] > ptr[:-1]
    last_ts = np.where(has, ev_ts[np.maximum(ptr[1:] - 1, 0)], 0)

    def loader(nodes: np.ndarray, shuffle: bool, batch: int):
        return NeighborLoader(data, num_neighbors=fanout, input_nodes=torch.from_numpy(nodes),
                              batch_size=batch, shuffle=shuffle, neighbor_sampler=sampler)

    y_node = torch.zeros(data.num_nodes, dtype=torch.long)
    y_node[torch.from_numpy(ids)] = torch.from_numpy(y)
    y_node = y_node.to(dev)

    def forward(model, b):
        b = b.to(dev)
        return model(b.x, b.edge_index, b.edge_attr, b.batch_size), b.n_id[: b.batch_size]

    def predict(model, nodes: np.ndarray) -> np.ndarray:
        out = {}
        model.eval()
        with torch.no_grad():
            for b in loader(nodes, False, 4096):
                logit, nid = forward(model, b)
                out.update(zip(nid.cpu().numpy().tolist(), torch.sigmoid(logit).cpu().numpy().tolist()))
        return np.array([out[int(n)] for n in nodes])

    kinds = [m for m in args.models.split(",") if m]
    names = kinds + [f"{k} + isomorphism" for k in kinds] + ([] if args.skip_xgb else ["xgboost (no graph)"])
    oof = {n: np.zeros(len(ids)) for n in names}
    oof_pred = {n: np.zeros(len(ids), dtype=bool) for n in names}
    fold_metrics = {n: [] for n in names}
    iso_info, histories = {}, {}
    iso_store: dict[int, np.ndarray] = {}
    x_all = data.x.numpy()

    for f in range(args.folds):
        te_m = fold == f
        va_m = fold == (f + 1) % args.folds
        tr_m = ~(te_m | va_m)
        tr_nodes, va_nodes, te_nodes = ids[tr_m], ids[va_m], ids[te_m]
        tr_pos, tr_neg = tr_nodes[y[tr_m] == 1], tr_nodes[y[tr_m] == 0]
        scores = {}

        def epoch_batches(ep):
            neg = rng.choice(tr_neg, size=min(args.neg_per_epoch, len(tr_neg)), replace=False)
            return loader(rng.permutation(np.concatenate([np.repeat(tr_pos, args.pos_repeat), neg])), True, args.batch)

        def loss_fn(model, b):
            logit, nid = forward(model, b)
            return bce(logit, y_node[nid])

        for kind in kinds:
            seed_everything(args.seed + f)
            model = NodeClassifier(kind, data.num_features, args.hidden, data.edge_attr.shape[1]).to(dev)
            histories[f"fold{f}-{kind}"] = fit(
                model, epoch_batches, loss_fn, lambda m: predict(m, va_nodes), y[va_m],
                epochs=args.epochs, patience=args.patience, lr=args.lr, name=f"Mule-f{f}-{kind}",
            )
            scores[kind] = {"train": predict(model, tr_nodes), "val": predict(model, va_nodes), "test": predict(model, te_nodes)}

        if not args.skip_xgb:
            (sv, st), info = xgb_scores(x_all[tr_nodes], y[tr_m], x_all[va_nodes], y[va_m], [x_all[va_nodes], x_all[te_nodes]], args.seed)
            scores["xgboost (no graph)"] = {"val": sv, "test": st}
            histories[f"fold{f}-xgb"] = info

        # ---- doubt gate + isomorphism layer ----
        for kind in kinds:
            s = scores[kind]
            tau = choose_tau(s["val"], y[va_m], None, iso_cfg)
            g_tr = s["train"] >= tau
            pos_n = tr_nodes[g_tr & (y[tr_m] == 1)]
            neg_n = tr_nodes[g_tr & (y[tr_m] == 0)]
            if len(neg_n) > args.iso_train_neg:
                neg_n = rng.choice(neg_n, args.iso_train_neg, replace=False)
            fit_nodes = np.concatenate([pos_n, neg_n])
            gv, gt = s["val"] >= tau, s["test"] >= tau
            need = np.setdiff1d(np.concatenate([fit_nodes, va_nodes[gv], te_nodes[gt]]), np.fromiter(iso_store, np.int64, len(iso_store)))
            if len(need):
                xi = iso.run(store, iso.IsoRequest(seeds=[[int(n)] for n in need], center_ms=last_ts[need]), iso_cfg)
                iso_store.update(zip(need.tolist(), xi))

            def iso_of(nodes):
                return np.stack([iso_store[int(n)] for n in nodes]) if len(nodes) else np.zeros((0, len(iso.FEATURE_NAMES)), np.float32)

            fit_y = np.concatenate([np.ones(len(pos_n), np.int64), np.zeros(len(neg_n), np.int64)])
            st2 = Stage2.fit(tau, iso_of(fit_nodes), fit_y, s["val"][gv], y[va_m][gv], None, iso_of(va_nodes[gv]))
            scores[f"{kind} + isomorphism"] = {
                "val": st2.rescore(s["val"], gv, iso_of(va_nodes[gv])),
                "test": st2.rescore(s["test"], gt, iso_of(te_nodes[gt])),
            }
            iso_info[f"fold{f}-{kind}"] = {
                "tau": tau, "gated_val": int(gv.sum()), "gated_val_pos": int(y[va_m][gv].sum()),
                "gated_test": int(gt.sum()), "gated_test_pos": int(y[te_m][gt].sum()), "test_pos": int(y[te_m].sum()),
                "test_accounts": int(te_m.sum()), **st2.info,
            }

        for n in names:
            _, thr = best_f1(scores[n]["val"], y[va_m])
            oof[n][te_m] = scores[n]["test"]
            oof_pred[n][te_m] = scores[n]["test"] >= thr
            m = evaluate(scores[n]["test"], y[te_m])
            m.update({f"{k}@val_thr": v for k, v in at_threshold(scores[n]["test"], y[te_m], thr).items()})
            fold_metrics[n].append(m)
            log.info("fold %d %s PR-AUC %.4f ROC-AUC %.4f", f, n, m["pr_auc"], m["roc_auc"])

    # ---- out-of-fold metrics ----
    metrics = {}
    for n in names:
        m = evaluate(oof[n], y)
        tp = float((oof_pred[n] & (y == 1)).sum())
        fp = float((oof_pred[n] & (y == 0)).sum())
        fn = float((~oof_pred[n] & (y == 1)).sum())
        p, r = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
        m.update({"precision@val_thr": p, "recall@val_thr": r, "f1@val_thr": 2 * p * r / max(p + r, 1e-12), "alerts@val_thr": tp + fp})
        pr = [fm["pr_auc"] for fm in fold_metrics[n]]
        m["fold_pr_auc_mean"], m["fold_pr_auc_std"] = float(np.mean(pr)), float(np.std(pr))
        metrics[n] = m
        log.info("OOF %s %s", n, {k: round(v, 4) for k, v in m.items() if isinstance(v, float)})

    OUT.mkdir(parents=True, exist_ok=True)
    write_json(OUT / "metrics.json", {"oof": metrics, "folds": fold_metrics, "isomorphism": iso_info, "training": histories, "args": vars(args)})
    pred = pl.DataFrame({"node": ids, "account_id": store.nodes["account_id"].to_numpy()[ids], "fold": fold, "y": y})
    for n in names:
        pred = pred.with_columns(pl.Series(f"score_{n}", oof[n]))
    pred.write_parquet(OUT / "predictions.parquet")
    if iso_store:
        keys = np.fromiter(iso_store, np.int64, len(iso_store))
        pl.DataFrame(np.stack([iso_store[int(k)] for k in keys]), schema=list(iso.FEATURE_NAMES)).with_columns(
            pl.Series("node", keys)).write_parquet(OUT / "isomorphism_features.parquet")

    cols = ("pr_auc", "fold_pr_auc_mean", "fold_pr_auc_std", "roc_auc", "best_f1", "recall@0.1%", "recall@1%",
            "precision@val_thr", "recall@val_thr", "f1@val_thr")
    gate_lines = "\n".join(
        f"- {k}: tau={v['tau']:.4f}, test gated {v['gated_test']:,}/{v['test_accounts']:,} accounts holding "
        f"{v['gated_test_pos']}/{v['test_pos']} mules, lambda={v.get('lambda', 0.0)}" for k, v in iso_info.items()
    )
    report.write(OUT / "summary.md", "Mule benchmark - account mule detection", [
        ("Data", f"{len(ids):,} labelled accounts, {int(y.sum())} mules in {int(store.nodes['mule_ring_id'].n_unique() - 1)} rings. "
                 f"{args.folds}-fold StratifiedGroupKFold by ring; metrics are out-of-fold over every labelled account."),
        ("Out-of-fold metrics", report.table(metrics, cols)),
        ("Doubt gate + isomorphism layer", gate_lines),
        ("Run", f"{time.time() - t_start:.0f}s, args: `{vars(args)}`"),
    ])
    log.info("done in %.0fs -> %s", time.time() - t_start, OUT)


if __name__ == "__main__":
    main()
