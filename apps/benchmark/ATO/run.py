"""ATO benchmark: is this successful login an account takeover? (RBA "Is Account Takeover")

    cd benchmark && python -m ATO.run              # training's reordered ATO timestamps (default)
    cd benchmark && python -m ATO.run --no-reorder # original timestamps

Data, sample and folds are the same as training/ATO: 2,000,117 successful logins
(2M random + all 140 successful ATO logins), 5 user-grouped folds, 10% of users
per fold as inner validation. Fold k: test = fold k, val = inner-validation users
of the other folds, train = the rest. Every login is scored out-of-fold once.

Never used: Round-Trip Time, Country, Region, City, Is Attack IP. IPs (and ASNs)
are opaque graph nodes; the models see how accounts connect through them,
never the address itself.

Stage 1: GraphSAGE / GAT on each login's causal ego graph (common.ato_features)
         + the login's Freeman / account / connection features.
         XGBoost on the same tabular features is the no-graph reference.
Stage 2: logins the GNN finds risky (score >= tau) go through the isomorphism
         layer (He et al. 2021) on that same ego graph -> topology re-scoring.
"""

from __future__ import annotations

import argparse
import logging
import multiprocessing as mp
import time

import numpy as np
import polars as pl
import torch

from common import ato_features, report
from common import isomorphism as iso
from common.ato_data import ATO_RESULTS, AtoStore, prepare
from common.config import IsoConfig
from common.doubt import Stage2, choose_tau
from common.graph import signed_log_standardize
from common.metrics import at_threshold, best_f1, evaluate
from common.models import EgoClassifier
from common.train import bce, device, fit, seed_everything, write_json, xgb_scores

log = logging.getLogger("ATO")


def ragged(starts: np.ndarray, counts: np.ndarray) -> np.ndarray:
    return np.repeat(starts - np.r_[0, np.cumsum(counts)[:-1]], counts) + np.arange(counts.sum())


class EgoBatcher:
    """Collate cached ego graphs (CSR) into one PyG-style batch; reverse edges added here."""

    def __init__(self, ego: dict[str, np.ndarray]):
        self.node_ptr = np.asarray(ego["node_ptr"])
        self.edge_ptr = np.asarray(ego["edge_ptr"])
        self.x = np.asarray(ego["x"])
        self.ei = np.asarray(ego["ei"]).astype(np.int64)
        self.ea = np.asarray(ego["ea"])

    def __call__(self, g: np.ndarray, dev):
        n0, ncnt = self.node_ptr[g], self.node_ptr[g + 1] - self.node_ptr[g]
        e0, ecnt = self.edge_ptr[g], self.edge_ptr[g + 1] - self.edge_ptr[g]
        offs = np.r_[0, np.cumsum(ncnt)[:-1]]
        x = self.x[ragged(n0, ncnt)].astype(np.float32)
        eidx = ragged(e0, ecnt)
        ei = self.ei[:, eidx] + np.repeat(offs, ecnt)[None, :]
        ea = self.ea[eidx].astype(np.float32)
        ea_rev = ea.copy()
        ea_rev[:, 0] = 0.0
        ei = np.concatenate([ei, ei[::-1]], 1)
        ea = np.concatenate([ea, ea_rev])
        batch = np.repeat(np.arange(len(g)), ncnt)
        anchors = np.stack([offs, offs + 1, offs + 2])
        t = lambda a, dt=None: torch.from_numpy(a).to(dev) if dt is None else torch.from_numpy(a).to(dev, dt)
        return t(x), t(ei), t(ea), t(batch), t(anchors), len(g)

    def graph(self, g: int):
        """Directed adjacency + weights of one ego graph (for the isomorphism layer)."""

        n = int(self.node_ptr[g + 1] - self.node_ptr[g])
        e = slice(self.edge_ptr[g], self.edge_ptr[g + 1])
        src, dst = self.ei[0, e], self.ei[1, e]
        w = np.expm1(self.ea[e, 1].astype(np.float64))
        adj = np.zeros((n, n))
        weight = np.zeros((n, n))
        adj[src, dst] = 1.0
        weight[src, dst] = w
        return adj, weight


_B: dict = {}


