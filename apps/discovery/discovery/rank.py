"""Topology shapes around each seed, grouped into ranked candidate patterns.

Uses the benchmark isomorphism layer (apps/benchmark/common/isomorphism.py): the same
local graph, connected induced subgraphs and invariant distance to the nine templates.
Unlike ``describe_graph`` (which keeps only distances), the matched account set is kept,
because it is the evidence the analyst needs.
"""

from __future__ import annotations

import hashlib
import logging
import math
import multiprocessing as mp
import time
from typing import Any

import numpy as np
import polars as pl

from common import isomorphism as iso
from common.config import MS_PER_DAY, IsoConfig

log = logging.getLogger("discovery.rank")
HUB_SEEDS = 200

SHAPE_TEXT = {
    "chain": "chain: money hops through a line of intermediary accounts",
    "smurf_split": "smurfing split: one account sends to many receivers",
    "smurf_merge": "smurfing merge: many senders pay into one account",
    "parallel": "parallel: money splits into several paths and comes back together",
    "star": "star: several accounts pay into one core account that pays several others",
    "reticular_incomplete": "incomplete reticular: two layers of accounts with cross links",
    "cycle": "cycle: money returns to where it started through a split section",
    "reticular_complete": "complete reticular: a dense set of accounts all paying each other",
    "tree": "tree: repeated splitting into smaller and smaller transfers",
}


def iso_config(cfg: dict[str, Any], workers: int) -> IsoConfig:
    c = cfg["iso"]
    return IsoConfig(
        window_before_days=float(c["window_before_days"]),
        window_after_days=float(c["window_after_days"]),
        hop1_children=int(c["hop1_children"]),
        hop2_children=int(c["hop2_children"]),
        max_nodes=int(c["max_nodes"]),
        subsets_per_size=int(c["subsets_per_size"]),
        workers=workers,
    )


def best_shape(adj: np.ndarray, weight: np.ndarray, seed_idx: list[int], subsets_per_size: int):
    """(distance, template, subset) of the closest template; ties -> more money, template order."""

    subsets = iso.connected_subsets(adj, weight, seed_idx, set(iso.SIZES), subsets_per_size)
    best = None
    for k, sets in subsets.items():
        if not sets:
            continue
        batch = np.stack([adj[np.ix_(s, s)] for s in sets])
        sig = iso.signatures(batch)
        money = np.array([weight[np.ix_(s, s)].sum() for s in sets])
        for t_order, (t, (tk, _)) in enumerate(iso.TEMPLATES.items()):
            if tk != k:
                continue
            d = iso.distance(sig, iso._TEMPLATE_SIGS[t])
            j = int(np.lexsort((-money, d))[0])
            key = (round(float(d[j]), 9), -float(money[j]), t_order)
            if best is None or key < best[0]:
                best = (key, t, sets[j])
    if best is None:
        return None
    (d, _, _), t, s = best
    return d, t, tuple(int(x) for x in s)


def _shape_one(job):
    txn_idx, seed_nodes, lo, hi, cfg, max_distance = job
    nodes, adj, weight = iso.local_graph(seed_nodes, lo, hi, cfg)
    seed_idx = list(range(len(dict.fromkeys(seed_nodes))))
    found = best_shape(adj, weight, seed_idx, cfg.subsets_per_size)
    if found is None or found[0] > max_distance:
        return None
    d, t, s = found
    sub = adj[np.ix_(s, s)]
    members = [int(nodes[i]) for i in s]
    edges = [(members[i], members[j]) for i, j in zip(*np.nonzero(sub))]
    return {
        "txn_idx": int(txn_idx),
        "template": t,
        "distance": float(d),
        "members": members,
        "edges": edges,
        "lo": int(lo),
        "hi": int(hi),
        "cycle_through_seed": bool(iso._has_cycle_through(adj, 0)),
    }


def shape_seeds(store, seeds: pl.DataFrame, cfg: dict[str, Any], workers: int) -> list[dict]:
    t0 = time.time()
    icfg = iso_config(cfg, workers)
    iso._G.clear()
    iso.init_worker_arrays(
        np.asarray(store.ev_ptr),
        np.asarray(store.ev_ts),
        np.asarray(store.ev_cp),
        np.asarray(store.ev_dir),
        np.asarray(store.ev_amount, dtype=np.float64),
    )
    before = int(icfg.window_before_days * MS_PER_DAY)
    after = int(icfg.window_after_days * MS_PER_DAY)
    src, dst, ts = np.asarray(store.src), np.asarray(store.dst), np.asarray(store.ts)
    max_d = float(cfg["iso"]["max_distance"])
    jobs = []
    for i in seeds["txn_idx"].to_list():
        s, d = int(src[i]), int(dst[i])
        nodes = [s] if s == d else [s, d]
        c = int(ts[i])
        jobs.append((i, nodes, c - before, c + after, icfg, max_d))
    if workers > 1 and len(jobs) > 64:
        with mp.get_context("fork").Pool(workers) as pool:
            rows = pool.map(_shape_one, jobs, chunksize=8)
    else:
        rows = [_shape_one(j) for j in jobs]
    out = [r for r in rows if r is not None]
    log.info("shapes: %s of %s seeds matched a template in %.0fs", len(out), len(jobs), time.time() - t0)
    return out


