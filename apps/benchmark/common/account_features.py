"""Per-account profile features, ported from training/Mule/ETL/extract.py.

For every span in (day, week, month, quarter), ending at the account's last
event (``observed_through`` in the training ETL):
  inbound_payments, outbound_payments, distinct_payers, distinct_payees,
  money_in, money_out, pass_through, send_pace, gap_regularity, hour_shift,
  size_vs_history, near_threshold_splits
Endpoints (device / IP used when sending, as in Mule ETL ``_neighborhood``):
  device_count, ip_count, shared_device_accounts, shared_ip_accounts,
  multi_shared_accounts (other accounts on >= 2 of this account's endpoints)
All-time extras:
  events, active_days, distinct_counterparties, out/in amount stats,
  outbound mix over channel / transfer_type / txn_type.

Fully vectorized (bincount over the account-sorted event stream).
"""

from __future__ import annotations

import logging
import time

import numpy as np
import polars as pl

from .config import ACCOUNT_SPANS, BUSINESS_HOURS, CASH_BANDS, FEATURE_DIR, MS_PER_DAY, MS_PER_HOUR
from .data import Store

log = logging.getLogger("account_features")

ENDPOINT_MAX_USERS = 200  # endpoints shared by more accounts are treated as public


def _bc(acc: np.ndarray, w: np.ndarray | None, n: int) -> np.ndarray:
    return np.bincount(acc, weights=w, minlength=n).astype(np.float64)


