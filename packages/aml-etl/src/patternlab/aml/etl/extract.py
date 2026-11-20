"""
Extract AMLNet detection features (Algorithm 2, Section 3.3).

Amount:     transaction amount, relative size (lookback windows), structuring indicator
Temporal:   velocity, periodicity, deviation from expected timing
Network:    degree, betweenness centrality, clustering on the payer/payee in-out chain
Pair:       repeat_payee, reverse_payee (any earlier payment, no time limit)
Layering:   24h inflow count, unique counterparties, forwarding_ratio, inflow_chain
            (z2 forest JSON: [id, minutes, amount, reverse, children])
"""

import json
import logging
from collections import defaultdict, deque
from pathlib import Path

import networkx as nx
import numpy as np
import pandas as pd

from .config import (
    FLOW_WINDOW_BASES,
    PASSTHROUGH_COLUMNS,
    FeatureConfig,
    feature_columns,
    flow_window_column,
    periodicity_column,
    relative_size_column,
    velocity_window_column,
)

logger = logging.getLogger(__name__)

NS_PER_HOUR = 3_600_000_000_000
NS_PER_MINUTE = 60_000_000_000


def load_amlnet_csv(
    path: str | Path,
    nrows: int | None = None,
) -> pd.DataFrame:
    """Load the AMLNet CSV and attach a UTC timestamp for each row."""

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)

    df = pd.read_csv(path, nrows=nrows)
    missing = {"amount", "nameOrig", "nameDest"} - set(df.columns)
    if missing:
        raise ValueError(f"CSV is missing required columns: {sorted(missing)}")

    df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
    df.dropna(subset=["amount"], inplace=True)
    df["nameOrig"] = df["nameOrig"].astype(str)
    df["nameDest"] = df["nameDest"].astype(str)
    pattern = (
        r"datetime\.datetime\("
        r"(\d+),\s*(\d+),\s*(\d+),\s*"
        r"(\d+),\s*(\d+),\s*(\d+)"
    )

    parts = df["metadata"].str.extract(pattern)
    parts.columns = ["year", "month", "day", "hour", "minute", "second"]
    parts = parts.apply(pd.to_numeric, errors="coerce")

    df["timestamp"] = pd.to_datetime(parts, utc=True, errors="coerce")
    df.dropna(subset=["timestamp"], inplace=True)
    df = df.sort_values("timestamp", kind="mergesort").reset_index(drop=True)
    if "hour" not in df.columns:
        df["hour"] = df["timestamp"].dt.hour
    else:
        df["hour"] = pd.to_numeric(df["hour"], errors="coerce")
        df["hour"] = df["hour"].fillna(df["timestamp"].dt.hour)

    if "day_of_week" not in df.columns:
        df["day_of_week"] = df["timestamp"].dt.dayofweek
    else:
        df["day_of_week"] = pd.to_numeric(df["day_of_week"], errors="coerce")
        df["day_of_week"] = df["day_of_week"].fillna(df["timestamp"].dt.dayofweek)

    return df