def _iso_one(g: int) -> np.ndarray:
    adj, weight = _B["b"].graph(g)
    return iso.describe_graph(adj, weight, [0, 1], _B["subsets"])


def iso_features(batcher: EgoBatcher, items: np.ndarray, cfg: IsoConfig) -> np.ndarray:
    t0 = time.time()
    _B.update(b=batcher, subsets=cfg.subsets_per_size)
    if len(items) == 0:
        return np.zeros((0, len(iso.FEATURE_NAMES)), np.float32)
    with mp.get_context("fork").Pool(cfg.workers) as pool:
        out = np.stack(pool.map(_iso_one, items.tolist(), chunksize=32))
    log.info("isomorphism layer: %s logins in %.0fs", f"{len(items):,}", time.time() - t0)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="sage,gat")
    ap.add_argument("--folds", default="0,1,2,3,4")
    ap.add_argument("--epochs", type=int, default=15)
    ap.add_argument("--patience", type=int, default=5)
    ap.add_argument("--hidden", type=int, default=128)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--neg-per-epoch", type=int, default=100_000)
    ap.add_argument("--pos-repeat", type=int, default=10)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--dropout", type=float, default=0.3)
    ap.add_argument("--weight-decay", type=float, default=1e-2)
    ap.add_argument("--iso-train-neg", type=int, default=5_000)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--no-reorder", action="store_true")
    ap.add_argument("--skip-xgb", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    seed_everything(args.seed)
    t_start = time.time()
    variant = "original" if args.no_reorder else "reorder"
    out_dir = ATO_RESULTS / variant
    out_dir.mkdir(parents=True, exist_ok=True)

    prepare(reorder=not args.no_reorder)
    store = AtoStore(reorder=not args.no_reorder)
    targets = store.targets
    feats, ego = ato_features.cached(store, args.workers)
    assert np.array_equal(feats["row"].to_numpy(), targets["row"].to_numpy())
    y = targets["label"].to_numpy().astype(np.int64)
    fold = targets["fold"].to_numpy()
    inner = targets["inner_val"].to_numpy()
    tab_cols = [c for c in feats.columns if c != "row"]
    tab, _ = signed_log_standardize(feats.select(tab_cols).to_numpy().astype(np.float64))
    batcher = EgoBatcher(ego)
    dev = device()
    tab_t = torch.from_numpy(tab).to(dev)
    y_t = torch.from_numpy(y).to(dev)
    iso_cfg = IsoConfig(workers=args.workers)
    rng = np.random.default_rng(args.seed)
    log.info("targets %s (ATO %s), tabular features %s, node features %s, edge features %s",
             f"{len(y):,}", int(y.sum()), len(tab_cols), batcher.x.shape[1], batcher.ea.shape[1])

    def forward(model, g):
        x, ei, ea, b, anchors, n = batcher(g, dev)
        return model(x, ei, ea, b, anchors, n, tab_t[torch.from_numpy(g).to(dev)])

    def predict(model, g: np.ndarray) -> np.ndarray:
        model.eval()
        out = []
        with torch.no_grad():
            for i in range(0, len(g), 4096):
                out.append(torch.sigmoid(forward(model, g[i : i + 4096])).cpu().numpy())
        return np.concatenate(out) if out else np.zeros(0)

    kinds = [m for m in args.models.split(",") if m]
    names = kinds + [f"{k} + isomorphism" for k in kinds] + ([] if args.skip_xgb else ["xgboost (no graph)"])
    folds = [int(f) for f in args.folds.split(",")]
    scored = np.isin(fold, folds)
    oof = {n: np.zeros(len(y)) for n in names}
    oof_pred = {n: np.zeros(len(y), dtype=bool) for n in names}
    fold_metrics = {n: [] for n in names}
    iso_info, histories = {}, {}
    iso_cache: dict[int, np.ndarray] = {}

    for f in folds:
        te = np.flatnonzero(fold == f)
        va = np.flatnonzero((fold != f) & inner)
        tr = np.flatnonzero((fold != f) & ~inner)
        tr_pos, tr_neg = tr[y[tr] == 1], tr[y[tr] == 0]
        log.info("fold %d: train %s (%d ATO), val %s (%d), test %s (%d)", f, f"{len(tr):,}", len(tr_pos),
                 f"{len(va):,}", int(y[va].sum()), f"{len(te):,}", int(y[te].sum()))
        scores = {}

        def epoch_batches(ep):
            neg = rng.choice(tr_neg, size=min(args.neg_per_epoch, len(tr_neg)), replace=False)
            rows = rng.permutation(np.concatenate([np.repeat(tr_pos, args.pos_repeat), neg]))
            return (rows[i : i + args.batch] for i in range(0, len(rows), args.batch))

        def loss_fn(model, g):
            return bce(forward(model, g), y_t[torch.from_numpy(g).to(dev)])

        for kind in kinds:
            seed_everything(args.seed + f)
            model = EgoClassifier(kind, batcher.x.shape[1], args.hidden, batcher.ea.shape[1], tab.shape[1], args.dropout).to(dev)
            histories[f"fold{f}-{kind}"] = fit(
                model, epoch_batches, loss_fn, lambda m: predict(m, va), y[va],
                epochs=args.epochs, patience=args.patience, lr=args.lr, weight_decay=args.weight_decay, name=f"ATO-f{f}-{kind}",
            )
            scores[kind] = {"train": predict(model, tr), "val": predict(model, va), "test": predict(model, te)}
            torch.save(model.state_dict(), out_dir / f"fold{f}_{kind}.pt")

        if not args.skip_xgb:
            (sv, st), info = xgb_scores(tab[tr], y[tr], tab[va], y[va], [tab[va], tab[te]], args.seed)
            scores["xgboost (no graph)"] = {"val": sv, "test": st}
            histories[f"fold{f}-xgb"] = info

        # ---- doubt gate: only logins the GNN finds risky reach the isomorphism layer ----
        for kind in kinds:
            s = scores[kind]
            tau = choose_tau(s["val"], y[va], None, iso_cfg)
            g_tr = s["train"] >= tau
            pos_g = tr[g_tr & (y[tr] == 1)]
            neg_g = tr[g_tr & (y[tr] == 0)]
            if len(neg_g) > args.iso_train_neg:
                neg_g = np.sort(rng.choice(neg_g, args.iso_train_neg, replace=False))
            fit_rows = np.concatenate([pos_g, neg_g])
            gv, gt = s["val"] >= tau, s["test"] >= tau
            need = np.setdiff1d(np.concatenate([fit_rows, va[gv], te[gt]]), np.fromiter(iso_cache, np.int64, len(iso_cache)))
            iso_cache.update(zip(need.tolist(), iso_features(batcher, need, iso_cfg)))

            def iso_of(rows):
                return np.stack([iso_cache[int(r)] for r in rows]) if len(rows) else np.zeros((0, len(iso.FEATURE_NAMES)), np.float32)

            st2 = Stage2.fit(tau, iso_of(fit_rows), y[fit_rows], s["val"][gv], y[va][gv], None, iso_of(va[gv]))
            scores[f"{kind} + isomorphism"] = {
                "val": st2.rescore(s["val"], gv, iso_of(va[gv])),
                "test": st2.rescore(s["test"], gt, iso_of(te[gt])),
            }
            iso_info[f"fold{f}-{kind}"] = {
                "tau": tau, "gated_val": int(gv.sum()), "gated_val_pos": int(y[va][gv].sum()),
                "gated_test": int(gt.sum()), "gated_test_share": float(gt.mean()),
                "gated_test_pos": int(y[te][gt].sum()), "test_pos": int(y[te].sum()), **st2.info,
                "topology_coefficients": st2.coefficients(),
            }

        for n in names:
            _, thr = best_f1(scores[n]["val"], y[va])
            oof[n][te] = scores[n]["test"]
            oof_pred[n][te] = scores[n]["test"] >= thr
            m = evaluate(scores[n]["test"], y[te])
            m.update({f"{k}@val_thr": v for k, v in at_threshold(scores[n]["test"], y[te], thr).items()})
            fold_metrics[n].append(m)
            log.info("fold %d %s PR-AUC %.4f ROC-AUC %.4f", f, n, m["pr_auc"], m["roc_auc"])

    # ---- out-of-fold ----
    metrics = {}
    ys = y[scored]
    for n in names:
        m = evaluate(oof[n][scored], ys)
        pred = oof_pred[n][scored]
        tp, fp, fn = float((pred & (ys == 1)).sum()), float((pred & (ys == 0)).sum()), float((~pred & (ys == 1)).sum())
        p, r = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
        m.update({"precision@val_thr": p, "recall@val_thr": r, "f1@val_thr": 2 * p * r / max(p + r, 1e-12), "alerts@val_thr": tp + fp})
        pr = [fm["pr_auc"] for fm in fold_metrics[n]]
        m["fold_pr_auc_mean"], m["fold_pr_auc_std"] = float(np.mean(pr)), float(np.std(pr))
        metrics[n] = m
        log.info("OOF %s %s", n, {k: round(v, 4) for k, v in m.items() if isinstance(v, float)})

    # topology profile of gated logins (ATO vs benign), all folds
    topo = {}
    if iso_cache:
        keys = np.fromiter(iso_cache, np.int64, len(iso_cache))
        X = np.stack([iso_cache[int(k)] for k in keys])
        yy = y[keys]
        for j, fname in enumerate(iso.FEATURE_NAMES):
            topo[fname] = {"ato": float(X[yy == 1, j].mean()) if (yy == 1).any() else None,
                           "benign": float(X[yy == 0, j].mean()) if (yy == 0).any() else None}
        pl.DataFrame(X, schema=list(iso.FEATURE_NAMES)).with_columns(
            pl.Series("row", targets["row"].to_numpy()[keys]), pl.Series("label", yy)
        ).write_parquet(out_dir / "isomorphism_features.parquet")

    write_json(out_dir / "metrics.json", {"oof": metrics, "folds": fold_metrics, "isomorphism": iso_info, "training": histories,
                                          "topology_profile_gated": topo, "tabular_features": tab_cols,
                                          "node_features": ato_features.NODE_FEATURES, "edge_features": ato_features.EDGE_FEATURES,
                                          "args": vars(args)})
    pred_df = pl.DataFrame({"row": targets["row"].to_numpy()[scored], "user": targets["user"].to_numpy()[scored],
                            "fold": fold[scored], "label": ys})
    for n in names:
        pred_df = pred_df.with_columns(pl.Series(f"score_{n}", oof[n][scored]))
    pred_df.write_parquet(out_dir / "predictions.parquet")

    cols = ("pr_auc", "fold_pr_auc_mean", "fold_pr_auc_std", "roc_auc", "best_f1", "recall@0.1%", "recall@1%",
            "precision@val_thr", "recall@val_thr", "f1@val_thr")
    gate_lines = "\n".join(
        f"- {k}: tau={v['tau']:.4f}, test gated {v['gated_test']:,} ({v['gated_test_share']:.2%}) holding "
        f"{v['gated_test_pos']}/{v['test_pos']} ATO; topology scorer fit on {v.get('topology_fit_rows', 0)} gated train logins "
        f"({v.get('topology_fit_pos', 0)} ATO); lambda={v.get('lambda', 0.0)}" for k, v in iso_info.items()
    )
    topo_lines = "| feature | ATO | benign |\n|---|---|---|\n" + "\n".join(
        f"| {k} | {'' if v['ato'] is None else round(v['ato'], 4)} | {'' if v['benign'] is None else round(v['benign'], 4)} |"
        for k, v in topo.items()
    )
    report.write(out_dir / "summary.md", f"ATO benchmark - account takeover ({variant} timestamps)", [
        ("Data", f"{int(scored.sum()):,} successful logins scored out-of-fold, {int(ys.sum())} ATO; folds {folds} "
                 "(same sample and user-grouped folds as training/ATO). Excluded columns: Round-Trip Time, Country, "
                 "Region, City, Is Attack IP. IP / ASN are opaque nodes (connections only)."),
        ("Out-of-fold metrics", report.table(metrics, cols)),
        ("Doubt gate + isomorphism layer", gate_lines),
        ("Topology profile of gated logins (mean)", topo_lines),
        ("Run", f"{time.time() - t_start:.0f}s, args: `{vars(args)}`"),
    ])
    log.info("done in %.0fs -> %s", time.time() - t_start, out_dir)


if __name__ == "__main__":
    main()