def _span_features(store: Store, n: int) -> dict[str, np.ndarray]:
    ptr = np.asarray(store.ev_ptr)
    acc = np.asarray(store.ev_acc)
    ts = np.asarray(store.ev_ts)
    d = np.asarray(store.ev_dir)
    cp = np.asarray(store.ev_cp)
    amt = np.asarray(store.ev_amount, dtype=np.float64)
    is_out = d == 1
    has = ptr[1:] > ptr[:-1]
    last_idx = np.where(has, ptr[1:] - 1, 0)
    end = np.where(has, ts[last_idx], 0)

    # previous event with same (acc, dir, cp) -> distinct counts
    order = np.lexsort((np.arange(len(ts)), cp, d, acc))
    prev_same = np.full(len(ts), -1, dtype=np.int64)
    a_, d_, c_ = acc[order], d[order], cp[order]
    same = (a_[1:] == a_[:-1]) & (d_[1:] == d_[:-1]) & (c_[1:] == c_[:-1])
    prev_same[order[1:][same]] = order[:-1][same]
    del order, a_, d_, c_, same

    # previous outbound ts within the account (for gaps)
    idx = np.arange(len(ts))
    out_pos = np.where(is_out, idx, -1)
    np.maximum.accumulate(out_pos, out=out_pos)
    prev_out = np.concatenate([[-1], out_pos[:-1]])
    prev_out = np.where((prev_out >= 0) & (prev_out >= ptr[acc]), prev_out, -1)
    gap = np.where(is_out & (prev_out >= 0), (ts - ts[np.maximum(prev_out, 0)]) / MS_PER_HOUR, 0.0)

    hour = ((ts // MS_PER_HOUR) % 24).astype(np.float64)
    weekday = (ts // MS_PER_DAY + 3) % 7
    off = (hour < BUSINESS_HOURS[0]) | (hour >= BUSINESS_HOURS[1])
    weekend = weekday >= 5
    ang = 2 * np.pi * hour / 24.0
    sin_h, cos_h = np.sin(ang), np.cos(ang)

    partner = np.asarray(store.partner)[store.ev_txn]
    split = np.zeros(len(ts), dtype=bool)
    for code, name in enumerate(store.vocab["partner"]):
        b = CASH_BANDS.get(name)
        if b is not None:
            m = partner == code
            split[m] = (amt[m] >= b.split_low) & (amt[m] < b.reporting)

    out: dict[str, np.ndarray] = {}
    for name, days in ACCOUNT_SPANS:
        start = end - int(days * MS_PER_DAY)
        in_win = ts >= start[acc]
        hist = ~in_win
        left_idx = np.searchsorted(  # first event index in window per account
            (acc.astype(np.int64) << 36) | (ts - ts.min()),
            (np.arange(n, dtype=np.int64) << 36) | np.maximum(start - ts.min(), 0),
        )
        wo = in_win & is_out
        wi = in_win & ~is_out
        first = prev_same < left_idx[acc]
        n_in = _bc(acc, wi, n)
        n_out = _bc(acc, wo, n)
        m_in = _bc(acc, np.where(wi, amt, 0.0), n)
        m_out = _bc(acc, np.where(wo, amt, 0.0), n)
        payers = _bc(acc, wi & first, n)
        payees = _bc(acc, wo & first, n)
        # gaps between outbound payments that are both inside the window
        g_ok = wo & (prev_out >= 0) & (ts[np.maximum(prev_out, 0)] >= start[acc])
        g_n = _bc(acc, g_ok, n)
        g_s = _bc(acc, np.where(g_ok, gap, 0.0), n)
        g_s2 = _bc(acc, np.where(g_ok, gap * gap, 0.0), n)
        g_mean = np.where(g_n > 0, g_s / np.maximum(g_n, 1), 0.0)
        g_std = np.sqrt(np.maximum(np.where(g_n > 0, g_s2 / np.maximum(g_n, 1), 0.0) - g_mean**2, 0.0))
        gap_reg = np.where((g_n >= 2) & (g_mean > 0), 1.0 / (1.0 + g_std / np.maximum(g_mean, 1e-12)), 0.0)
        # hour shift: window hours vs circular mean of history hours
        h_n = _bc(acc, hist, n)
        cs = np.arctan2(_bc(acc, np.where(hist, sin_h, 0.0), n), _bc(acc, np.where(hist, cos_h, 0.0), n))
        center = (np.mod(cs, 2 * np.pi)) * 24 / (2 * np.pi)
        dist = np.abs(hour - center[acc]) % 24.0
        dist = np.minimum(dist, 24.0 - dist) / 12.0
        w_n = n_in + n_out
        mean_dist = np.where(w_n > 0, _bc(acc, np.where(in_win, dist, 0.0), n) / np.maximum(w_n, 1), 0.0)
        off_frac = np.where(w_n > 0, _bc(acc, in_win & off, n) / np.maximum(w_n, 1), 0.0)
        wk_frac = np.where(w_n > 0, _bc(acc, in_win & weekend, n) / np.maximum(w_n, 1), 0.0)
        shift = mean_dist + 0.5 * (off_frac >= 0.5) + 0.25 * (wk_frac >= 0.5)
        no_hist = np.where((off_frac > 0) | (wk_frac > 0), 1.0, 0.0)
        hour_shift = np.where(w_n == 0, 0.0, np.where(h_n > 0, shift, no_hist))
        # size vs history (outbound means)
        ho = hist & is_out
        h_out_n = _bc(acc, ho, n)
        h_out_mean = np.where(h_out_n > 0, _bc(acc, np.where(ho, amt, 0.0), n) / np.maximum(h_out_n, 1), 0.0)
        w_out_mean = np.where(n_out > 0, m_out / np.maximum(n_out, 1), 0.0)
        size_vs = np.where((h_out_n > 0) & (n_out > 0) & (h_out_mean > 0), w_out_mean / np.maximum(h_out_mean, 1e-12), 1.0)

        span = {
            "inbound_payments": n_in,
            "outbound_payments": n_out,
            "distinct_payers": payers,
            "distinct_payees": payees,
            "money_in": m_in,
            "money_out": m_out,
            "pass_through": np.where(m_in > 0, m_out / np.maximum(m_in, 1e-12), 0.0),
            "send_pace": n_out / days,
            "gap_regularity": gap_reg,
            "hour_shift": hour_shift,
            "size_vs_history": size_vs,
            "near_threshold_splits": _bc(acc, wo & split, n),
        }
        for k, v in span.items():
            out[f"{name}_{k}"] = v

    # all-time
    events = (ptr[1:] - ptr[:-1]).astype(np.float64)
    first_ts = np.where(has, ts[np.minimum(ptr[:-1], len(ts) - 1)], 0)
    out["events"] = events
    out["active_span_days"] = np.where(has, (end - first_ts) / MS_PER_DAY, 0.0)
    n_out_all = _bc(acc, is_out, n)
    n_in_all = events - n_out_all
    out["out_share"] = np.where(events > 0, n_out_all / np.maximum(events, 1), 0.0)
    for side, mask in (("out", is_out), ("in", ~is_out)):
        cnt = _bc(acc, mask, n)
        s = _bc(acc, np.where(mask, amt, 0.0), n)
        s2 = _bc(acc, np.where(mask, amt * amt, 0.0), n)
        mean = np.where(cnt > 0, s / np.maximum(cnt, 1), 0.0)
        out[f"{side}_amount_mean"] = mean
        out[f"{side}_amount_std"] = np.sqrt(np.maximum(np.where(cnt > 0, s2 / np.maximum(cnt, 1), 0.0) - mean**2, 0.0))
        out[f"{side}_distinct_cp"] = _bc(acc, mask & (prev_same < 0), n)
    out["in_out_cp_ratio"] = np.where(
        out["out_distinct_cp"] > 0, out["in_distinct_cp"] / np.maximum(out["out_distinct_cp"], 1), 0.0
    )
    out["pass_through_all"] = np.where(
        n_in_all > 0, out["out_amount_mean"] * n_out_all / np.maximum(out["in_amount_mean"] * n_in_all, 1e-9), 0.0
    )
    out["off_hours_share"] = np.where(events > 0, _bc(acc, off, n) / np.maximum(events, 1), 0.0)
    out["weekend_share"] = np.where(events > 0, _bc(acc, weekend, n) / np.maximum(events, 1), 0.0)

    # outbound mix over small categoricals
    for col in ("channel", "transfer_type", "txn_type"):
        codes = np.asarray(store.txn(col))[store.ev_txn]
        for code, value in enumerate(store.vocab[col]):
            if value == "NA":
                continue
            m = is_out & (codes == code)
            if m.sum() == 0:
                continue
            out[f"mix_{col}_{value}"] = np.where(n_out_all > 0, _bc(acc, m, n) / np.maximum(n_out_all, 1), 0.0)
    return out


def _endpoint_features(store: Store, n: int) -> dict[str, np.ndarray]:
    src = np.asarray(store.src)
    out: dict[str, np.ndarray] = {}
    links = []
    for col, short in (("device_id", "device"), ("ip_address", "ip")):
        e = np.asarray(store.txn(col))
        pairs = pl.DataFrame({"a": src, "e": e}).filter(pl.col("e") >= 0).unique()
        cnt = pairs.group_by("a").len()
        arr = np.zeros(n)
        arr[cnt["a"].to_numpy()] = cnt["len"].to_numpy()
        out[f"{short}_count"] = arr
        users = pairs.group_by("e").len().rename({"len": "users"})
        pairs = pairs.join(users, on="e")
        public = pairs.filter(pl.col("users") > ENDPOINT_MAX_USERS).group_by("a").len()
        arr = np.zeros(n)
        arr[public["a"].to_numpy()] = public["len"].to_numpy()
        out[f"public_{short}_count"] = arr
        small = pairs.filter(pl.col("users") <= ENDPOINT_MAX_USERS).select("a", "e")
        link = (
            small.join(small.rename({"a": "b"}), on="e")
            .filter(pl.col("a") != pl.col("b"))
            .group_by("a", "b")
            .len()
            .rename({"len": f"n_{short}"})
        )
        shared = link.group_by("a").len()
        arr = np.zeros(n)
        arr[shared["a"].to_numpy()] = shared["len"].to_numpy()
        out[f"shared_{short}_accounts"] = arr
        # resource-allocation affinity (Mule ETL ranking), summed over linked accounts
        ra = (
            small.join(users, on="e")
            .with_columns((1.0 / pl.col("users")).alias("ra"))
            .group_by("a")
            .agg(pl.col("ra").sum())
        )
        arr = np.zeros(n)
        arr[ra["a"].to_numpy()] = ra["ra"].to_numpy()
        out[f"{short}_rarity"] = arr
        links.append(link)
    both = (
        pl.concat([links[0].rename({"n_device": "k"}), links[1].rename({"n_ip": "k"})])
        .group_by("a", "b")
        .agg(pl.col("k").sum())
        .filter(pl.col("k") >= 2)
        .group_by("a")
        .len()
    )
    arr = np.zeros(n)
    arr[both["a"].to_numpy()] = both["len"].to_numpy()
    out["multi_shared_accounts"] = arr
    return out


def compute(store: Store) -> pl.DataFrame:
    t0 = time.time()
    n = store.n_nodes
    feats = {"node": np.arange(n, dtype=np.int32)}
    feats.update(_span_features(store, n))
    log.info("span features in %.0fs", time.time() - t0)
    feats.update(_endpoint_features(store, n))
    log.info("endpoint features in %.0fs", time.time() - t0)
    df = pl.DataFrame(feats)
    cols = [c for c in df.columns if c != "node"]
    df = df.with_columns([pl.col(c).cast(pl.Float32).fill_nan(0.0) for c in cols])
    return df


def cached(store: Store) -> pl.DataFrame:
    path = FEATURE_DIR / "account_features.parquet"
    if path.exists():
        return pl.read_parquet(path)
    FEATURE_DIR.mkdir(parents=True, exist_ok=True)
    df = compute(store)
    df.write_parquet(path)
    return df