def extract_features(
    df: pd.DataFrame,
    config: FeatureConfig | None = None,
    *,
    history_key: str | None = None,
) -> pd.DataFrame:
    """
    Compute Algorithm 2 features for every transaction.

    Amount/temporal history is causal on ``history_key`` (production:
    ``customer_id``; CSV default: ``nameOrig``). Network metrics still use
    originator/destination (payer/payee) as the send/receive join.
    """

    config = config or FeatureConfig()
    if df.empty:
        return df.copy()

    if "timestamp" not in df.columns:
        raise ValueError("DataFrame must include a timestamp column")

    windows = tuple(int(d) for d in config.lookback_windows_days)
    if not windows:
        raise ValueError("lookback_windows_days must not be empty")

    work = df.sort_values("timestamp", kind="mergesort").reset_index(drop=True)
    if "hour" not in work.columns:
        work["hour"] = pd.to_datetime(work["timestamp"], utc=True).dt.hour
    if "day_of_week" not in work.columns:
        work["day_of_week"] = pd.to_datetime(work["timestamp"], utc=True).dt.dayofweek
    key = history_key
    if not key:
        key = "customer_id" if "customer_id" in work.columns else "nameOrig"
    if key not in work.columns:
        key = "nameOrig"
    if key != "nameOrig" and "nameOrig" in work.columns:
        keys = work[key].astype(str)
        blank = keys.str.strip().isin({"", "nan", "None", "<NA>"})
        work = work.copy()
        work[key] = keys.where(~blank, work["nameOrig"].astype(str))
    n = len(work)
    relative_size = {d: np.ones(n, dtype=np.float64) for d in windows}
    structuring = np.zeros(n, dtype=np.float64)
    velocity = np.ones(n, dtype=np.float64)
    velocity_windows = {d: np.ones(n, dtype=np.float64) for d in windows}
    periodicity = {d: np.zeros(n, dtype=np.float64) for d in windows}
    deviation = np.zeros(n, dtype=np.float64)

    _fill_amount_temporal(
        work,
        config,
        relative_size,
        structuring,
        velocity,
        velocity_windows,
        periodicity,
        deviation,
        windows,
        history_key=key,
    )
    in_n = np.zeros(n, dtype=np.float64)
    cp_in_u = np.zeros(n, dtype=np.float64)
    cp_out_u = np.zeros(n, dtype=np.float64)
    total_in = np.zeros(n, dtype=np.float64)
    total_out = np.zeros(n, dtype=np.float64)
    forwarding = np.zeros(n, dtype=np.float64)
    flow_windows = {
        base: {d: np.zeros(n, dtype=np.float64) for d in windows}
        for base in FLOW_WINDOW_BASES
    }
    _fill_flow_features(
        work,
        config,
        in_n,
        cp_in_u,
        cp_out_u,
        total_in,
        total_out,
        forwarding,
        flow_windows,
        windows,
    )
    orig = work["nameOrig"].to_numpy()
    dest = work["nameDest"].to_numpy()
    amounts = work["amount"].to_numpy(dtype=np.float64)
    ts_ns = _timestamp_ns(work["timestamp"])
    ins, outs = _index_edges(orig, dest, amounts, ts_ns)
    ins_u = _unique_recent_edges(ins)
    outs_u = _unique_recent_edges(outs)
    repeat_payee, reverse_payee = _prior_pair_flags(orig, dest)
    degree, centrality, clustering = _network_features(
        orig,
        dest,
        ts_ns,
        ins_u,
        outs_u,
        config,
        windows,
    )
    logger.info("network features done")

    out = _passthrough(work)
    out["amount"] = work["amount"].astype(np.float64)
    for days, arr in relative_size.items():
        out[relative_size_column(days)] = arr
    out["structuring_indicator"] = structuring
    out["velocity"] = velocity
    for days, arr in velocity_windows.items():
        out[velocity_window_column(days)] = arr
    for days, arr in periodicity.items():
        out[periodicity_column(days)] = arr
    out["temporal_deviation"] = deviation
    out["degree"] = degree
    out["centrality"] = centrality
    out["clustering"] = clustering
    out["repeat_payee"] = repeat_payee
    out["reverse_payee"] = reverse_payee
    out["in_n"] = in_n
    out["cp_in_u"] = cp_in_u
    out["cp_out_u"] = cp_out_u
    out["total_in"] = total_in
    out["total_out"] = total_out
    out["forwarding_ratio"] = forwarding
    for base, by_days in flow_windows.items():
        for days, arr in by_days.items():
            out[flow_window_column(base, days)] = arr
    logger.info("network features done; building inflow_chain")
    out["inflow_chain"] = _inflow_chain(work, config, windows, ins, outs)
    logger.info("inflow_chain done; assembling feature table")

    feature_cols = list(feature_columns(windows))
    out[feature_cols] = (
        out[feature_cols]
        .replace([np.inf, -np.inf], np.nan)
        .fillna(0.0)
        .astype(np.float64)
        .round(6)
    )
    out["degree"] = out["degree"].round(0)
    count_prefixes = ("in_n", "cp_in_u", "cp_out_u")
    for col in feature_cols:
        if (
            col in {"repeat_payee", "reverse_payee"}
            or col in count_prefixes
            or any(col.startswith(f"{p}_") for p in count_prefixes)
        ):
            out[col] = out[col].round(0)

    ordered = [c for c in PASSTHROUGH_COLUMNS if c in out.columns and c != "amount"]
    extra = ["inflow_chain"] if "inflow_chain" in out.columns else []
    return out[ordered + feature_cols + extra]


