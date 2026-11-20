"""Topology isomorphism layer after He et al., "An Efficient Solution to Detect
Common Topologies in Money Launderings Based on Coupling and Connection",
IEEE Intelligent Systems 36(1), 2021.

Used only on items the GNN already doubts (see ``common.doubt``). For each one:

1. Build its local transaction graph: the seed account(s), their strongest
   counterparties (hop 1) and those counterparties' strongest counterparties
   (hop 2), from transactions inside a time window around the item.
2. Enumerate connected induced subgraphs that contain the seed(s), of the same
   size as each ML template ("combination for all subgraphs", Fig. 11).
3. Compare every subgraph with every template using the paper's steps:
     - add a universal vertex connected to every vertex (step 1)
     - count closed triangles over all 3-vertex combinations (steps 2-5),
       i.e. trace(A^3)/6, and the global clustering coefficient (eq. 2-5)
     - vertex adjacency and edge adjacency (line graph) matrices (step 7)
     - their degree sequences (row sums) must be permutations of each other (8-9)
     - their singular value spectra must be equinumerous (10-11)
   plus, because money flow is directed, the (out, in) degree pair sequence.
   Two graphs are declared isomorphic when every invariant matches; otherwise
   a distance in [0, 1] is computed (step 13). Our distance is the mean
   Bray-Curtis dissimilarity of the invariants (0 = isomorphic signature).
   The paper's last refinement (step 12, comparing maximal linearly
   independent singular-vector systems for repeated singular values) is not
   implemented, so "isomorphic" here means "all of the paper's invariants agree".
4. Emit per-template minimum distance and match flags, plus whole-local-graph
   statistics (triangles, clustering, directed cycle through the seed).

Templates are the paper's eight topologies (Fig. 3-10); smurfing is kept as
both of its directions (split and merge), giving nine templates.
"""

from __future__ import annotations

import itertools
import logging
import multiprocessing as mp
import time
from collections import defaultdict
from dataclasses import dataclass

import numpy as np

from .config import MS_PER_DAY, IsoConfig

log = logging.getLogger("isomorphism")

# --------------------------------------------------------------------------
# Templates (directed edge lists). Node 0 is where the dirty money enters.
# --------------------------------------------------------------------------
TEMPLATES: dict[str, tuple[int, list[tuple[int, int]]]] = {
    # Fig. 3 chain: source -> intermediaries -> receiver
    "chain": (5, [(0, 1), (1, 2), (2, 3), (3, 4)]),
    # Fig. 4 left: smurfing split (one sender, many small transfers)
    "smurf_split": (5, [(0, 1), (0, 2), (0, 3), (0, 4)]),
    # Fig. 4 right: smurfing merge (many senders, one receiver)
    "smurf_merge": (5, [(1, 0), (2, 0), (3, 0), (4, 0)]),
    # Fig. 5 parallel structure: split then parallel chains then merge
    "parallel": (5, [(0, 1), (0, 2), (0, 3), (1, 4), (2, 4), (3, 4)]),
    # Fig. 6 star: every member goes through the core account A
    "star": (7, [(1, 0), (2, 0), (3, 0), (0, 4), (0, 5), (0, 6)]),
    # Fig. 7 incomplete reticular: two layers, cross links, no central node
    "reticular_incomplete": (6, [(0, 4), (1, 3), (1, 5), (2, 4)]),
    # Fig. 8 cycle with a parallel section: A->B->{C,D}->E->F->A
    "cycle": (6, [(0, 1), (1, 2), (1, 3), (2, 4), (3, 4), (4, 5), (5, 0)]),
    # Fig. 9 complete reticular: dense maze of links in both directions
    "reticular_complete": (5, [(i, j) for i in range(5) for j in range(5) if i != j]),
    # Fig. 10 tree: repeated smurfing
    "tree": (7, [(0, 1), (0, 2), (1, 3), (1, 4), (2, 5), (2, 6)]),
}
TEMPLATE_NAMES = tuple(TEMPLATES)
SIZES = tuple(sorted({k for k, _ in TEMPLATES.values()}))
K_MAX = max(SIZES)
_COMPONENTS = ("triangles", "vdeg", "edeg", "sv_vertex", "sv_edge", "out_seq", "in_seq")


def _adj(k: int, edges: list[tuple[int, int]]) -> np.ndarray:
    a = np.zeros((k, k), dtype=np.float64)
    for i, j in edges:
        a[i, j] = 1.0
    return a


