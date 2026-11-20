"""Per-transaction features, ported from training/AML/ETL/extract.py (Algorithm 2).

All history is causal: only events of the account at or before the target
transaction (same timestamp ties resolved by txn order). Computed only for the
sampled target transactions, using the per-account event stream.

Sender side (``nameOrig`` in the training ETL):
  amount, relative_size_{7,30,90}d, structuring_indicator, velocity,
  velocity_{7,30,90}d, periodicity_{7,30,90}d, temporal_deviation,
  repeat_payee, reverse_payee,
  in_n / cp_in_u / cp_out_u / total_in / total_out / forwarding_ratio for 24h, 7d, 30d, 90d
Receiver side (extra, pass-through of the payee before this payment):
  dst_in_n / dst_cp_in_u / dst_total_in / dst_total_out / dst_forwarding_ratio for 7d, 30d
Context:
  hour, weekday, txn categoricals, distinct senders on the device / IP.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import time

import numpy as np
import polars as pl

from .config import BUSINESS_HOURS, CASH_BANDS, FEATURE_DIR, FLOW_DAYS, LOOKBACK_DAYS, MS_PER_DAY, MS_PER_HOUR
from .data import Store

log = logging.getLogger("txn_features")

SHIFT = 36  # composite key = account << 36 | (ts - t0); one year of ms < 2**35
CAT_FEATURES = (
    "partner",
    "txn_type",
    "category_purpose",
    "transfer_type",
    "channel",
    "local_instrument",
    "payee_account_type",
    "device_type",
)

# Globals shared with forked workers.
_G: dict[str, np.ndarray] = {}


def _flow_label(d: float) -> str:
    return "24h" if d == 1.0 else f"{int(d)}d"


def _prepare_stream(store: Store) -> dict[str, np.ndarray]:
    t0 = int(store.ts.min())
    ev_ts = np.asarray(store.ev_ts)
    ev_acc = np.asarray(store.ev_acc)
    ev_dir = np.asarray(store.ev_dir)
    ev_amt = np.asarray(store.ev_amount, dtype=np.float64)
    ev_cp = np.asarray(store.ev_cp)
    key = (ev_acc.astype(np.int64) << SHIFT) | (ev_ts - t0)

    def prefix(x: np.ndarray, dtype) -> np.ndarray:
        out = np.zeros(len(x) + 1, dtype=dtype)
        np.cumsum(x, out=out[1:])
        return out

    is_out = ev_dir == 1
    # Cash band membership uses the txn partner's bands.
    partner = np.asarray(store.partner)[store.ev_txn]
    seq_band = np.zeros(len(ev_ts), dtype=bool)
    for code, name in enumerate(store.vocab["partner"]):
        b = CASH_BANDS.get(name)
        if b is None:
            continue
        m = partner == code
        seq_band[m] = (ev_amt[m] >= b.sequence_low) & (ev_amt[m] < b.reporting)
    hours = ((ev_ts // MS_PER_HOUR) % 24).astype(np.float64)

    # Index of the previous event with the same (account, dir, counterparty): for distinct counts.
    order = np.lexsort((np.arange(len(ev_ts)), ev_cp, ev_dir, ev_acc))
    prev_same = np.full(len(ev_ts), -1, dtype=np.int64)
    a, d, c = ev_acc[order], ev_dir[order], ev_cp[order]
    same = (a[1:] == a[:-1]) & (d[1:] == d[:-1]) & (c[1:] == c[:-1])
    prev_same[order[1:][same]] = order[:-1][same]

    return {
        "t0": np.int64(t0),
        "key": key,
        "ev_ts": ev_ts,
        "ev_dir": ev_dir,
        "is_out": is_out,
        "prev_same": prev_same,
        "ptr": np.asarray(store.ev_ptr),
        "C_out": prefix(is_out.astype(np.int64), np.int64),
        "S_out": prefix(np.where(is_out, ev_amt, 0.0), np.float64),
        "S_in": prefix(np.where(is_out, 0.0, ev_amt), np.float64),
        "B_seq": prefix((seq_band & is_out).astype(np.int64), np.int64),
        "H_out": prefix(np.where(is_out, hours, 0.0), np.float64),
    }


def _left(g: dict, acc: np.ndarray, pos: np.ndarray, window_ms: float) -> np.ndarray:
    """First event index of ``acc`` with ts >= ts[pos] - window."""

    target = g["key"][pos] - np.int64(window_ms)
    left = np.searchsorted(g["key"], target, side="left")
    return np.maximum(left, g["ptr"][acc])


def _window_sums(g: dict, acc: np.ndarray, pos: np.ndarray, window_ms: float) -> dict[str, np.ndarray]:
    """Counts and sums over events [left, pos] inclusive."""

    left = _left(g, acc, pos, window_ms)
    hi = pos + 1
    n_out = g["C_out"][hi] - g["C_out"][left]
    n_all = hi - left
    s_out = g["S_out"][hi] - g["S_out"][left]
    s_in = g["S_in"][hi] - g["S_in"][left]
    return {"left": left, "n_out": n_out, "n_in": n_all - n_out, "s_out": s_out, "s_in": s_in}


def _loop_chunk(args: tuple[np.ndarray, np.ndarray, np.ndarray, list[np.ndarray], list[np.ndarray]]):
    """Distinct counterparties and gap periodicity need a slice per target."""

    acc, pos, _, flow_lefts, look_lefts = args
    g = _G
    ev_ts, is_out, prev_same = g["ev_ts"], g["is_out"], g["prev_same"]
    n = len(pos)
    nf, nl = len(flow_lefts), len(look_lefts)
    cp_in = np.zeros((n, nf), dtype=np.float32)
    cp_out = np.zeros((n, nf), dtype=np.float32)
    period = np.zeros((n, nl), dtype=np.float32)
    vel_span = np.ones((n, nl), dtype=np.float32)
    for i in range(n):
        p = int(pos[i])
        for w in range(nf):
            lo = int(flow_lefts[w][i])
            if p - lo > 20000:  # very hot accounts: cap the scan
                lo = p - 20000
            ps = prev_same[lo : p + 1]
            o = is_out[lo : p + 1]
            first = ps < lo
            cp_out[i, w] = np.count_nonzero(first & o)
            cp_in[i, w] = np.count_nonzero(first & ~o)
        for w in range(nl):
            lo = int(look_lefts[w][i])
            o = is_out[lo : p + 1]
            t = ev_ts[lo : p + 1][o]
            if len(t) >= 1:
                vel_span[i, w] = max((t[-1] - t[0]) / MS_PER_DAY, 1.0)
            if len(t) >= 3:
                gaps = np.diff(t).astype(np.float64)
                mean = gaps.mean()
                if mean > 0:
                    period[i, w] = 1.0 / (1.0 + gaps.std() / mean)
    return cp_in, cp_out, period, vel_span


def _pair_flags(store: Store, idx: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """repeat_payee: src paid dst on an earlier row; reverse_payee: dst paid src earlier."""

    n_nodes = np.int64(store.n_nodes)
    src = np.asarray(store.src).astype(np.int64)
    dst = np.asarray(store.dst).astype(np.int64)
    pair = src * n_nodes + dst
    uniq, first = np.unique(pair, return_index=True)  # rows are time-ordered
    q = pair[idx]
    repeat = (first[np.searchsorted(uniq, q)] < idx).astype(np.float32)
    rq = dst[idx] * n_nodes + src[idx]
    loc = np.clip(np.searchsorted(uniq, rq), 0, len(uniq) - 1)
    reverse = ((uniq[loc] == rq) & (first[loc] < idx) & (src[idx] != dst[idx])).astype(np.float32)
    return repeat, reverse


def _endpoint_sharing(store: Store, idx: np.ndarray) -> dict[str, np.ndarray]:
    """Distinct sending accounts seen on the txn's device and IP (all time, as in Mule ETL)."""

    out = {}
    src = np.asarray(store.src)
    for col in ("device_id", "ip_address"):
        ids = np.asarray(store.txn(col))
        df = pl.DataFrame({"e": ids, "a": src}).filter(pl.col("e") >= 0)
        users = df.unique().group_by("e").len()
        lut = np.zeros(int(ids.max()) + 2, dtype=np.float32)
        lut[users["e"].to_numpy()] = users["len"].to_numpy()
        e = ids[idx]
        out[f"{col}_accounts"] = np.where(e >= 0, lut[np.maximum(e, 0)], 0.0).astype(np.float32)
    return out


