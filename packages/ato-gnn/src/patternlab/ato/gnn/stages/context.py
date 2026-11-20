"""Step 4: for every sampled login, collect the logins that form its graph and compute its tabular features.

Outputs (``--out``):
  targets.parquet          one row per analysed login: label, fold, inner_val, scenario, graph size, hard flag
  target_features.npy      float32 [n_targets, n_features] Freeman / account / login / graph features
  sessions.parquet         every login referenced by any graph (entity codes, rewritten timestamps)
  members.npz              CSR membership: graph t = sessions idx[ptr[t]:ptr[t+1]], target login first
  meta.json                config, feature names and statistics, graph-size statistics
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import numpy as np
import polars as pl

from ..config import CONTEXT_DIR, EMBED_TOP_K, ENTITY_TYPES, REORDER_DIR, SAMPLE_DIR, STORE_DIR
from ..context import TIME_BITS, ContextBuilder, ContextConfig, pair_key
from ..features import LOGIN_FEATURES, FeatureConfig, TabularFeatures, login_features
from ..store import load_store, store_meta
from ..utils import read_json, setup_logging, timed, write_json

log = logging.getLogger(__name__)

SESSION_COLUMNS = ("user", "ts_ms", "rtt", "success", "attack_ip", "ato", *ENTITY_TYPES)


def main(argv: list[str] | None = None) -> None:
    d, fd = ContextConfig(), FeatureConfig()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--store", type=Path, default=STORE_DIR)
    p.add_argument("--sample", type=Path, default=SAMPLE_DIR)
    p.add_argument("--out", type=Path, default=CONTEXT_DIR)
    p.add_argument("--reorder", action="store_true", help="apply the reorder step's ATO timestamp overrides")
    p.add_argument("--overrides", type=Path, default=REORDER_DIR / "overrides.parquet")
    p.add_argument("--window-days", type=float, default=d.window_days, help="neighbourhood (other accounts) window")
    p.add_argument("--own-window-days", type=float, default=d.own_window_days, help="the account's own history window")
    p.add_argument("--global-window-days", type=float, default=fd.global_window_days, help="window of global value popularity")
    p.add_argument("--link-types", nargs="+", choices=ENTITY_TYPES, default=list(d.link_types),
                   help="entity nodes through which other accounts are pulled in")
    p.add_argument("--max-history", type=int, default=d.max_history, help="own logins per graph")
    p.add_argument("--max-link-per-entity", type=int, default=d.max_link_per_entity, help="other-account logins per shared entity")
    p.add_argument("--max-neighbor-accounts", type=int, default=d.max_neighbor_accounts)
    p.add_argument("--max-neighbor-history", type=int, default=d.max_neighbor_history, help="logins per linked account")
    p.add_argument("--max-nodes", type=int, default=d.max_nodes, help="session nodes per graph")
    p.add_argument("--chunk-size", type=int, default=d.chunk_size, help="targets expanded at once (memory knob)")
    args = p.parse_args(argv)
    setup_logging()

    cfg = ContextConfig(
        window_days=args.window_days,
        own_window_days=args.own_window_days,
        link_types=tuple(args.link_types),
        max_history=args.max_history,
        max_link_per_entity=args.max_link_per_entity,
        max_neighbor_accounts=args.max_neighbor_accounts,
        max_neighbor_history=args.max_neighbor_history,
        max_nodes=args.max_nodes,
        chunk_size=args.chunk_size,
    )
    feature_cfg = FeatureConfig(own_window_days=args.own_window_days, global_window_days=args.global_window_days)
    sample_meta = read_json(args.sample / "meta.json")
    max_rows = sample_meta["max_rows"]
    overrides = args.overrides if args.reorder else None
    if overrides is not None and not overrides.exists():
        raise FileNotFoundError(f"{overrides} not found: run the reorder step first")
    sample = pl.read_parquet(args.sample / "sample.parquet")
    log.info("targets: %d  max_rows: %d  reordered ATO: %s", sample.height, max_rows, overrides is not None)

    with timed(log, "load store"):
        store = load_store(
            ["user", "ts_ms", "success", "attack_ip", *ENTITY_TYPES],
            store_dir=args.store,
            max_rows=max_rows,
            overrides=overrides,
        )
    row_id = store["row_id"].to_numpy()
    targets = np.searchsorted(row_id, sample["row_id"].to_numpy())
    if not np.array_equal(row_id[targets], sample["row_id"].to_numpy()):
        raise ValueError("sample rows missing from the store (different --max-rows?)")
    user = store["user"].to_numpy()
    ts = store["ts_ms"].to_numpy()
    ts_rel = ts - ts.min()  # reordered dormant ATO may precede the original dataset start
    if ts_rel.max() >= 1 << TIME_BITS:
        raise ValueError("time span does not fit in TIME_BITS")
    codes = {t: store[t].to_numpy() for t in ENTITY_TYPES}
    success = store["success"].to_numpy()
    attack = store["attack_ip"].to_numpy()
    del store

    with timed(log, "build graph indexes"):
        builder = ContextBuilder(user, ts_rel, {t: codes[t] for t in cfg.link_types}, cfg)
    counts, rows = [], []
    with timed(log, "expand graphs"):
        for start in range(0, len(targets), cfg.chunk_size):
            c, r = builder.expand(targets[start : start + cfg.chunk_size])
            counts.append(c)
            rows.append(r)
            log.info("  %d / %d targets, %d memberships",
                     min(start + cfg.chunk_size, len(targets)), len(targets), sum(map(len, rows)))
    del builder
    counts = np.concatenate(counts)
    rows = np.concatenate(rows)
    ptr = np.r_[0, np.cumsum(counts)].astype(np.int64)
    uniq, local = np.unique(rows, return_inverse=True)

    graph_of = np.repeat(np.arange(len(targets)), counts)
    other = user[rows] != np.repeat(user[targets], counts)
    other_sessions = np.bincount(graph_of[other], minlength=len(targets))
    linked_accounts = np.bincount(np.unique(pair_key(graph_of[other], user[rows][other])) >> 32, minlength=len(targets))
    del rows, graph_of, other

    with timed(log, "tabular features"):
        columns = TabularFeatures(user, ts_rel, codes, success, attack, feature_cfg).compute(targets)
    del user, ts, ts_rel, codes, success, attack

    with timed(log, f"load {len(uniq)} referenced sessions"):
        sessions = load_store(
            SESSION_COLUMNS, store_dir=args.store, max_rows=max_rows, overrides=overrides, row_ids=row_id[uniq]
        )
    if not np.array_equal(sessions["row_id"].to_numpy(), row_id[uniq]):
        raise ValueError("session table does not line up with the membership index")

    log_rtt = np.log1p(sessions["rtt"].drop_nulls().to_numpy())
    rtt_mean = float(log_rtt.mean()) if log_rtt.size else 0.0
    rtt_std = float(log_rtt.std() + 1e-6) if log_rtt.size else 1.0
    target_session = local[ptr[:-1]]
    login = login_features(sessions.select(pl.all().gather(target_session)), rtt_mean, rtt_std)
    for i, name in enumerate(LOGIN_FEATURES):
        columns[f"login_{name}"] = login[:, i]
    columns["graph_n_sessions"] = np.log1p(counts).astype(np.float32)
    columns["graph_n_other_sessions"] = np.log1p(other_sessions).astype(np.float32)
    columns["graph_n_linked_accounts"] = np.log1p(linked_accounts).astype(np.float32)
    names = list(columns)
    features = np.column_stack([columns[n] for n in names]).astype(np.float32)
    del columns

    hard = (login[:, LOGIN_FEATURES.index("attack_ip")] > 0) | (features[:, names.index("country_seen")] == 0)
    out = sample.with_columns(
        pl.Series("target", np.arange(sample.height)),
        pl.Series("session", target_session.astype(np.int32)),
        pl.Series("n_sessions", counts.astype(np.int32)),
        pl.Series("n_other_sessions", other_sessions.astype(np.int32)),
        pl.Series("n_linked_accounts", linked_accounts.astype(np.int32)),
        pl.Series("hard", hard),
    )
    if overrides is not None:
        out = out.join(
            pl.read_parquet(overrides).select("row_id", "scenario"), on="row_id", how="left", maintain_order="left"
        )
    else:
        out = out.with_columns(pl.lit(None, dtype=pl.String).alias("scenario"))

    args.out.mkdir(parents=True, exist_ok=True)
    out.write_parquet(args.out / "targets.parquet")
    np.save(args.out / "target_features.npy", features)
    sessions.write_parquet(args.out / "sessions.parquet")
    np.savez(args.out / "members.npz", ptr=ptr, idx=local.astype(np.int32))

    vocab_sizes = store_meta(args.store)["vocab_sizes"]
    graph_stats = {
        "mean_sessions": float(counts.mean()),
        "p50_sessions": float(np.percentile(counts, 50)),
        "p95_sessions": float(np.percentile(counts, 95)),
        "max_sessions": int(counts.max()),
        "share_with_other_accounts": float((other_sessions > 0).mean()),
        "mean_linked_accounts": float(linked_accounts.mean()),
    }
    log.info("graphs: %s", graph_stats)
    log.info("%d tabular features; mean by label:\n%s", len(names),
             pl.DataFrame(features, schema=names).with_columns(out["label"]).group_by("label").mean()
             .select("label", "freeman_score", "country_seen", "ip_seen", "acc_n_window", "acc_fail_24h"))
    write_json(
        args.out / "meta.json",
        {
            "config": cfg.__dict__,
            "feature_config": feature_cfg.__dict__,
            "store": str(args.store),
            "max_rows": max_rows,
            "n_folds": sample_meta["folds"],
            "reorder": str(overrides) if overrides else None,
            "n_targets": out.height,
            "n_sessions": sessions.height,
            "rtt_log_mean": rtt_mean,
            "rtt_log_std": rtt_std,
            "embed_vocab": {t: min(EMBED_TOP_K[t], vocab_sizes[t]) for t in ENTITY_TYPES},
            "feature_names": names,
            "feature_mean": features.mean(0),
            "feature_std": features.std(0) + 1e-6,
            "graph_stats": graph_stats,
        },
    )


if __name__ == "__main__":
    main()
