"""ATO features and per-login ego graphs. Everything uses only logins strictly before the analysed one.

1. Tabular (port of training/ATO/atognn/features.py, minus the excluded columns):
     account activity: first login, prior logins, 90d / 24h / 1h counts, failures, age,
                       gap to the previous login, previous login changed ip / asn / ua / device
     Freeman (2016) RBA statistics for ip, asn, ua, browser, os, device:
                       seen, n_user, recency, lp_user, lp_global, fail share, freeman term
     login time:       hour / weekday cycles, weekend
   Dropped vs training: rtt_*, attack_ip, *_attack shares, country / region / city blocks.

2. Connection features (the "who connects through this IP / UA" view):
     distinct other accounts and logins on the login's IP and UA in the last 1d / 14d,
     failure share on the IP, distinct IPs / UAs the account used in 90d, number of
     linked accounts and their failure share.

3. Ego graph per analysed login (cached as CSR arrays):
     nodes  the account; the login's IP, UA and the IP's ASN; the account's recent IPs / UAs
            (90d); other accounts seen on the login's IP / UA or the account's 3 latest IPs in
            the last 14d (up to 16, newest first); those accounts' IPs / UAs (14d).
     edges  account -> ip, account -> ua (aggregated logins), ip -> asn.
     IP / ASN / UA nodes carry no identity: only type and connection statistics.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import time

import numpy as np
import polars as pl

from .ato_data import DAY_MS, HOUR_MS, AtoStore, KeyIndex

log = logging.getLogger("ato_features")

NEVER_HOURS = 2 * 365 * 24
ENTITY_TYPES = ("ip", "asn", "ua", "browser", "os", "device")
PREV_TYPES = ("ip", "asn", "ua", "device")
OWN_WINDOW = 90 * DAY_MS
LINK_WINDOW = 14 * DAY_MS
GLOBAL_WINDOW = 30 * DAY_MS

# ego-graph caps
MAX_OWN_ROWS = 64
MAX_OWN_IPS = 8
MAX_OWN_UAS = 4
LINK_VIA_OWN_IPS = 3
MAX_LINK_PER_ENTITY = 8
MAX_LINKED = 16
MAX_LINKED_ROWS = 8
MAX_NODES = 64
SCAN_CAP = 3000  # newest rows scanned per entity for distinct-account counts

NODE_FEATURES = (
    "type_account", "type_ip", "type_ua", "type_asn",
    "target_account", "target_ip", "target_ua",
    "log_rows_in_graph", "fail_share_in_graph", "log_degree",
    "log_activity", "log_accounts_or_age", "log_hours_since_last",
)
EDGE_FEATURES = ("forward", "log_count", "fail_share", "log_hours_since_last", "first_use_24h", "target_edge")
CONN_FEATURES = (
    "conn_ip_accounts_1d", "conn_ip_accounts_14d", "conn_ip_logins_14d", "conn_ip_fail_share_14d",
    "conn_ua_accounts_14d", "conn_ua_logins_14d",
    "conn_acc_ips_90d", "conn_acc_uas_90d", "conn_linked_accounts", "conn_linked_fail_share",
)
T_ACC, T_IP, T_UA, T_ASN = 0, 1, 2, 3


# ---------------------------------------------------------------------------
# 1. tabular (vectorised)
# ---------------------------------------------------------------------------
def tabular(store: AtoStore, rows: np.ndarray) -> dict[str, np.ndarray]:
    t = store.ts[rows]
    user = store.user
    fail = (~store.success).astype(np.int64)
    cols: dict[str, np.ndarray] = {}

    def put(k, v):
        cols[k] = np.asarray(v, dtype=np.float32)

    by_user = KeyIndex(user, store.ts)
    u = user[rows]
    start, hi = by_user.bounds(u, t)
    lo_own, _ = by_user.bounds(u, t, OWN_WINDOW)
    lo_day, _ = by_user.bounds(u, t, DAY_MS)
    lo_hour, _ = by_user.bounds(u, t, HOUR_MS)
    fp = np.r_[0, np.cumsum(fail[by_user.rows])]
    n_prior = hi - start
    n_own = hi - lo_own
    has_prev = n_prior > 0
    put("acc_first_login", ~has_prev)
    put("acc_n_prior", np.log1p(n_prior))
    put("acc_n_window", np.log1p(n_own))
    put("acc_n_24h", np.log1p(hi - lo_day))
    put("acc_n_1h", np.log1p(hi - lo_hour))
    put("acc_fail_24h", np.log1p(fp[hi] - fp[lo_day]))
    put("acc_fail_1h", np.log1p(fp[hi] - fp[lo_hour]))
    put("acc_fail_rate_window", (fp[hi] - fp[lo_own]) / np.maximum(n_own, 1))
    first = np.where(has_prev, by_user.ts[np.minimum(start, len(by_user.ts) - 1)], t)
    put("acc_age_days", np.log1p((t - first) / DAY_MS))
    prev = by_user.rows[np.maximum(hi - 1, 0)]
    gap = np.where(has_prev, (t - store.ts[prev]) / HOUR_MS, NEVER_HOURS)
    put("prev_gap_hours", np.log1p(gap))
    put("prev_success", np.where(has_prev, fail[prev] == 0, 0))
    codes = {c: store.col(c) for c in ENTITY_TYPES}
    for c in PREV_TYPES:
        changed = has_prev & (codes[c][prev] != codes[c][rows])
        put(f"prev_{c}_changed", changed)
        if c == "asn":
            put("prev_asn_change_speed", changed / (1.0 + gap))
    del by_user

    ts_sorted = np.sort(store.ts)
    right = np.searchsorted(ts_sorted, t, side="left")
    n_global = right - np.searchsorted(ts_sorted, t - GLOBAL_WINDOW, side="left")
    freeman = np.zeros(len(rows))
    for name in ENTITY_TYPES:
        cd = codes[name]
        ok_all = cd >= 0
        pair = np.full(len(cd), 0, dtype=np.int64)
        pair[ok_all] = np.unique((user[ok_all].astype(np.int64) << 32) | cd[ok_all], return_inverse=True)[1]
        c = cd[rows]
        ok = c >= 0
        by_pair = KeyIndex(pair, store.ts)
        p_lo, p_hi = by_pair.bounds(pair[rows], t)
        n_user = np.where(ok, p_hi - p_lo, 0)
        last = np.where(n_user > 0, by_pair.ts[np.maximum(p_hi - 1, 0)], 0)
        recency = np.where(n_user > 0, (t - last) / HOUR_MS, NEVER_HOURS)
        lp_user = np.log((n_user + 0.5) / (n_prior + 1.0))
        del by_pair, pair
        by_val = KeyIndex(np.where(ok_all, cd, 0), store.ts)
        v_lo, v_hi = by_val.bounds(np.where(ok, c, 0), t, GLOBAL_WINDOW)
        n_val = np.where(ok, v_hi - v_lo, 0)
        vf = np.r_[0, np.cumsum(fail[by_val.rows])]
        lp_global = np.log((n_val + 1.0) / (n_global + 1.0))
        fail_share = np.where(ok, (vf[v_hi] - vf[v_lo]) / np.maximum(n_val, 1), 0)
        del by_val, vf
        term = np.where(ok, lp_global - lp_user, 0.0)
        freeman += term
        put(f"{name}_missing", ~ok)
        put(f"{name}_seen", n_user > 0)
        put(f"{name}_n_user", np.log1p(n_user))
        put(f"{name}_recency", np.log1p(recency))
        put(f"{name}_lp_user", np.where(ok, lp_user, 0))
        put(f"{name}_lp_global", np.where(ok, lp_global, 0))
        put(f"{name}_fail", fail_share)
        put(f"{name}_freeman", term)
        log.info("Freeman features %s done", name)
    put("freeman_score", freeman)

    t_abs = t + store.ts_min
    hour = (t_abs // HOUR_MS) % 24
    wday = (t_abs // DAY_MS + 3) % 7  # Monday = 0
    put("weekend", wday >= 5)
    put("hour_sin", np.sin(2 * np.pi * hour / 24))
    put("hour_cos", np.cos(2 * np.pi * hour / 24))
    put("dow_sin", np.sin(2 * np.pi * wday / 7))
    put("dow_cos", np.cos(2 * np.pi * wday / 7))
    return cols


# ---------------------------------------------------------------------------
# 2 + 3. ego graphs and connection features (per-target loop, forked workers)
# ---------------------------------------------------------------------------
_G: dict = {}


def _newest_distinct(values: np.ndarray, k: int, exclude: set) -> list[int]:
    out, seen = [], set(exclude)
    for v in values[::-1]:
        v = int(v)
        if v not in seen:
            seen.add(v)
            out.append(v)
            if len(out) >= k:
                break
    return out


def _entity_stats(index: KeyIndex, key: int, t: int, window: int, user_of: np.ndarray, me: int):
    rows = index.slice(key, t - window, t)
    n = len(rows)
    scan = rows[-SCAN_CAP:]
    others = user_of[scan]
    acc = len(np.unique(others[others != me]))
    return rows, n, acc


def _ego(r: int):
    g = _G
    user, ip, ua, asn, ts, ok = g["user"], g["ip"], g["ua"], g["asn"], g["ts"], g["success"]
    u, t, i, a = int(user[r]), int(ts[r]), int(ip[r]), int(ua[r])

    own = g["by_user"].slice(u, t - OWN_WINDOW, t)[-MAX_OWN_ROWS:]
    own_ips = _newest_distinct(ip[own], MAX_OWN_IPS, {i})
    own_uas = _newest_distinct(ua[own], MAX_OWN_UAS, {a})

    # linked accounts through the login's IP / UA and the account's latest IPs (14d)
    ip_rows, ip_n, ip_acc = _entity_stats(g["by_ip"], i, t, LINK_WINDOW, user, u)
    ua_rows, ua_n, ua_acc = _entity_stats(g["by_ua"], a, t, LINK_WINDOW, user, u)
    ip_rows_1d = ip_rows[ts[ip_rows] >= t - DAY_MS]
    ip_acc_1d = len(np.unique(user[ip_rows_1d][user[ip_rows_1d] != u]))
    ip_fail = float((~ok[ip_rows]).mean()) if ip_n else 0.0

    linked: list[int] = []
    sources = [ip_rows, ua_rows] + [g["by_ip"].slice(x, t - LINK_WINDOW, t) for x in own_ips[:LINK_VIA_OWN_IPS]]
    for rows in sources:
        rows = rows[user[rows] != u]
        for v in _newest_distinct(user[rows], MAX_LINK_PER_ENTITY, set(linked) | {u}):
            if len(linked) < MAX_LINKED:
                linked.append(v)
    linked_rows = [g["by_user"].slice(v, t - LINK_WINDOW, t)[-MAX_LINKED_ROWS:] for v in linked]

    # ---- nodes (priority order, capped) ----
    nodes: list[tuple[int, int]] = [(T_ACC, u), (T_IP, i), (T_UA, a)]
    index = {n: k for k, n in enumerate(nodes)}

    def add(n):
        if n not in index and len(nodes) < MAX_NODES:
            index[n] = len(nodes)
            nodes.append(n)

    for x in own_ips:
        add((T_IP, x))
    for x in own_uas:
        add((T_UA, x))
    for v in linked:
        add((T_ACC, v))
    for v, rows in zip(linked, linked_rows):
        for x in _newest_distinct(ip[rows], 4, set()):
            add((T_IP, x))
        for x in _newest_distinct(ua[rows], 2, set()):
            add((T_UA, x))
    ip_nodes = [k for (tp, k) in nodes if tp == T_IP]
    for x in ip_nodes:
        add((T_ASN, int(g["ip_asn"][x])))

    # ---- edges from gathered logins ----
    gathered = np.concatenate([own] + linked_rows) if (len(own) or linked_rows) else np.zeros(0, np.int64)
    agg: dict[tuple[int, int], list] = {}
    node_rows = np.zeros(len(nodes))
    node_fail = np.zeros(len(nodes))
    for rr in gathered.tolist():
        an = index.get((T_ACC, int(user[rr])))
        if an is None:
            continue
        f = 0.0 if ok[rr] else 1.0
        node_rows[an] += 1
        node_fail[an] += f
        for tp, val in ((T_IP, int(ip[rr])), (T_UA, int(ua[rr]))):
            en = index.get((tp, val))
            if en is None:
                continue
            node_rows[en] += 1
            node_fail[en] += f
            e = agg.setdefault((an, en), [0, 0.0, -1, 1 << 62, 0])
            e[0] += 1
            e[1] += f
            e[2] = max(e[2], int(ts[rr]))
            e[3] = min(e[3], int(ts[rr]))
    # the analysed login itself (its outcome is not used)
    for en in (1, 2):
        e = agg.setdefault((0, en), [0, 0.0, -1, 1 << 62, 0])
        e[0] += 1
        e[2] = max(e[2], t)
        e[3] = min(e[3], t)
        e[4] = 1
    for x in ip_nodes:
        s = index.get((T_ASN, int(g["ip_asn"][x])))
        if s is not None:
            agg.setdefault((index[(T_IP, x)], s), [1, 0.0, t, t, 0])

    n_nodes = len(nodes)
    src = np.fromiter((k[0] for k in agg), np.int16, len(agg))
    dst = np.fromiter((k[1] for k in agg), np.int16, len(agg))
    vals = np.array(list(agg.values()), dtype=np.float64).reshape(-1, 5)
    hours_since = np.maximum(t - vals[:, 2], 0) / HOUR_MS
    first_24h = (t - vals[:, 3]) <= DAY_MS
    ea = np.column_stack([
        np.ones(len(vals)), np.log1p(vals[:, 0]), vals[:, 1] / np.maximum(vals[:, 0], 1),
        np.log1p(hours_since), first_24h, vals[:, 4],
    ]).astype(np.float16)
    deg = np.bincount(np.concatenate([src, dst]).astype(np.int64), minlength=n_nodes)

    # ---- node features ----
    x = np.zeros((n_nodes, len(NODE_FEATURES)), dtype=np.float32)
    for k, (tp, key) in enumerate(nodes):
        x[k, tp] = 1.0
        if tp == T_ACC:
            rows90 = g["by_user"].slice(key, t - OWN_WINDOW, t)
            act = len(rows90)
            first_row = g["by_user"].slice(key, 0, t)
            age = (t - ts[first_row[0]]) / DAY_MS if len(first_row) else 0.0
            last = (t - ts[rows90[-1]]) / HOUR_MS if act else NEVER_HOURS
            x[k, 10:13] = (np.log1p(act), np.log1p(age), np.log1p(last))
        elif tp in (T_IP, T_UA):
            idx = g["by_ip"] if tp == T_IP else g["by_ua"]
            rows14, n14, acc14 = _entity_stats(idx, key, t, LINK_WINDOW, user, -1)
            last = (t - ts[rows14[-1]]) / HOUR_MS if n14 else NEVER_HOURS
            x[k, 10:13] = (np.log1p(n14), np.log1p(acc14), np.log1p(last))
    x[0, 4] = x[1, 5] = x[2, 6] = 1.0
    x[:, 7] = np.log1p(node_rows)
    x[:, 8] = node_fail / np.maximum(node_rows, 1)
    x[:, 9] = np.log1p(deg)

    linked_fail = float(np.mean([(~ok[rows]).mean() for rows in linked_rows if len(rows)])) if linked_rows else 0.0
    conn = np.array([
        np.log1p(ip_acc_1d), np.log1p(ip_acc), np.log1p(ip_n), ip_fail,
        np.log1p(ua_acc), np.log1p(ua_n),
        np.log1p(len(set(ip[own].tolist()))), np.log1p(len(set(ua[own].tolist()))),
        np.log1p(len(linked)), linked_fail,
    ], dtype=np.float32)
    return x.astype(np.float16), np.stack([src, dst]), ea, conn


def _chunk(rows: np.ndarray):
    xs, eis, eas, conns, nn, ne = [], [], [], [], [], []
    for r in rows.tolist():
        x, ei, ea, conn = _ego(r)
        xs.append(x); eis.append(ei); eas.append(ea); conns.append(conn)
        nn.append(len(x)); ne.append(ei.shape[1])
    return (np.concatenate(xs), np.concatenate(eis, 1), np.concatenate(eas), np.stack(conns),
            np.array(nn, np.int64), np.array(ne, np.int64))


def build_egos(store: AtoStore, rows: np.ndarray, workers: int = 16) -> dict[str, np.ndarray]:
    t0 = time.time()
    ip, asn = store.ip, store.asn
    ip_asn = np.zeros(int(ip.max()) + 1, dtype=np.int32)
    ip_asn[ip] = asn  # an IP belongs to one ASN in this dataset; last write wins otherwise
    _G.update(
        user=store.user, ip=ip, ua=store.ua, asn=asn, ts=store.ts, success=store.success, ip_asn=ip_asn,
        by_user=KeyIndex(store.user, store.ts), by_ip=KeyIndex(ip, store.ts), by_ua=KeyIndex(store.ua, store.ts),
    )
    log.info("ego indexes ready in %.0fs", time.time() - t0)
    chunks = np.array_split(rows, max(len(rows) // 4000, 1))
    with mp.get_context("fork").Pool(workers) as pool:
        parts = []
        for k, part in enumerate(pool.imap(_chunk, chunks)):
            parts.append(part)
            if k % 50 == 0:
                log.info("ego graphs %s / %s chunks (%.0fs)", k, len(chunks), time.time() - t0)
    _G.clear()
    nn = np.concatenate([p[4] for p in parts])
    ne = np.concatenate([p[5] for p in parts])
    out = {
        "x": np.concatenate([p[0] for p in parts]),
        "ei": np.concatenate([p[1] for p in parts], 1),
        "ea": np.concatenate([p[2] for p in parts]),
        "conn": np.concatenate([p[3] for p in parts]),
        "node_ptr": np.r_[0, np.cumsum(nn)],
        "edge_ptr": np.r_[0, np.cumsum(ne)],
    }
    log.info("ego graphs: %s graphs, %.1f nodes / %.1f edges avg, %.0fs",
             f"{len(rows):,}", nn.mean(), ne.mean(), time.time() - t0)
    return out


def cached(store: AtoStore, workers: int = 16) -> tuple[pl.DataFrame, dict[str, np.ndarray]]:
    """(tabular + connection features per target, ego-graph CSR arrays), cached under cache/ato/<variant>/."""

    rows = store.targets["row"].to_numpy()
    tab_path = store.dir / "features.parquet"
    ego_dir = store.dir / "ego"
    if not (ego_dir / "node_ptr.npy").exists():
        ego = build_egos(store, rows, workers)
        ego_dir.mkdir(parents=True, exist_ok=True)
        for k, v in ego.items():
            np.save(ego_dir / f"{k}.npy", v)
    ego = {k: np.load(ego_dir / f"{k}.npy", mmap_mode="r") for k in ("x", "ei", "ea", "conn", "node_ptr", "edge_ptr")}
    if not tab_path.exists():
        t0 = time.time()
        cols = tabular(store, rows)
        conn = np.asarray(ego["conn"])
        for j, c in enumerate(CONN_FEATURES):
            cols[c] = conn[:, j]
        df = pl.DataFrame({"row": rows, **cols})
        df.write_parquet(tab_path)
        log.info("tabular features: %s cols in %.0fs", len(cols), time.time() - t0)
    return pl.read_parquet(tab_path), ego
