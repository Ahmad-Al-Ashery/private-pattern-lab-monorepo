"""Which logins make up the graph of each analysed row, computed for all targets at once with numpy.

For a target login r of account u at time t:

  0. r itself
  1. u's own logins in [t - own_window, t)                                (max_history, newest first)
  2. logins of *other* accounts in [t - window, t) that share an entity   (max_link_per_entity per entity)
     node (IP, UA, ...) with r or with u's own logins
  3. those linked accounts' own logins in [t - window, t)                 (max_neighbor_history per account)

The account's own history uses a longer window (default 90 days) than the neighbourhood (14 days):
comparing the login with the owner's habits needs history, while other accounts only matter recently.
Linked accounts are capped at the ``max_neighbor_accounts`` most recently linked, and the whole graph
at ``max_nodes`` sessions (priority 0 > 1 > 2 > 3, newest first). Only logins strictly before t are used.

Every "rows of key g in [t - W, t)" lookup is a pair of binary searches on a sorted ``key << 36 | time``
array, vectorised over all queries.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .config import DAY_MS

TIME_BITS = 36  # 2**36 ms ~ 795 days of relative time
TIME_MASK = (1 << TIME_BITS) - 1
MAX_KEY = 1 << (63 - TIME_BITS)
LOW32 = 0xFFFFFFFF


@dataclass(frozen=True)
class ContextConfig:
    window_days: float = 14.0
    own_window_days: float = 90.0
    link_types: tuple[str, ...] = ("ip", "ua")
    max_history: int = 64
    max_link_per_entity: int = 8
    max_neighbor_accounts: int = 16
    max_neighbor_history: int = 8
    max_nodes: int = 256
    chunk_size: int = 50_000


def ragged_arange(counts: np.ndarray) -> np.ndarray:
    """[0..c0), [0..c1), ... concatenated."""
    return np.arange(counts.sum()) - np.repeat(np.cumsum(counts) - counts, counts)


def group_rank(sorted_groups: np.ndarray) -> np.ndarray:
    """Position of each element inside its run of equal values (input must be grouped)."""
    if sorted_groups.size == 0:
        return np.zeros(0, dtype=np.int64)
    starts = np.r_[0, np.flatnonzero(sorted_groups[1:] != sorted_groups[:-1]) + 1]
    return np.arange(len(sorted_groups)) - np.repeat(starts, np.diff(np.r_[starts, len(sorted_groups)]))


def pair_key(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Pack two non-negative int arrays (< 2**31) into one sortable int64."""
    return (a.astype(np.int64) << 32) | b.astype(np.int64)


class WindowIndex:
    """Store rows grouped by an integer key (user, ip, ...) and sorted by time inside each group."""

    def __init__(self, keys: np.ndarray, ts_rel: np.ndarray):
        valid = np.flatnonzero(keys >= 0)
        if valid.size and keys[valid].max() >= MAX_KEY:
            raise ValueError(f"key code {keys[valid].max()} does not fit in {63 - TIME_BITS} bits")
        packed = (keys[valid].astype(np.int64) << TIME_BITS) | ts_rel[valid]
        order = np.argsort(packed, kind="stable")
        self.packed = packed[order]
        self.rows = valid[order]

    def bounds(self, keys: np.ndarray, t_end: np.ndarray, window: int | None = None) -> tuple[np.ndarray, np.ndarray]:
        """[lo, hi) positions of the rows with key keys[j] and t_end[j] - window <= ts < t_end[j].

        ``window=None`` means the whole past. Keys must be >= 0.
        """
        base = keys.astype(np.int64) << TIME_BITS
        hi = np.searchsorted(self.packed, base | t_end, side="left")
        start = base if window is None else base | np.maximum(t_end - window, 0)
        return np.searchsorted(self.packed, start, side="left"), hi

    def tail(self, keys: np.ndarray, t_end: np.ndarray, window: int, k: int) -> tuple[np.ndarray, np.ndarray]:
        """For each query j: the (up to) k newest rows with key keys[j] and t_end[j] - window <= ts < t_end[j].

        Returns (query index, store row) pairs, grouped by query.
        """
        lo, hi = self.bounds(keys, t_end, window)
        n = np.minimum(hi - lo, k)
        query = np.repeat(np.arange(len(keys)), n)
        return query, self.rows[np.repeat(hi - n, n) + ragged_arange(n)]

    def time_at(self, pos: np.ndarray) -> np.ndarray:
        """Relative timestamp of the row at sorted position ``pos``."""
        return self.packed[pos] & TIME_MASK

    def prefix(self, values: np.ndarray) -> np.ndarray:
        """Prefix sums of a per-row value in index order: sum over [lo, hi) = p[hi] - p[lo]."""
        return np.r_[0, np.cumsum(values[self.rows], dtype=np.int64)]