# --------------------------------------------------------------------------
# Invariants (batched over m graphs of the same size k)
# --------------------------------------------------------------------------
_PAIR_CACHE: dict[int, tuple[np.ndarray, np.ndarray]] = {}


def _line_graph_basis(n: int) -> tuple[np.ndarray, np.ndarray]:
    """All vertex pairs of an n-vertex graph and which pairs share an endpoint."""

    if n not in _PAIR_CACHE:
        pairs = np.array(list(itertools.combinations(range(n), 2)), dtype=np.int64)
        share = (
            (pairs[:, None, 0] == pairs[None, :, 0])
            | (pairs[:, None, 0] == pairs[None, :, 1])
            | (pairs[:, None, 1] == pairs[None, :, 0])
            | (pairs[:, None, 1] == pairs[None, :, 1])
        ).astype(np.float64)
        np.fill_diagonal(share, 0.0)
        _PAIR_CACHE[n] = (pairs, share)
    return _PAIR_CACHE[n]


def signatures(a: np.ndarray) -> dict[str, np.ndarray]:
    """Invariants of directed 0/1 adjacency batch ``a`` (m, k, k)."""

    m, k, _ = a.shape
    a = a.astype(np.float64).copy()
    idx = np.arange(k)
    a[:, idx, idx] = 0.0
    u = ((a + a.transpose(0, 2, 1)) > 0).astype(np.float64)
    # step 1: universal vertex
    n = k + 1
    ua = np.ones((m, n, n), dtype=np.float64)
    ua[:, :k, :k] = u
    ua[:, np.arange(n), np.arange(n)] = 0.0
    # steps 2-5: closed triangles of every 3-vertex combination = trace(A^3) / 6
    tri = np.einsum("mii->m", ua @ ua @ ua) / 6.0
    # step 7-9: vertex / edge adjacency degree sequences
    vdeg = np.sort(ua.sum(2), axis=1)
    pairs, share = _line_graph_basis(n)
    e = ua[:, pairs[:, 0], pairs[:, 1]]
    lg = share[None] * e[:, :, None] * e[:, None, :]
    edeg = np.sort(lg.sum(2), axis=1)
    # step 10-11: singular values (symmetric matrices -> |eigenvalues|)
    sv_v = np.sort(np.abs(np.linalg.eigvalsh(ua)), axis=1)
    sv_e = np.sort(np.abs(np.linalg.eigvalsh(lg)), axis=1)
    # direction: sorted (out, in) degree pairs of the original digraph
    out_d = a.sum(2)
    in_d = a.sum(1)
    key = out_d * (k + 1) + in_d
    order = np.argsort(key, axis=1, kind="stable")
    out_seq = np.take_along_axis(out_d, order, 1)
    in_seq = np.take_along_axis(in_d, order, 1)
    return {
        "triangles": tri[:, None],
        "vdeg": vdeg,
        "edeg": edeg,
        "sv_vertex": sv_v,
        "sv_edge": sv_e,
        "out_seq": out_seq,
        "in_seq": in_seq,
    }


def distance(sig_a: dict[str, np.ndarray], sig_b: dict[str, np.ndarray]) -> np.ndarray:
    """Mean Bray-Curtis dissimilarity across invariants, broadcast (m,) vs (1,). In [0, 1]."""

    total = 0.0
    for c in _COMPONENTS:
        x, y = sig_a[c], sig_b[c]
        num = np.abs(x - y).sum(1)
        den = np.abs(x).sum(1) + np.abs(y).sum(1)
        total = total + np.where(den > 0, num / np.maximum(den, 1e-12), 0.0)
    return total / len(_COMPONENTS)


_TEMPLATE_SIGS: dict[str, dict[str, np.ndarray]] = {
    name: signatures(_adj(k, edges)[None]) for name, (k, edges) in TEMPLATES.items()
}


def graph_distance(a: np.ndarray, b: np.ndarray) -> float:
    """Distance between two directed graphs of the same size (0 = isomorphic signature)."""

    return float(distance(signatures(a[None]), signatures(b[None]))[0])


# --------------------------------------------------------------------------
# Local graph around a doubtful item
# --------------------------------------------------------------------------
_G: dict[str, np.ndarray] = {}


def init_worker_arrays(ptr, ev_ts, ev_cp, ev_dir, ev_amount) -> None:
    _G.update(ptr=ptr, ts=ev_ts, cp=ev_cp, dir=ev_dir, amt=ev_amount)


