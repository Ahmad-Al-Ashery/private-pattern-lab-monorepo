"""AML benchmark: is this transaction laundering? (txn_labels.is_laundering)

    cd benchmark && python -m AML.run

Pipeline
  1. Targets: every laundering txn + uniform negatives per time split
     (per-partner timestamp quantiles 60/20/20). Negatives carry weight 1/rate.
  2. Features: training/AML/ETL Algorithm-2 txn features (common.txn_features),
     training/Mule/ETL account profiles as node features (common.account_features).
  3. Stage 1 GNNs on the account graph, transaction = edge (src, dst) + its features:
       GraphSAGE  (direction-aware mean aggregation)
       GAT        (direction-aware GATv2 attention with edge attributes)
     XGBoost on the same tabular features is reported as a no-graph reference.
  4. Doubt gate -> isomorphism layer (He et al. 2021) on gated txns only,
     stage-2 re-scoring fitted on validation, evaluated on test.
"""

from __future__ import annotations

import argparse
import logging
import time

import numpy as np
import polars as pl
import torch
from torch_geometric.loader import LinkNeighborLoader
from torch_geometric.sampler import NeighborSampler

from common import isomorphism as iso
from common import report, txn_features
from common.config import BENCH_DIR, FEATURE_DIR, IsoConfig, SplitConfig
from common.data import Store, sample_txn_targets
from common.doubt import Stage2, choose_tau
from common.graph import build_data, signed_log_standardize
from common.metrics import best_f1, evaluate
from common.models import EdgeClassifier
from common.train import bce, device, fit, seed_everything, write_json, xgb_scores

log = logging.getLogger("AML")
OUT = BENCH_DIR / "AML" / "results"