def compute(store: Store, idx: np.ndarray, workers: int = 16) -> pl.DataFrame:
    t_start = time.time()
    idx = np.asarray(idx, dtype=np.int64)
    global _G
    _G = _prepare_stream(store)
    g = _G
    log.info("stream prefix arrays ready in %.0fs", time.time() - t_start)

    src = np.asarray(store.src)[idx]
    dst = np.asarray(store.dst)[idx]
    pos_out = np.asarray(store.ev("pos_out"))[idx]
    pos_in = np.asarray(store.ev("pos_in"))[idx]
    amount = np.asarray(store.amount)[idx].astype(np.float64)
    ts = np.asarray(store.ts)[idx]
    feats: dict[str, np.ndarray] = {"txn_idx": idx, "amount": amount, "log_amount": np.log1p(amount)}

    # Amount history (prior outbound only, current excluded).
    look = {}
    for d in LOOKBACK_DAYS:
        w = _window_sums(g, src, pos_out, d * MS_PER_DAY)
        look[d] = w
        prior_n = w["n_out"] - 1
        prior_mean = np.where(prior_n > 0, (w["s_out"] - amount) / np.maximum(prior_n, 1), 0.0)
        feats[f"relative_size_{d}d"] = np.where(prior_mean > 0, amount / np.maximum(prior_mean, 1e-9), 1.0)

    # Structuring (48h) per partner bands.
    w48 = _window_sums(g, src, pos_out, 48 * MS_PER_HOUR)
    n_band = g["B_seq"][pos_out + 1] - g["B_seq"][w48["left"]]
    partner = np.asarray(store.partner)[idx]
    struct = np.zeros(len(idx))
    for code, name in enumerate(store.vocab["partner"]):
        b = CASH_BANDS.get(name)
        if b is None:
            continue
        m = partner == code
        in_seq = (amount[m] >= b.sequence_low) & (amount[m] < b.reporting)
        tight = (amount[m] >= b.split_low) & (amount[m] <= b.split_high)
        struct[m] = np.where(in_seq, n_band[m] + tight, 0.0)
    feats["structuring_indicator"] = struct

    # Temporal deviation: hour vs mean of previous outbound hours, plus off-hours / weekend.
    hour = ((ts // MS_PER_HOUR) % 24).astype(np.float64)
    weekday = ((ts // MS_PER_DAY + 3) % 7).astype(np.int64)  # 1970-01-01 was a Thursday -> Mon=0
    lo_acc = g["ptr"][src]
    prev_out = g["C_out"][pos_out] - g["C_out"][lo_acc]
    prev_hours = g["H_out"][pos_out] - g["H_out"][lo_acc]
    in_biz = (hour >= BUSINESS_HOURS[0]) & (hour < BUSINESS_HOURS[1])
    weekend = weekday >= 5
    mu = np.where(prev_out > 0, prev_hours / np.maximum(prev_out, 1), 0.0)
    delta = np.abs(hour - mu)
    delta = np.minimum(delta, 24.0 - delta) / 12.0
    dev = delta + 0.5 * (~in_biz) + 0.25 * weekend
    feats["temporal_deviation"] = np.where(prev_out > 0, dev, np.where(in_biz & ~weekend, 0.0, 1.0))
    feats["hour"] = hour
    feats["hour_sin"] = np.sin(2 * np.pi * hour / 24)
    feats["hour_cos"] = np.cos(2 * np.pi * hour / 24)
    feats["weekend"] = weekend.astype(np.float64)
    feats["account_txn_rank"] = (pos_out - lo_acc).astype(np.float64)

    # Flow windows (sender side) - counts/sums by prefix, distinct by slice.
    flow = {}
    for d in FLOW_DAYS:
        w = _window_sums(g, src, pos_out, d * MS_PER_DAY)
        flow[d] = w
        lab = _flow_label(d)
        feats[f"in_n_{lab}"] = w["n_in"].astype(np.float64)
        feats[f"out_n_{lab}"] = w["n_out"].astype(np.float64)
        feats[f"total_in_{lab}"] = w["s_in"]
        feats[f"total_out_{lab}"] = w["s_out"]
        feats[f"forwarding_ratio_{lab}"] = np.where(w["s_in"] > 0, w["s_out"] / np.maximum(w["s_in"], 1e-9), 0.0)

    flow_lefts = [flow[d]["left"] for d in FLOW_DAYS]
    look_lefts = [look[d]["left"] for d in LOOKBACK_DAYS]
    chunks = np.array_split(np.arange(len(idx)), max(workers * 8, 1))
    jobs = [
        (src[c], pos_out[c], None, [fl[c] for fl in flow_lefts], [ll[c] for ll in look_lefts])
        for c in chunks
    ]
    t1 = time.time()
    ctx = mp.get_context("fork")
    with ctx.Pool(workers) as pool:
        parts = pool.map(_loop_chunk, jobs)
    cp_in = np.concatenate([p[0] for p in parts])
    cp_out = np.concatenate([p[1] for p in parts])
    period = np.concatenate([p[2] for p in parts])
    vel_span = np.concatenate([p[3] for p in parts])
    log.info("sender slice features in %.0fs", time.time() - t1)
    for j, d in enumerate(FLOW_DAYS):
        lab = _flow_label(d)
        feats[f"cp_in_u_{lab}"] = cp_in[:, j]
        feats[f"cp_out_u_{lab}"] = cp_out[:, j]
    feats["velocity"] = feats["out_n_24h"]
    for j, d in enumerate(LOOKBACK_DAYS):
        feats[f"velocity_{d}d"] = look[d]["n_out"] / vel_span[:, j]
        feats[f"periodicity_{d}d"] = period[:, j]

    # Receiver side, before this payment arrives (events strictly before pos_in).
    has_in = pos_in >= 0
    p_dst = np.where(has_in, pos_in - 1, 0)
    for d in (7.0, 30.0):
        lab = _flow_label(d)
        w = _window_sums(g, dst, np.maximum(pos_in, 0), d * MS_PER_DAY)
        # Remove the current inbound event itself.
        n_in = np.maximum(w["n_in"] - has_in, 0)
        s_in = np.maximum(w["s_in"] - np.where(has_in, amount, 0.0), 0.0)
        feats[f"dst_in_n_{lab}"] = n_in.astype(np.float64)
        feats[f"dst_out_n_{lab}"] = w["n_out"].astype(np.float64)
        feats[f"dst_total_in_{lab}"] = s_in
        feats[f"dst_total_out_{lab}"] = w["s_out"]
        feats[f"dst_forwarding_ratio_{lab}"] = np.where(s_in > 0, w["s_out"] / np.maximum(s_in, 1e-9), 0.0)
    feats["dst_history_n"] = np.where(has_in, (p_dst + 1 - g["ptr"][dst]).astype(np.float64), 0.0)

    repeat, reverse = _pair_flags(store, idx)
    feats["repeat_payee"] = repeat
    feats["reverse_payee"] = reverse
    feats.update(_endpoint_sharing(store, idx))

    for col in CAT_FEATURES:
        feats[f"cat_{col}"] = np.asarray(store.txn(col))[idx].astype(np.int64)

    df = pl.DataFrame(feats)
    num_cols = [c for c in df.columns if c != "txn_idx" and not c.startswith("cat_")]
    df = df.with_columns(
        [pl.col(c).cast(pl.Float32).fill_nan(0.0) for c in num_cols]
    )
    log.info("txn features: %s rows x %s cols in %.0fs", f"{len(df):,}", len(df.columns), time.time() - t_start)
    _G = {}
    return df


def numeric_columns(df: pl.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in ("txn_idx",) and not c.startswith("cat_")]


def categorical_columns(df: pl.DataFrame) -> list[str]:
    return [c for c in df.columns if c.startswith("cat_")]


def cached(store: Store, idx: np.ndarray, name: str, workers: int = 16) -> pl.DataFrame:
    path = FEATURE_DIR / f"{name}.parquet"
    if path.exists():
        df = pl.read_parquet(path)
        if len(df) == len(idx) and np.array_equal(df["txn_idx"].to_numpy(), np.asarray(idx)):
            return df
    FEATURE_DIR.mkdir(parents=True, exist_ok=True)
    df = compute(store, idx, workers)
    df.write_parquet(path)
    return df
