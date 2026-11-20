"""Optional scenario rewrite: move each ATO account's takeover logins inside its own login timeline.

* ``mid_end`` (default 70% of ATO accounts): the takeover happens after the owner has been active.
  An anchor is drawn among the account's benign logins from ``middle_start`` of the history onwards;
  the ATO block is squeezed strictly between two consecutive benign logins, or placed after the last one.
* ``dormant`` (the rest): the takeover is the account's first activity, i.e. the account was dormant
  and the attacker logs in before the owner does.

Only ATO rows get new timestamps; their relative spacing is kept (compressed if it does not fit a gap).
The store is untouched: the result is an overrides table that later stages apply when loading.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import polars as pl

from .config import DAY_MS, HOUR_MS


@dataclass(frozen=True)
class ReorderConfig:
    mid_end_fraction: float = 0.7
    middle_start: float = 0.34
    end_gap_hours: tuple[float, float] = (1.0, 72.0)
    dormant_gap_days: tuple[float, float] = (1.0, 30.0)
    seed: int = 42


def _place_mid_end(
    benign: np.ndarray, offsets: np.ndarray, cfg: ReorderConfig, rng: np.random.Generator
) -> tuple[np.ndarray, float]:
    n = len(benign)
    first = min(max(int(np.ceil(cfg.middle_start * n)), 1), n)
    k = int(rng.integers(first, n + 1))  # the ATO block goes right after benign[k - 1]
    if k < n:
        lo, hi = int(benign[k - 1]), int(benign[k])
        room = hi - lo
        if room >= 3:
            span = int(offsets[-1])
            limit = room // 2
            if span > limit:
                offsets = (offsets * (limit / span)).astype(np.int64)
                span = int(offsets[-1])
            start = lo + 1 + int(rng.integers(0, max(room - span - 1, 1)))
            return start + offsets, k / n
        k = n  # benign logins share a timestamp: nothing fits between them, go to the end
    gap = int(rng.uniform(*cfg.end_gap_hours) * HOUR_MS)
    return int(benign[-1]) + gap + offsets, 1.0


def _place_dormant(
    benign: np.ndarray, ato: np.ndarray, cfg: ReorderConfig, rng: np.random.Generator
) -> np.ndarray:
    if len(benign) == 0:  # account only has ATO logins: they already are its first logins
        return ato
    offsets = ato - ato[0]
    gap = int(rng.uniform(*cfg.dormant_gap_days) * DAY_MS)
    # May land before the dataset start; later stages take the time origin from the rewritten data.
    return int(benign[0]) - gap - int(offsets[-1]) + offsets


def reorder_ato(frame: pl.DataFrame, cfg: ReorderConfig) -> tuple[pl.DataFrame, pl.DataFrame]:
    """``frame``: every login (row_id, user, ts_ms, ato) of every account with at least one ATO login.

    Returns (overrides per ATO row, summary per account).
    """
    rng = np.random.default_rng(cfg.seed)
    frame = frame.sort("user", "ts_ms", "row_id")
    user = frame["user"].to_numpy()
    ts = frame["ts_ms"].to_numpy()
    ato = frame["ato"].to_numpy()
    row_id = frame["row_id"].to_numpy()

    users, starts = np.unique(user, return_index=True)
    bounds = np.r_[starts, len(user)]
    n_benign = np.add.reduceat((~ato).astype(np.int64), starts)
    n_ato = np.add.reduceat(ato.astype(np.int64), starts)

    # Accounts without benign logins can only be "dormant"; the others fill the mid/end quota in random order.
    order = rng.permutation(len(users))
    n_mid = int(round(cfg.mid_end_fraction * len(users)))
    mid = np.zeros(len(users), dtype=bool)
    mid[order[n_benign[order] > 0][:n_mid]] = True

    new_ts = ts.copy()
    position = np.zeros(len(users))
    for i in range(len(users)):
        lo, hi = bounds[i], bounds[i + 1]
        is_ato = ato[lo:hi]
        benign_ts = ts[lo:hi][~is_ato]
        ato_ts = ts[lo:hi][is_ato]
        if mid[i]:
            placed, position[i] = _place_mid_end(benign_ts, ato_ts - ato_ts[0], cfg, rng)
        else:
            placed = _place_dormant(benign_ts, ato_ts, cfg, rng)
        new_ts[lo + np.flatnonzero(is_ato)] = placed

    scenario = np.where(mid, "mid_end", "dormant")
    rows = np.flatnonzero(ato)
    account_of_row = np.searchsorted(starts, rows, side="right") - 1
    overrides = pl.DataFrame(
        {
            "row_id": row_id[rows],
            "user": user[rows],
            "ts_ms": ts[rows],
            "ts_ms_new": new_ts[rows],
            "scenario": scenario[account_of_row],
        }
    )
    first_ato = rows[np.r_[0, np.flatnonzero(np.diff(account_of_row)) + 1]]  # one per account, in user order
    accounts = pl.DataFrame(
        {
            "user": users,
            "scenario": scenario,
            "n_benign": n_benign,
            "n_ato": n_ato,
            "position": position,  # fraction of benign history before the ATO block (0 = first)
            "shift_hours": (new_ts[first_ato] - ts[first_ato]) / HOUR_MS,
        }
    )
    return overrides, accounts