def load_targets(store: Store, cfg: SplitConfig) -> pl.DataFrame:
    path = FEATURE_DIR / "aml_targets.parquet"
    if path.exists():
        return pl.read_parquet(path)
    FEATURE_DIR.mkdir(parents=True, exist_ok=True)
    t = sample_txn_targets(store, cfg)
    t.write_parquet(path)
    return t


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="sage,gat")
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--patience", type=int, default=3)
    ap.add_argument("--hidden", type=int, default=128)
    ap.add_argument("--batch", type=int, default=1024)
    ap.add_argument("--neighbors", default="15,10")
    ap.add_argument("--neg-per-epoch", type=int, default=150_000)
    ap.add_argument("--pos-repeat", type=int, default=4)
    ap.add_argument("--lr", type=float, default=2e-3)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--skip-xgb", action="store_true")
    ap.add_argument("--iso-train-neg", type=int, default=20_000, help="cap on gated train negatives sent to the isomorphism layer")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    seed_everything(args.seed)
    t_start = time.time()

    store = Store()
    split_cfg = SplitConfig(seed=args.seed)
    iso_cfg = IsoConfig(workers=args.workers)
    targets = load_targets(store, split_cfg)
    idx = targets["txn_idx"].to_numpy()
    feats = txn_features.cached(store, idx, "aml_txn_features", workers=args.workers)
    assert np.array_equal(feats["txn_idx"].to_numpy(), idx)

    split = targets["split"].to_numpy()
    y = targets["y"].to_numpy().astype(np.int64)
    w = targets["weight"].to_numpy()
    tr, va, te = split == "train", split == "val", split == "test"
    log.info("targets: %s", {s: (int((split == s).sum()), int(y[split == s].sum())) for s in ("train", "val", "test")})

    num_cols = txn_features.numeric_columns(feats)
    cat_cols = txn_features.categorical_columns(feats)
    raw = feats.select(num_cols).to_numpy().astype(np.float64)
    _, stats = signed_log_standardize(raw[tr])
    x_num, _ = signed_log_standardize(raw, stats)
    x_cat = feats.select(cat_cols).to_numpy().astype(np.int64)
    cards = [int(x_cat[:, i].max()) + 1 for i in range(x_cat.shape[1])]
    src = np.asarray(store.src)[idx].astype(np.int64)
    dst = np.asarray(store.dst)[idx].astype(np.int64)
    ts = np.asarray(store.ts)[idx]

    data = build_data(store)
    log.info("graph: %s nodes, %s directed edges (both ways)", data.num_nodes, data.edge_index.shape[1])
    dev = device()
    xn_t = torch.from_numpy(x_num).to(dev)
    xc_t = torch.from_numpy(x_cat).to(dev)
    y_t = torch.from_numpy(y).to(dev)
    pair_all = torch.from_numpy(np.stack([src, dst]))
    fanout = [int(k) for k in args.neighbors.split(",")]
    sampler = NeighborSampler(data, num_neighbors=fanout)
    rng = np.random.default_rng(args.seed)

    def loader(rows: np.ndarray, shuffle: bool, batch: int):
        rows_t = torch.from_numpy(rows)
        return LinkNeighborLoader(
            data,
            num_neighbors=fanout,
            edge_label_index=pair_all[:, rows_t],
            edge_label=rows_t,
            batch_size=batch,
            shuffle=shuffle,
            neighbor_sampler=sampler,
        )

    def forward(model, b):
        b = b.to(dev)
        rows = b.edge_label
        return model(b.x, b.edge_index, b.edge_attr, b.edge_label_index, xn_t[rows], xc_t[rows]), rows

    def predict(model, rows: np.ndarray) -> np.ndarray:
        out = np.zeros(len(y), dtype=np.float64)
        model.eval()
        with torch.no_grad():
            for b in loader(rows, False, 4096):
                logit, r = forward(model, b)
                out[r.cpu().numpy()] = torch.sigmoid(logit).cpu().numpy()
        return out[rows]

    tr_pos, tr_neg = np.flatnonzero(tr & (y == 1)), np.flatnonzero(tr & (y == 0))
    tr_rows, va_rows, te_rows = np.flatnonzero(tr), np.flatnonzero(va), np.flatnonzero(te)

    def epoch_batches(ep):
        neg = rng.choice(tr_neg, size=min(args.neg_per_epoch, len(tr_neg)), replace=False)
        rows = rng.permutation(np.concatenate([np.repeat(tr_pos, args.pos_repeat), neg]))
        return loader(rows, True, args.batch)

    def loss_fn(model, b):
        logit, rows = forward(model, b)
        return bce(logit, y_t[rows])

    scores: dict[str, dict[str, np.ndarray]] = {}
    histories = {}
    for kind in [m for m in args.models.split(",") if m]:
        seed_everything(args.seed)
        model = EdgeClassifier(kind, data.num_features, args.hidden, data.edge_attr.shape[1], x_num.shape[1], cards).to(dev)
        histories[kind] = fit(
            model, epoch_batches, loss_fn, lambda m: predict(m, va_rows), y[va_rows], w[va_rows],
            epochs=args.epochs, patience=args.patience, lr=args.lr, name=f"AML-{kind}",
        )
        scores[kind] = {"train": predict(model, tr_rows), "val": predict(model, va_rows), "test": predict(model, te_rows)}
        OUT.mkdir(parents=True, exist_ok=True)
        torch.save(model.state_dict(), OUT / f"{kind}.pt")

    if not args.skip_xgb:
        acct = data.x.numpy()
        tab = np.concatenate([x_num, x_cat.astype(np.float32), acct[src], acct[dst]], 1)
        (sv, st), info = xgb_scores(tab[tr], y[tr], tab[va], y[va], [tab[va], tab[te]], args.seed)
        scores["xgboost (no graph)"] = {"val": sv, "test": st}
        histories["xgboost (no graph)"] = info

    # ---------------- doubt gate + isomorphism layer -----------------------
    gnn_kinds = [m for m in args.models.split(",") if m]
    gates, taus = {}, {}
    for kind in gnn_kinds:
        tau = choose_tau(scores[kind]["val"], y[va_rows], w[va_rows], iso_cfg)
        taus[kind] = tau
        g_tr = scores[kind]["train"] >= tau
        # topology scorer training set: every gated train positive + capped gated negatives
        pos_rows = tr_rows[g_tr & (y[tr_rows] == 1)]
        neg_rows = tr_rows[g_tr & (y[tr_rows] == 0)]
        if len(neg_rows) > args.iso_train_neg:
            neg_rows = np.sort(rng.choice(neg_rows, args.iso_train_neg, replace=False))
        gates[kind] = {
            "train_rows": np.concatenate([pos_rows, neg_rows]),
            "val": scores[kind]["val"] >= tau,
            "test": scores[kind]["test"] >= tau,
        }
    need = set()
    for g in gates.values():
        need |= set(g["train_rows"].tolist()) | set(va_rows[g["val"]].tolist()) | set(te_rows[g["test"]].tolist())
    need = np.asarray(sorted(need), dtype=np.int64)
    log.info("isomorphism layer on %s gated txns (of %s scored)", f"{len(need):,}", f"{len(y):,}")
    iso_x = iso.run(store, iso.IsoRequest(seeds=[[s, d] for s, d in zip(src[need], dst[need])], center_ms=ts[need]), iso_cfg)
    iso_lookup = {int(r): i for i, r in enumerate(need)}

    def iso_rows(rows):
        return iso_x[[iso_lookup[int(r)] for r in rows]] if len(rows) else np.zeros((0, len(iso.FEATURE_NAMES)), np.float32)

    stage2_info = {}
    for kind in gnn_kinds:
        gv, gt, gtr = gates[kind]["val"], gates[kind]["test"], gates[kind]["train_rows"]
        st2 = Stage2.fit(
            taus[kind], iso_rows(gtr), y[gtr],
            scores[kind]["val"][gv], y[va_rows][gv], w[va_rows][gv], iso_rows(va_rows[gv]),
        )
        scores[f"{kind} + isomorphism"] = {
            "val": st2.rescore(scores[kind]["val"], gv, iso_rows(va_rows[gv])),
            "test": st2.rescore(scores[kind]["test"], gt, iso_rows(te_rows[gt])),
        }
        stage2_info[kind] = {
            "tau": taus[kind],
            "gated_val": int(gv.sum()), "gated_val_pos": int(y[va_rows][gv].sum()),
            "gated_val_population_share": float(w[va_rows][gv].sum() / w[va_rows].sum()),
            "gated_test": int(gt.sum()), "gated_test_pos": int(y[te_rows][gt].sum()),
            "gated_test_population_share": float(w[te_rows][gt].sum() / w[te_rows].sum()),
            **st2.info, "topology_coefficients": st2.coefficients(),
        }

    # ---------------- evaluation -------------------------------------------
    metrics = {}
    for name, s in scores.items():
        _, thr = best_f1(s["val"], y[va_rows], w[va_rows])
        metrics[name] = evaluate(s["test"], y[te_rows], w[te_rows], threshold=thr)
        log.info("%s test %s", name, {k: round(v, 4) for k, v in metrics[name].items() if isinstance(v, float)})

    # topology profile of gated test txns (positives vs negatives)
    topo = {}
    if len(need) and gates:
        gated_test_rows = te_rows[np.any([g["test"] for g in gates.values()], 0)]
        xi = iso_rows(gated_test_rows)
        yy = y[gated_test_rows]
        for j, f in enumerate(iso.FEATURE_NAMES):
            topo[f] = {"laundering": float(xi[yy == 1, j].mean()) if (yy == 1).any() else None,
                       "normal": float(xi[yy == 0, j].mean()) if (yy == 0).any() else None}

    OUT.mkdir(parents=True, exist_ok=True)
    write_json(OUT / "metrics.json", {"test": metrics, "isomorphism": stage2_info, "training": histories,
                                      "topology_profile_gated_test": topo, "args": vars(args),
                                      "targets": {s: [int((split == s).sum()), int(y[split == s].sum())] for s in ("train", "val", "test")}})
    pred = pl.DataFrame({"txn_idx": np.concatenate([idx[va_rows], idx[te_rows]]),
                         "split": ["val"] * len(va_rows) + ["test"] * len(te_rows),
                         "y": np.concatenate([y[va_rows], y[te_rows]]),
                         "weight": np.concatenate([w[va_rows], w[te_rows]])})
    for name, s in scores.items():
        pred = pred.with_columns(pl.Series(f"score_{name}", np.concatenate([s["val"], s["test"]])))
    pred.write_parquet(OUT / "predictions.parquet")
    if len(need):
        pl.DataFrame(iso_x, schema=list(iso.FEATURE_NAMES)).with_columns(pl.Series("txn_idx", idx[need])).write_parquet(OUT / "isomorphism_features.parquet")

    gate_lines = "\n".join(
        f"- **{k}**: tau={v['tau']:.4f}; test gated {v['gated_test']:,} rows "
        f"({v['gated_test_population_share']:.2%} of population) holding {v['gated_test_pos']} of "
        f"{int(y[te_rows].sum())} positives; topology scorer fitted on {v['topology_fit_rows']:,} gated train txns "
        f"({v['topology_fit_pos']} positive); lambda={v.get('lambda', 0.0)} (val gated AP by lambda: {v.get('val_gated_ap_by_lambda')})"
        for k, v in stage2_info.items()
    )
    topo_lines = "| feature | laundering | normal |\n|---|---|---|\n" + "\n".join(
        f"| {f} | {v['laundering'] if v['laundering'] is None else round(v['laundering'], 4)} | {v['normal'] if v['normal'] is None else round(v['normal'], 4)} |"
        for f, v in topo.items()
    )
    report.write(OUT / "summary.md", "AML benchmark - transaction laundering", [
        ("Data", f"Targets (rows, positives): {{train: {int(tr.sum())}/{int(y[tr].sum())}, val: {int(va.sum())}/{int(y[va].sum())}, "
                 f"test: {int(te.sum())}/{int(y[te].sum())}}}. Negatives are uniform samples; metrics are weighted by 1/sampling-rate "
                 "so precision and alert-budget numbers estimate the full population."),
        ("Test metrics", report.table(metrics)),
        ("Doubt gate + isomorphism layer", gate_lines),
        ("Topology profile of gated test transactions (mean)", topo_lines),
        ("Run", f"{time.time() - t_start:.0f}s, args: `{vars(args)}`"),
    ])
    log.info("done in %.0fs -> %s", time.time() - t_start, OUT)


if __name__ == "__main__":
    main()