def _prior_pair_flags(
    orig: np.ndarray,
    dest: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Whether this pair has paid in each direction on any earlier row.

    repeat_payee: nameOrig has sent to nameDest before.
    reverse_payee: nameDest has sent to nameOrig before.
    The current row is not counted. There is no time limit. Rows are
    already timestamp-sorted, so a tied timestamp uses the earlier row.
    """

    n = len(orig)
    repeat = np.zeros(n, dtype=np.float64)
    reverse = np.zeros(n, dtype=np.float64)
    seen: set[tuple[str, str]] = set()
    for i in range(n):
        payer = str(orig[i])
        payee = str(dest[i])
        if payer == payee:
            continue
        if (payer, payee) in seen:
            repeat[i] = 1.0
        if (payee, payer) in seen:
            reverse[i] = 1.0
        seen.add((payer, payee))
    return repeat, reverse


def _timestamp_ns(series: pd.Series) -> np.ndarray:
    ts = series
    if getattr(ts.dt, "tz", None) is not None:
        ts = ts.dt.tz_convert("UTC").dt.tz_localize(None)
    return ts.to_numpy(dtype="datetime64[ns]").astype(np.int64)


def _passthrough(work: pd.DataFrame) -> pd.DataFrame:
    cols = [c for c in PASSTHROUGH_COLUMNS if c in work.columns]
    return work.loc[:, cols].copy()


def _fill_amount_temporal(
    work: pd.DataFrame,
    config: FeatureConfig,
    relative_size: dict[int, np.ndarray],
    structuring: np.ndarray,
    velocity: np.ndarray,
    velocity_windows: dict[int, np.ndarray],
    periodicity: dict[int, np.ndarray],
    deviation: np.ndarray,
    windows: tuple[int, ...],
    history_key: str = "nameOrig",
) -> None:
    """Per-entity history for amount and temporal features."""

    amounts = work["amount"].to_numpy(dtype=np.float64)
    hours = work["hour"].to_numpy(dtype=np.float64)
    dow = work["day_of_week"].to_numpy(dtype=np.int64)
    ts_ns = _timestamp_ns(work["timestamp"])

    vel_ns = int(config.velocity_lookback_hours * NS_PER_HOUR)
    struct_ns = int(config.structuring_lookback_hours * NS_PER_HOUR)
    day_ns = 24.0 * NS_PER_HOUR
    tight_low = config.structuring_low
    tight_high = config.structuring_high
    seq_low = config.structuring_sequence_low
    seq_high = config.reporting_threshold
    biz_start = config.business_hour_start
    biz_end = config.business_hour_end
    weekend = set(config.weekend_days)

    grouped = work.groupby(history_key, sort=False).indices
    for positions in grouped.values():
        pos = np.asarray(positions, dtype=np.intp)
        a = amounts[pos]
        t = ts_ns[pos]
        h = hours[pos]
        w = dow[pos]
        in_seq = (a >= seq_low) & (a < seq_high)
        in_tight = (a >= tight_low) & (a <= tight_high)
        n = len(pos)
        # t is timestamp-sorted; first index with t[j] >= now - lookback.
        left_vel = np.searchsorted(t, t - vel_ns, side="left")
        left_struct = np.searchsorted(t, t - struct_ns, side="left")
        lefts = {
            days: np.searchsorted(t, t - int(days * day_ns), side="left")
            for days in windows
        }
        cum = np.concatenate((np.zeros(1, dtype=np.float64), np.cumsum(a)))
        hour_sum = 0.0

        for i in range(n):
            p = int(pos[i])
            now = t[i]
            start_vel = int(left_vel[i])
            n_vel = i - start_vel + 1
            span_days = max((now - t[start_vel]) / day_ns, 1.0)
            velocity[p] = n_vel / span_days
            for days in windows:
                start = int(lefts[days][i])
                n_win = i - start + 1
                span = max((now - t[start]) / day_ns, 1.0)
                velocity_windows[days][p] = n_win / span

            if i > 0:
                for days in windows:
                    start = int(lefts[days][i])
                    n_prior = i - start
                    if n_prior > 0:
                        prior_mean = (cum[i] - cum[start]) / n_prior
                        if prior_mean != 0.0:
                            relative_size[days][p] = a[i] / prior_mean
                    gaps = np.diff(t[start : i + 1].astype(np.float64)) / 1e9
                    if gaps.size < 2:
                        continue
                    mean_gap = float(gaps.mean())
                    if mean_gap <= 0:
                        continue
                    std_gap = float(np.sqrt(max(float(gaps.var()), 0.0)))
                    cv = std_gap / mean_gap
                    periodicity[days][p] = 1.0 / (1.0 + cv)

            if in_seq[i]:
                n_seq = int(np.count_nonzero(in_seq[left_struct[i] : i + 1]))
                structuring[p] = float(n_seq)
                if in_tight[i]:
                    structuring[p] += 1.0

            in_business = biz_start <= h[i] < biz_end
            is_weekend = int(w[i]) in weekend
            if i >= 1:
                mu = hour_sum / i
                hour_delta = abs(h[i] - mu)
                hour_delta = min(hour_delta, 24.0 - hour_delta)
                deviation[p] = hour_delta / 12.0
                if not in_business:
                    deviation[p] += 0.5
                if is_weekend:
                    deviation[p] += 0.25
            else:
                deviation[p] = 0.0 if in_business and not is_weekend else 1.0

            hour_sum += h[i]


def _fill_flow_features(
    work: pd.DataFrame,
    config: FeatureConfig,
    in_n: np.ndarray,
    cp_in_u: np.ndarray,
    cp_out_u: np.ndarray,
    total_in: np.ndarray,
    total_out: np.ndarray,
    forwarding: np.ndarray,
    flow_windows: dict[str, dict[int, np.ndarray]],
    windows: tuple[int, ...],
) -> None:
    """In/out pass-through stats: 24h fields plus configured day windows."""

    orig = work["nameOrig"].to_numpy()
    dest = work["nameDest"].to_numpy()
    amounts = work["amount"].to_numpy(dtype=np.float64)
    ts_ns = _timestamp_ns(work["timestamp"])
    lookback_24h = int(config.velocity_lookback_hours * NS_PER_HOUR)
    day_ns = 24.0 * NS_PER_HOUR

    events: dict[str, list[tuple[int, int, bool, str, float]]] = defaultdict(list)
    n = len(work)
    for i in range(n):
        o = orig[i]
        d = dest[i]
        amt = float(amounts[i])
        t = int(ts_ns[i])
        events[o].append((t, i, True, str(d), amt))
        if d != o:
            events[d].append((t, i, False, str(o), amt))

    for evs in events.values():
        evs.sort(key=lambda item: (item[0], item[1]))
        times = np.fromiter((e[0] for e in evs), dtype=np.int64, count=len(evs))
        left_24h = np.searchsorted(times, times - lookback_24h, side="left")
        lefts = {
            days: np.searchsorted(times, times - int(days * day_ns), side="left")
            for days in windows
        }
        for j, (_t, idx, is_out, _cp, _amt) in enumerate(evs):
            if not is_out:
                continue
            _write_flow_slice(
                evs[int(left_24h[j]) : j + 1],
                idx,
                in_n,
                cp_in_u,
                cp_out_u,
                total_in,
                total_out,
                forwarding,
            )
            for days in windows:
                stats = _flow_slice_stats(evs[int(lefts[days][j]) : j + 1])
                flow_windows["in_n"][days][idx] = stats[0]
                flow_windows["cp_in_u"][days][idx] = stats[1]
                flow_windows["cp_out_u"][days][idx] = stats[2]
                flow_windows["total_in"][days][idx] = stats[3]
                flow_windows["total_out"][days][idx] = stats[4]
                flow_windows["forwarding_ratio"][days][idx] = stats[5]


def _flow_slice_stats(
    window: list[tuple[int, int, bool, str, float]],
) -> tuple[float, float, float, float, float, float]:
    ins = [e for e in window if not e[2]]
    outs = [e for e in window if e[2]]
    tin = float(sum(e[4] for e in ins))
    tout = float(sum(e[4] for e in outs))
    return (
        float(len(ins)),
        float(len({e[3] for e in ins})),
        float(len({e[3] for e in outs})),
        tin,
        tout,
        (tout / tin) if tin > 0 else 0.0,
    )


def _write_flow_slice(
    window: list[tuple[int, int, bool, str, float]],
    idx: int,
    in_n: np.ndarray,
    cp_in_u: np.ndarray,
    cp_out_u: np.ndarray,
    total_in: np.ndarray,
    total_out: np.ndarray,
    forwarding: np.ndarray,
) -> None:
    in_count, payers, payees, tin, tout, ratio = _flow_slice_stats(window)
    in_n[idx] = in_count
    cp_in_u[idx] = payers
    cp_out_u[idx] = payees
    total_in[idx] = tin
    total_out[idx] = tout
    forwarding[idx] = ratio


def _inflow_chain(
    work: pd.DataFrame,
    config: FeatureConfig,
    windows: tuple[int, ...],
    ins: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    outs: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
) -> list[str]:
    """Payer and payee as a ``z2.py`` forest, JSON-encoded.

    Each child is ``[id, minutes, amount, reverse_amount, children]``.
    amount = parent → child, reverse_amount = child → parent.
    Window = ``lookback_windows_days[inflow_chain_window_index]`` (default 30d).
    """

    n = len(work)
    orig = work["nameOrig"].to_numpy()
    dest = work["nameDest"].to_numpy()
    empty = "[]"
    if not windows:
        return [empty] * n
    idx = min(max(int(config.inflow_chain_window_index), 0), len(windows) - 1)
    window_ns = int(windows[idx] * 24.0 * NS_PER_HOUR)
    commission = min(max(float(config.inflow_chain_commission_max), 0.0), 0.99)
    remain = 1.0 - commission
    max_depth = max(int(config.inflow_chain_max_depth), 0)
    max_children = max(int(config.inflow_chain_max_children), 0)

    amounts = work["amount"].to_numpy(dtype=np.float64)
    ts_ns = _timestamp_ns(work["timestamp"])

    chains = [empty] * n
    for i in range(n):
        if i % 10_000 == 0:
            logger.info("inflow chain %s / %s", i, n)
        payer = str(orig[i])
        payee = str(dest[i])
        now = int(ts_ns[i])
        amount = float(amounts[i])
        if max_depth <= 0 or max_children <= 0 or amount <= 0 or remain <= 0:
            continue
        band_lo = amount * remain
        band_hi = amount / remain
        t_lo = now - window_ns
        forest = [
            _account_tree(
                ins,
                outs,
                payer,
                now,
                t_lo,
                now,
                band_lo,
                band_hi,
                max_depth,
                max_children,
            )
        ]
        if payee != payer:
            forest.append(
                _account_tree(
                    ins,
                    outs,
                    payee,
                    now,
                    t_lo,
                    now,
                    band_lo,
                    band_hi,
                    max_depth,
                    max_children,
                )
            )
        forest = [(root, children) for root, children in forest if children]
        chains[i] = _dumps_forest(forest)
    logger.info("inflow chain %s / %s", n, n)
    return chains


def _dumps_forest(forest: list[tuple[str, list]]) -> str:
    payload = [
        [root, [_node_json(child) for child in children]]
        for root, children in forest
    ]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _node_json(node: tuple) -> list:
    who, minutes, amount, reverse_amount, grandchildren = node
    return [
        who,
        minutes,
        amount,
        reverse_amount,
        [_node_json(child) for child in grandchildren],
    ]


def _account_tree(
    ins: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    outs: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    root: str,
    t_ref: int,
    t_lo: int,
    t_hi: int,
    band_lo: float,
    band_hi: float,
    max_depth: int,
    max_children: int,
) -> tuple[str, list]:
    visited = {root}

    def build(account: str, parent_t: int, depth: int):
        if depth <= 0:
            return []
        picked = _union_counterparties(
            ins,
            outs,
            account,
            t_lo,
            t_hi,
            visited,
            band_lo,
            band_hi,
            max_children,
        )
        children = []
        for who, amt, rev, event_t in picked:
            if who in visited:
                continue
            visited.add(who)
            minutes = int(round(abs(parent_t - event_t) / NS_PER_MINUTE))
            grandchildren = build(who, event_t, depth - 1)
            children.append((who, minutes, amt, rev, grandchildren))
        return children

    return root, build(root, t_ref, max_depth)


def _union_counterparties(
    ins: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    outs: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    account: str,
    t_lo: int,
    t_hi: int,
    skip: set[str],
    band_lo: float,
    band_hi: float,
    limit: int,
) -> list[tuple[str, float, float, int]]:
    """Unique counterparties with parent→child amount and child→parent reverse."""

    fwd = _latest_by_counterparty(
        outs, account, t_lo, t_hi, skip, band_lo, band_hi
    )
    rev = _latest_by_counterparty(
        ins, account, t_lo, t_hi, skip, band_lo, band_hi
    )
    last_t: dict[str, int] = {}
    for who, (t, _amt) in fwd.items():
        last_t[who] = t
    for who, (t, _amt) in rev.items():
        prev = last_t.get(who)
        last_t[who] = t if prev is None else max(prev, t)
    ordered = sorted(last_t, key=last_t.get, reverse=True)
    if limit > 0:
        ordered = ordered[:limit]
    picked: list[tuple[str, float, float, int]] = []
    for who in ordered:
        ft, fa = fwd.get(who, (0, 0.0))
        rt, ra = rev.get(who, (0, 0.0))
        picked.append((who, round(fa, 2), round(ra, 2), max(ft, rt)))
    return picked


def _latest_by_counterparty(
    index: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    account: str,
    t_lo: int,
    t_hi: int,
    skip: set[str],
    band_lo: float,
    band_hi: float,
) -> dict[str, tuple[int, float]]:
    if account not in index:
        return {}
    t, counterparty, amt = index[account]
    left = int(np.searchsorted(t, t_lo, side="left"))
    right = int(np.searchsorted(t, t_hi, side="right"))
    latest: dict[str, tuple[int, float]] = {}
    for i in range(right - 1, left - 1, -1):
        value = float(amt[i])
        if value < band_lo or value > band_hi:
            continue
        who = str(counterparty[i])
        if who in skip or who in latest:
            continue
        latest[who] = (int(t[i]), value)
    return latest


def _index_edges(
    orig: np.ndarray,
    dest: np.ndarray,
    amounts: np.ndarray,
    ts_ns: np.ndarray,
) -> tuple[
    dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
]:
    ins: dict[str, list[tuple[int, str, float]]] = defaultdict(list)
    outs: dict[str, list[tuple[int, str, float]]] = defaultdict(list)
    n = len(orig)
    for i in range(n):
        o = str(orig[i])
        d = str(dest[i])
        if d == o:
            continue
        t = int(ts_ns[i])
        amt = float(amounts[i])
        ins[d].append((t, o, amt))
        outs[o].append((t, d, amt))
    return _freeze_edge_buckets(ins), _freeze_edge_buckets(outs)


def _freeze_edge_buckets(
    buckets: dict[str, list[tuple[int, str, float]]],
) -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    indexed: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for acct, rows in buckets.items():
        rows.sort(key=lambda item: item[0])
        indexed[acct] = (
            np.fromiter((r[0] for r in rows), dtype=np.int64, count=len(rows)),
            np.array([r[1] for r in rows], dtype=object),
            np.fromiter((r[2] for r in rows), dtype=np.float64, count=len(rows)),
        )
    return indexed


def _unique_recent_edges(
    indexed: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
) -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """One row per counterparty, using that pair's most recent tx."""

    unique: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for acct, (t, counterparty, amt) in indexed.items():
        latest_t: dict[str, int] = {}
        latest_a: dict[str, float] = {}
        for i in range(len(t)):
            who = str(counterparty[i])
            latest_t[who] = int(t[i])
            latest_a[who] = float(amt[i])
        names = sorted(latest_t, key=latest_t.get)
        n_cp = len(names)
        unique[acct] = (
            np.fromiter((latest_t[w] for w in names), dtype=np.int64, count=n_cp),
            np.array(names, dtype=object),
            np.fromiter((latest_a[w] for w in names), dtype=np.float64, count=n_cp),
        )
    return unique


def _matching_counterparties(
    index: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    account: str,
    t_lo: int,
    t_hi: int,
    skip: set[str],
    *,
    band_lo: float | None = None,
    band_hi: float | None = None,
    limit: int = 0,
) -> list[tuple[str, float, int]]:
    if account not in index:
        return []
    if (
        band_lo is not None
        and band_hi is not None
        and band_hi < band_lo
    ):
        return []
    t, counterparty, amt = index[account]
    left = int(np.searchsorted(t, t_lo, side="left"))
    right = int(np.searchsorted(t, t_hi, side="right"))
    seen: set[str] = set()
    picked: list[tuple[str, float, int]] = []
    for i in range(right - 1, left - 1, -1):
        value = float(amt[i])
        if band_lo is not None and value < band_lo:
            continue
        if band_hi is not None and value > band_hi:
            continue
        who = str(counterparty[i])
        if who in seen or who in skip:
            continue
        seen.add(who)
        picked.append((who, value, int(t[i])))
        if limit > 0 and len(picked) >= limit:
            break
    return picked


def _network_features(
    orig: np.ndarray,
    dest: np.ndarray,
    ts_ns: np.ndarray,
    ins: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    outs: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    config: FeatureConfig,
    windows: tuple[int, ...],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Degree, betweenness, and clustering on the A/B in-out counterparty chain.

    Same walk as ``inflow_chain``: four directed trees (A in, A out, B in,
    B out), no amount filter. Caps: ``network_max_depth`` hops and
    ``network_max_children`` unique counterparties on that one direction.
    Time window matches ``inflow_chain`` (default 30d).
    """

    n = len(orig)
    degree = np.zeros(n, dtype=np.float64)
    centrality = np.zeros(n, dtype=np.float64)
    clustering = np.zeros(n, dtype=np.float64)
    if n == 0 or not windows:
        return degree, centrality, clustering

    idx = min(max(int(config.inflow_chain_window_index), 0), len(windows) - 1)
    window_ns = int(windows[idx] * 24.0 * NS_PER_HOUR)
    max_depth = max(int(config.network_max_depth), 0)
    max_children = max(int(config.network_max_children), 0)
    # Keep the A/B chain bounded on dense slices; skinny depth-7 paths still fit.
    max_nodes = 2 + 4 * max_children * min(max_depth, 2)

    for i in range(n):
        if i % 10_000 == 0:
            logger.info("network chain %s / %s", i, n)
        src = str(orig[i])
        dst = str(dest[i])
        now = int(ts_ns[i])
        graph = _chain_graph(
            ins,
            outs,
            src,
            dst,
            now - window_ns,
            now,
            max_depth,
            max_children,
            max_nodes,
        )
        n_nodes = graph.number_of_nodes()
        if n_nodes == 0:
            continue
        degree[i] = max(graph.degree(src), graph.degree(dst))
        if n_nodes <= 2:
            continue
        sample_k = None if n_nodes <= 24 else min(16, n_nodes)
        bet = nx.betweenness_centrality(
            graph,
            normalized=True,
            k=sample_k,
            seed=0,
        )
        clu = nx.clustering(graph, nodes=[src, dst])
        centrality[i] = max(bet.get(src, 0.0), bet.get(dst, 0.0))
        clustering[i] = max(clu.get(src, 0.0), clu.get(dst, 0.0))

    return degree, centrality, clustering


def _chain_graph(
    ins: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    outs: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    acct_a: str,
    acct_b: str,
    t_lo: int,
    t_hi: int,
    max_depth: int,
    max_children: int,
    max_nodes: int,
) -> nx.Graph:
    graph = nx.Graph()
    graph.add_node(acct_a)
    graph.add_node(acct_b)
    if acct_a != acct_b:
        graph.add_edge(acct_a, acct_b)
    if max_depth <= 0 or max_children <= 0:
        return graph

    _expand_directed(
        graph, ins, acct_a, t_lo, t_hi, max_depth, max_children, max_nodes
    )
    _expand_directed(
        graph, outs, acct_a, t_lo, t_hi, max_depth, max_children, max_nodes
    )
    if acct_b != acct_a:
        _expand_directed(
            graph, ins, acct_b, t_lo, t_hi, max_depth, max_children, max_nodes
        )
        _expand_directed(
            graph, outs, acct_b, t_lo, t_hi, max_depth, max_children, max_nodes
        )
    return graph


def _expand_directed(
    graph: nx.Graph,
    index: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    root: str,
    t_lo: int,
    t_hi: int,
    max_depth: int,
    max_children: int,
    max_nodes: int,
) -> None:
    seen = {root}
    queue: deque[tuple[str, int]] = deque([(root, 0)])
    while queue:
        if graph.number_of_nodes() >= max_nodes:
            return
        account, depth = queue.popleft()
        if depth >= max_depth:
            continue
        picked = _matching_counterparties(
            index,
            account,
            t_lo,
            t_hi,
            {account},
            limit=max_children,
        )
        for who, _value, _event_t in picked:
            if who not in graph and graph.number_of_nodes() >= max_nodes:
                return
            graph.add_edge(account, who)
            if who not in seen:
                seen.add(who)
                queue.append((who, depth + 1))