def _flows(acc: int, lo: int, hi: int) -> dict[tuple[int, int], float]:
    """(counterparty, dir) -> summed amount for acc's events in [lo, hi]."""

    p0, p1 = int(_G["ptr"][acc]), int(_G["ptr"][acc + 1])
    ts = _G["ts"][p0:p1]
    a = p0 + int(np.searchsorted(ts, lo, side="left"))
    b = p0 + int(np.searchsorted(ts, hi, side="right"))
    if b <= a:
        return {}
    cp = _G["cp"][a:b]
    d = _G["dir"][a:b]
    amt = _G["amt"][a:b]
    keys = cp.astype(np.int64) * 2 + d
    uniq, inv = np.unique(keys, return_inverse=True)
    sums = np.bincount(inv, weights=amt)
    return {(int(k_ // 2), int(k_ % 2)): float(s) for k_, s in zip(uniq, sums)}


def _top(flows: dict[tuple[int, int], float], cap: int, exclude: set[int]) -> list[int]:
    out = []
    for direction in (0, 1):
        items = sorted(
            ((s, cp) for (cp, d), s in flows.items() if d == direction and cp not in exclude),
            reverse=True,
        )[:cap]
        out.extend(cp for _, cp in items)
    return out


def local_graph(seeds: list[int], lo: int, hi: int, cfg: IsoConfig):
    nodes = list(dict.fromkeys(seeds))
    in_set = set(nodes)
    flows_cache = {}

    def flows(v):
        if v not in flows_cache:
            flows_cache[v] = _flows(v, lo, hi)
        return flows_cache[v]

    hop1 = []
    for s in list(nodes):
        for v in _top(flows(s), cfg.hop1_children, in_set):
            if v not in in_set and len(nodes) < cfg.max_nodes:
                nodes.append(v)
                in_set.add(v)
                hop1.append(v)
    for v in hop1:
        for w in _top(flows(v), cfg.hop2_children, in_set):
            if w not in in_set and len(nodes) < cfg.max_nodes:
                nodes.append(w)
                in_set.add(w)
    pos = {v: i for i, v in enumerate(nodes)}
    n = len(nodes)
    adj = np.zeros((n, n), dtype=np.float64)
    weight = np.zeros((n, n), dtype=np.float64)
    for v in nodes:
        for (cp, d), s in flows(v).items():
            if d == 1 and cp in pos and cp != v:
                adj[pos[v], pos[cp]] = 1.0
                weight[pos[v], pos[cp]] += s
    return nodes, adj, weight


def connected_subsets(adj: np.ndarray, weight: np.ndarray, seeds: list[int], sizes, cap: int):
    """Connected induced vertex sets containing ``seeds`` (indices), grown by edge weight."""

    und = (adj + adj.T) > 0
    w = weight + weight.T
    out: dict[int, list[tuple[int, ...]]] = {}
    level = [tuple(sorted(set(seeds)))]
    size = len(level[0])
    max_size = max(sizes)
    if size in sizes:
        out[size] = level
    while size < max_size and level:
        nxt: dict[tuple[int, ...], float] = {}
        for s in level:
            members = list(s)
            frontier = np.flatnonzero(und[members].any(0))
            frontier = [v for v in frontier if v not in s]
            frontier.sort(key=lambda v: -w[members, v].sum())
            for v in frontier:
                key = tuple(sorted(s + (v,)))
                if key not in nxt:
                    nxt[key] = w[np.ix_(key, key)].sum()
            if len(nxt) >= cap * 4:
                break
        level = [k for k, _ in sorted(nxt.items(), key=lambda kv: -kv[1])[:cap]]
        size += 1
        if size in sizes:
            out[size] = level
    return out


def _has_cycle_through(adj: np.ndarray, start: int) -> float:
    """Directed cycle through ``start`` in the local graph (Fig. 8)."""

    seen = set()
    stack = list(np.flatnonzero(adj[start]))
    while stack:
        v = int(stack.pop())
        if v == start:
            return 1.0
        if v in seen:
            continue
        seen.add(v)
        stack.extend(int(x) for x in np.flatnonzero(adj[v]))
    return 0.0


FEATURE_NAMES: tuple[str, ...] = (
    *(f"iso_d_{t}" for t in TEMPLATE_NAMES),
    *(f"iso_match_{t}" for t in TEMPLATE_NAMES),
    "iso_best_distance",
    "iso_any_match",
    "iso_local_nodes",
    "iso_local_edges",
    "iso_local_triangles",
    "iso_local_clustering",
    "iso_cycle_through_seed",
    "iso_reciprocity",
    "iso_seed_fan_out",
    "iso_seed_fan_in",
    "iso_subgraphs_tested",
)


def describe(seeds: list[int], lo: int, hi: int, cfg: IsoConfig) -> np.ndarray:
    nodes, adj, weight = local_graph(seeds, lo, hi, cfg)
    return describe_graph(adj, weight, list(range(len(dict.fromkeys(seeds)))), cfg.subsets_per_size)


def describe_graph(adj: np.ndarray, weight: np.ndarray, seed_idx: list[int], subsets_per_size: int) -> np.ndarray:
    """Isomorphism features of a given directed local graph; ``seed_idx`` must be connected."""

    nodes = range(len(adj))
    feats = dict.fromkeys(FEATURE_NAMES, 0.0)
    for t in TEMPLATE_NAMES:
        feats[f"iso_d_{t}"] = 1.0
    subsets = connected_subsets(adj, weight, seed_idx, set(SIZES), subsets_per_size)
    tested = 0
    for k, sets in subsets.items():
        if not sets:
            continue
        batch = np.stack([adj[np.ix_(s, s)] for s in sets])
        sig = signatures(batch)
        tested += len(sets)
        for t, (tk, _) in TEMPLATES.items():
            if tk != k:
                continue
            d = distance(sig, _TEMPLATE_SIGS[t])
            feats[f"iso_d_{t}"] = float(d.min())
            feats[f"iso_match_{t}"] = float((d < 1e-9).sum())
    u = ((adj + adj.T) > 0).astype(np.float64)
    tri3 = float(np.trace(u @ u @ u))
    deg = u.sum(1)
    denom = float((deg * (deg - 1)).sum())
    n_edges = float(adj.sum())
    feats.update(
        iso_best_distance=min(feats[f"iso_d_{t}"] for t in TEMPLATE_NAMES),
        iso_any_match=float(any(feats[f"iso_match_{t}"] > 0 for t in TEMPLATE_NAMES)),
        iso_local_nodes=float(len(nodes)),
        iso_local_edges=n_edges,
        iso_local_triangles=tri3 / 6.0,
        iso_local_clustering=tri3 / denom if denom > 0 else 0.0,  # eq. (4)
        iso_cycle_through_seed=_has_cycle_through(adj, 0),
        iso_reciprocity=float((adj * adj.T).sum() / n_edges) if n_edges else 0.0,
        iso_seed_fan_out=float(adj[0].sum()),
        iso_seed_fan_in=float(adj[:, 0].sum()),
        iso_subgraphs_tested=float(tested),
    )
    return np.array([feats[f] for f in FEATURE_NAMES], dtype=np.float32)


def _work(job):
    seeds, lo, hi, cfg = job
    return describe(seeds, lo, hi, cfg)


@dataclass
class IsoRequest:
    seeds: list[list[int]]  # per item: seed node ids (first = anchor)
    center_ms: np.ndarray   # per item: time the window is centred on


def run(store, req: IsoRequest, cfg: IsoConfig) -> np.ndarray:
    """Isomorphism features for each requested item, shape (n, len(FEATURE_NAMES))."""

    t0 = time.time()
    if not _G:
        init_worker_arrays(
            np.asarray(store.ev_ptr),
            np.asarray(store.ev_ts),
            np.asarray(store.ev_cp),
            np.asarray(store.ev_dir),
            np.asarray(store.ev_amount, dtype=np.float64),
        )
    before = int(cfg.window_before_days * MS_PER_DAY)
    after = int(cfg.window_after_days * MS_PER_DAY)
    jobs = [
        (list(map(int, s)), int(c) - before, int(c) + after, cfg)
        for s, c in zip(req.seeds, req.center_ms)
    ]
    if not jobs:
        return np.zeros((0, len(FEATURE_NAMES)), dtype=np.float32)
    if cfg.workers > 1 and len(jobs) > 64:
        with mp.get_context("fork").Pool(cfg.workers) as pool:
            rows = pool.map(_work, jobs, chunksize=16)
    else:
        rows = [_work(j) for j in jobs]
    log.info("isomorphism layer: %s items in %.0fs", f"{len(jobs):,}", time.time() - t0)
    return np.stack(rows)


def template_self_check() -> dict[str, dict[str, float]]:
    """Pairwise template distances (diagonal must be 0) - a sanity table for the README."""

    out: dict[str, dict[str, float]] = defaultdict(dict)
    for a, (ka, ea) in TEMPLATES.items():
        for b, (kb, eb) in TEMPLATES.items():
            if ka == kb:
                out[a][b] = round(graph_distance(_adj(ka, ea), _adj(kb, eb)), 4)
    return dict(out)