class _UF:
    def __init__(self, n: int):
        self.p = list(range(n))

    def find(self, a: int) -> int:
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def _edge_txns(store, u: int, v: int, lo: int, hi: int) -> np.ndarray:
    """Txn indices u -> v with lo <= ts <= hi."""

    ptr = store.ev_ptr
    p0, p1 = int(ptr[u]), int(ptr[u + 1])
    ts = np.asarray(store.ev_ts[p0:p1])
    a = p0 + int(np.searchsorted(ts, lo, side="left"))
    b = p0 + int(np.searchsorted(ts, hi, side="right"))
    cp = np.asarray(store.ev_cp[a:b])
    d = np.asarray(store.ev_dir[a:b])
    return np.asarray(store.ev_txn[a:b])[(cp == v) & (d == 1)]


def build_candidates(store, seeds: pl.DataFrame, shapes: list[dict], cfg: dict[str, Any]) -> list[dict]:
    """Group shaped seeds (same template, >= merge_overlap shared accounts) and rank them."""

    rcfg = cfg["rank"]
    seed_info = {r["txn_idx"]: (r["score"], r["reasons"]) for r in seeds.iter_rows(named=True)}
    shapes = sorted(shapes, key=lambda r: r["txn_idx"])
    uf = _UF(len(shapes))
    by_template: dict[str, list[int]] = {}
    for i, s in enumerate(shapes):
        by_template.setdefault(s["template"], []).append(i)
    overlap = int(rcfg["merge_overlap"])
    for idx in by_template.values():
        owner: dict[int, list[int]] = {}
        for i in idx:
            for m in set(shapes[i]["members"]):
                owner.setdefault(m, []).append(i)
        pair_count: dict[tuple[int, int], int] = {}
        for lst in owner.values():
            if len(lst) > HUB_SEEDS:  # a hub shared by many seeds would glue unrelated rings
                continue
            for a_ in range(len(lst)):
                for b_ in range(a_ + 1, len(lst)):
                    key = (lst[a_], lst[b_])
                    pair_count[key] = pair_count.get(key, 0) + 1
        for (a, b), c in sorted(pair_count.items()):
            if c >= overlap:
                uf.union(a, b)

    groups: dict[int, list[int]] = {}
    for i in range(len(shapes)):
        groups.setdefault(uf.find(i), []).append(i)

    account_of = store.nodes["account_id"].to_list()
    amount, ts = np.asarray(store.amount), np.asarray(store.ts)
    weights = rcfg.get("shape_weight") or {}
    cands = []
    for members_idx in groups.values():
        g = [shapes[i] for i in members_idx]
        template = g[0]["template"]
        accounts = sorted({m for s in g for m in s["members"]})
        if len(accounts) < int(rcfg["min_accounts"]):
            continue
        lo, hi = min(s["lo"] for s in g), max(s["hi"] for s in g)
        edges = sorted({e for s in g for e in s["edges"]})
        txns = np.unique(np.concatenate([_edge_txns(store, u, v, lo, hi) for u, v in edges] or [np.zeros(0, np.int32)]))
        if len(txns) == 0:
            continue
        money = float(amount[txns].sum())
        best_seed = max(g, key=lambda s: (seed_info[s["txn_idx"]][0], -s["txn_idx"]))
        score, reasons = seed_info[best_seed["txn_idx"]]
        distance = min(s["distance"] for s in g)
        rank_score = (
            score
            * float(weights.get(template, 1.0))
            * (1.0 - distance)
            * math.log1p(money)
            * math.log1p(len(accounts))
        )
        names = [account_of[a] for a in accounts]
        cid = "C" + hashlib.sha256((template + "|" + "|".join(sorted(names))).encode()).hexdigest()[:10]
        cands.append(
            {
                "candidate_id": cid,
                "template": template,
                "distance": distance,
                "accounts": accounts,
                "edges": edges,
                "txns": txns,
                "money": money,
                "n_txn": int(len(txns)),
                "first_ms": int(ts[txns].min()),
                "last_ms": int(ts[txns].max()),
                "seed_score": float(score),
                "rank_score": float(rank_score),
                "n_seeds": len(g),
                "reasons": list(reasons),
                "cycle": any(s["cycle_through_seed"] for s in g),
            }
        )
    cands.sort(key=lambda c: (-round(c["rank_score"], 9), c["candidate_id"]))
    for r, c in enumerate(cands, 1):
        c["rank"] = r
    log.info("candidates: %s groups from %s shaped seeds", len(cands), len(shapes))
    return cands
