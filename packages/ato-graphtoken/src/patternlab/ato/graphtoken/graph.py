"""Access to the preprocessed login graphs (built by the unchanged ``atognn`` package) and graph probes."""

from __future__ import annotations

import numpy as np
from torch_geometric.data import HeteroData

from patternlab.ato.gnn.config import EDGE_TYPES, NODE_TYPES
from patternlab.ato.gnn.graph import GraphStore

from .schema import Config

# keyword arguments of GraphStore.build per structural probe
PROBE_BUILD = {"no_structure": {"drop_sessions": 1.0}}  # keep only the analysed login and its own entities


def open_store(cfg: Config) -> GraphStore:
    context = cfg.path(cfg.data.context_dir)
    if not (context / "members.npz").exists():
        raise FileNotFoundError(f"{context} has no graph context: run the preprocessing steps first (run.sh)")
    return GraphStore(context, use_attack_ip=cfg.data.use_attack_ip, mask_target_success=cfg.data.mask_target_success)


def subsample(store: GraphStore, ids: np.ndarray, negatives: int, seed: int) -> tuple[np.ndarray, np.ndarray]:
    """All ATO targets of ``ids`` plus up to ``negatives`` benign ones (0 = all), with inverse-probability
    weights so weighted metrics estimate the full population."""
    y = store.labels[ids] > 0.5
    pos, neg = ids[y], ids[~y]
    if negatives and negatives < len(neg):
        neg_kept = np.sort(np.random.default_rng(seed).choice(neg, size=negatives, replace=False))
        weight = len(neg) / negatives
    else:
        neg_kept, weight = neg, 1.0
    kept = np.concatenate([pos, neg_kept])
    weights = np.concatenate([np.ones(len(pos)), np.full(len(neg_kept), weight)])
    order = np.argsort(kept)
    return kept[order], weights[order]


def describe(data: HeteroData) -> dict:
    """Node / edge counts of one graph, for printing."""
    nodes = {t: int(data[t].num_nodes) for t in NODE_TYPES}
    edges = {rel: int(data[src, rel, dst].edge_index.shape[1]) for src, rel, dst in EDGE_TYPES}
    return {"nodes": nodes, "edges": edges, "linked_accounts": max(nodes["account"] - 1, 0)}