class ContextBuilder:
    def __init__(self, user: np.ndarray, ts_rel: np.ndarray, links: dict[str, np.ndarray], cfg: ContextConfig):
        self.cfg = cfg
        self.ts = ts_rel
        self.user = user
        self.links = links
        self.window = int(cfg.window_days * DAY_MS)
        self.own_window = int(cfg.own_window_days * DAY_MS)
        self.by_user = WindowIndex(user, ts_rel)
        self.by_entity = {name: WindowIndex(codes, ts_rel) for name, codes in links.items()}

    def expand(self, targets: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Graph membership for a chunk of target store rows.

        Returns per-target session counts and the concatenated store rows, target first in each graph.
        """
        cfg = self.cfg
        n = len(targets)
        t_end = self.ts[targets]
        t_user = self.user[targets]
        own = np.arange(n)
        parts_q, parts_r, parts_p = [own], [targets], [np.zeros(n, dtype=np.int8)]

        def add(q: np.ndarray, r: np.ndarray, priority: int) -> None:
            parts_q.append(q)
            parts_r.append(r)
            parts_p.append(np.full(len(q), priority, dtype=np.int8))

        # 1. the analysed account's own logins
        hq, hr = self.by_user.tail(t_user, t_end, self.own_window, cfg.max_history)
        add(hq, hr, 1)

        # 2. other accounts' recent logins on the entities established by the target and its history
        src_q = np.concatenate([own, hq])
        src_r = np.concatenate([targets, hr])
        link_q, link_r = [], []
        for name, index in self.by_entity.items():
            codes = self.links[name][src_r]
            ok = codes >= 0
            pairs = np.unique(pair_key(src_q[ok], codes[ok]))
            pq, pc = pairs >> 32, pairs & LOW32
            q, r = index.tail(pc, t_end[pq], self.window, cfg.max_link_per_entity)
            q = pq[q]
            other = self.user[r] != t_user[q]
            link_q.append(q[other])
            link_r.append(r[other])
        lq = np.concatenate(link_q)
        lr = np.concatenate(link_r)

        if lq.size:
            # keep the most recently linked accounts per target
            order = np.lexsort((-self.ts[lr], lq))
            lq, lr = lq[order], lr[order]
            link_key = pair_key(lq, self.user[lr])
            _, first = np.unique(link_key, return_index=True)
            first.sort()
            aq, au = lq[first], self.user[lr[first]]
            keep = group_rank(aq) < cfg.max_neighbor_accounts
            aq, au = aq[keep], au[keep]
            linked = np.isin(link_key, pair_key(aq, au))
            add(lq[linked], lr[linked], 2)

            # 3. the linked accounts' own logins in the neighbourhood window
            nq, nr = self.by_user.tail(au, t_end[aq], self.window, cfg.max_neighbor_history)
            add(aq[nq], nr, 3)

        q = np.concatenate(parts_q)
        r = np.concatenate(parts_r)
        p = np.concatenate(parts_p)

        # deduplicate (target, row), keeping the highest priority
        order = np.lexsort((p, r, q))
        q, r, p = q[order], r[order], p[order]
        first = np.r_[True, (q[1:] != q[:-1]) | (r[1:] != r[:-1])]
        q, r, p = q[first], r[first], p[first]

        # final order inside each graph: priority, then newest first; then cap the graph size
        order = np.lexsort((-self.ts[r], p, q))
        q, r = q[order], r[order]
        keep = group_rank(q) < cfg.max_nodes
        q, r = q[keep], r[keep]
        return np.bincount(q, minlength=n), r
