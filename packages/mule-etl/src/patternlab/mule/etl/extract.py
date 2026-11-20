"""Roll payment history into one profile per customer account."""

from __future__ import annotations

import logging
import math
import random
import sys
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import networkx as nx
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .config import ACTIVITY_KEYS, SPANS, ProfileConfig

logger = logging.getLogger(__name__)

NS_PER_MS = 1_000_000
NS_PER_HOUR = 3_600_000_000_000
NS_PER_DAY = 24 * NS_PER_HOUR


@dataclass(slots=True)
class Payment:
    row_seq: int
    ts_ns: int
    amount: float
    counterparty: str
    outbound: bool
    device_id: str
    ip: str


@dataclass
class AccountProfile:
    account_id: str
    call: str
    observed_through: str | None
    activity: dict[str, dict[str, float]]
    graph_stats: dict[str, float]
    endpoints: dict[str, float]
    devices: list[dict]
    addresses: list[dict]
    # Other accounts that sent from the kept devices and IPs, and which ones they share.
    accounts: list[dict]
    # A mule account's history before onset, profiled as its own not_mule snapshot.
    pre_onset: bool = False


def _blank_activity() -> dict[str, float]:
    values = {key: 0.0 for key in ACTIVITY_KEYS}
    values["size_vs_history"] = 1.0
    return values


def select_account_ids(
    labels: pd.DataFrame,
    max_accounts: int | None,
    seed: int,
) -> list[str]:
    """Keep mule accounts first. A capped sample still includes a non-mule when possible."""

    is_mule = labels["is_mule"].eq(1)
    mules = labels.loc[is_mule, "account_id"].astype(str).tolist()
    others = labels.loc[~is_mule, "account_id"].astype(str).tolist()
    if max_accounts is None or max_accounts >= len(labels):
        return labels["account_id"].astype(str).tolist()
    if max_accounts <= 0:
        raise ValueError("max_accounts must be positive")
    rng = random.Random(seed)
    rng.shuffle(mules)
    rng.shuffle(others)
    if max_accounts == 1 or not others or not mules:
        pool = mules + others
        return pool[:max_accounts]
    mule_slots = max_accounts - 1
    chosen = mules[:mule_slots] + others[:1]
    if len(chosen) < max_accounts:
        rest = [item for item in others[1:] if item not in chosen]
        chosen.extend(rest[: max_accounts - len(chosen)])
    return chosen[:max_accounts]


def load_labels(path: str | Path) -> pd.DataFrame:
    """Customer accounts with their mule flag and onset. External accounts are never profiled."""

    frame = pd.read_parquet(path)
    missing = {"account_id", "is_external", "is_mule", "onset_ts_ms"} - set(frame.columns)
    if missing:
        raise ValueError(f"labels parquet is missing columns: {sorted(missing)}")
    internal = ~frame["is_external"].astype(bool)
    frame = frame.loc[internal, ["account_id", "is_mule", "onset_ts_ms"]].reset_index(drop=True)
    frame["account_id"] = frame["account_id"].astype(str)
    return frame


def _as_text(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"", "nan", "none", "nat"}:
        return ""
    return text


def scan_payments(
    path: str | Path,
    account_ids: set[str],
    chunk_size: int,
) -> tuple[
    dict[str, list[Payment]],
    dict[str, list[tuple[str, int]]],
    dict[str, list[tuple[str, int]]],
    dict[str, dict[str, int]],
    dict[str, dict[str, int]],
]:
    """Keep payments that touch a profiled account. Count each sender's device and IP.

    ``device_accounts`` and ``ip_accounts`` map each endpoint to every sending account
    and the first time it sent from there, so a pre-onset snapshot can cut at onset.
    """

    buckets: dict[str, list[Payment]] = defaultdict(list)
    device_counts: dict[str, Counter[str]] = defaultdict(Counter)
    ip_counts: dict[str, Counter[str]] = defaultdict(Counter)
    device_accounts: dict[str, dict[str, int]] = defaultdict(dict)
    ip_accounts: dict[str, dict[str, int]] = defaultdict(dict)
    usecols = [
        "event_seq",
        "src_account",
        "dst_account",
        "amount",
        "event_ts_ms",
        "device_id",
        "ip_id",
    ]
    kept = 0
    for batch in pq.ParquetFile(path).iter_batches(batch_size=chunk_size, columns=usecols):
        chunk = batch.to_pandas()
        chunk["amount"] = pd.to_numeric(chunk["amount"], errors="coerce")
        chunk = chunk.dropna(subset=["amount", "event_ts_ms", "src_account", "dst_account"])
        for row in chunk.itertuples(index=False):
            # Interned so millions of payments share one string per account and endpoint.
            source = sys.intern(str(row.src_account))
            destination = sys.intern(str(row.dst_account))
            device_id = sys.intern(_as_text(row.device_id))
            ip = sys.intern(_as_text(row.ip_id))
            ts_ns = int(row.event_ts_ms) * NS_PER_MS
            if device_id:
                users = device_accounts[device_id]
                users[source] = min(users.get(source, ts_ns), ts_ns)
                if source in account_ids:
                    device_counts[source][device_id] += 1
            if ip:
                users = ip_accounts[ip]
                users[source] = min(users.get(source, ts_ns), ts_ns)
                if source in account_ids:
                    ip_counts[source][ip] += 1
            if source not in account_ids and destination not in account_ids:
                continue
            amount = float(row.amount)
            row_seq = int(row.event_seq)
            if source in account_ids:
                buckets[source].append(
                    Payment(row_seq, ts_ns, amount, destination, True, device_id, ip)
                )
            if destination in account_ids and destination != source:
                buckets[destination].append(
                    Payment(row_seq, ts_ns, amount, source, False, device_id, ip)
                )
            kept += 1
    logger.info("kept %s payments touching profiled accounts", f"{kept:,}")
    for payments in buckets.values():
        payments.sort(key=lambda item: item.ts_ns)
    device_rows = {
        account: list(counts.items()) for account, counts in device_counts.items()
    }
    ip_rows = {account: list(counts.items()) for account, counts in ip_counts.items()}
    return buckets, device_rows, ip_rows, device_accounts, ip_accounts


def _sender_endpoints(
    payments: list[Payment],
) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Device and IP counts from the account's own sends, as scan_payments counts them."""

    devices = Counter(item.device_id for item in payments if item.outbound and item.device_id)
    ips = Counter(item.ip for item in payments if item.outbound and item.ip)
    return list(devices.items()), list(ips.items())


def _users_before(
    endpoint_accounts: dict[str, dict[str, int]],
    rows: list[tuple[str, int]],
    onset_ns: int,
) -> dict[str, set[str]]:
    """Accounts that sent from each of these endpoints before onset."""

    return {
        key: {
            account
            for account, first_ns in endpoint_accounts.get(key, {}).items()
            if first_ns < onset_ns
        }
        for key, _count in rows
    }


def _circular_mean_hour(hours: list[float]) -> float:
    if not hours:
        return 0.0
    angles = [2.0 * math.pi * hour / 24.0 for hour in hours]
    sin_sum = sum(math.sin(angle) for angle in angles)
    cos_sum = sum(math.cos(angle) for angle in angles)
    mean = math.atan2(sin_sum, cos_sum)
    if mean < 0:
        mean += 2.0 * math.pi
    return mean * 24.0 / (2.0 * math.pi)


def _hour_distance(left: float, right: float) -> float:
    delta = abs(left - right) % 24.0
    return min(delta, 24.0 - delta)


def _gap_regularity(times_ns: list[int]) -> float:
    if len(times_ns) < 3:
        return 0.0
    ordered = np.asarray(sorted(times_ns), dtype=np.float64)
    gaps = np.diff(ordered)
    gaps = gaps[gaps > 0]
    if len(gaps) < 2:
        return 0.0
    mean = float(gaps.mean())
    if mean <= 0:
        return 0.0
    variation = float(gaps.std()) / mean
    return 1.0 / (1.0 + variation)


def _hour_shift(
    window: list[Payment],
    history: list[Payment],
    config: ProfileConfig,
) -> float:
    if not window:
        return 0.0
    window_hours = [
        datetime.fromtimestamp(item.ts_ns / 1e9, UTC).hour for item in window
    ]
    outside = 0
    weekend = 0
    for item in window:
        stamp = datetime.fromtimestamp(item.ts_ns / 1e9, UTC)
        if (
            stamp.hour < config.business_hour_start
            or stamp.hour >= config.business_hour_end
        ):
            outside += 1
        if stamp.weekday() >= 5:
            weekend += 1
    if not history:
        business_weekday = outside == 0 and weekend == 0
        return 0.0 if business_weekday else 1.0
    center = _circular_mean_hour(
        [datetime.fromtimestamp(item.ts_ns / 1e9, UTC).hour for item in history]
    )
    distance = sum(_hour_distance(hour, center) / 12.0 for hour in window_hours) / len(
        window_hours
    )
    if outside / len(window) >= 0.5:
        distance += 0.5
    if weekend / len(window) >= 0.5:
        distance += 0.25
    return float(distance)


def _window_activity(
    payments: list[Payment],
    end_ns: int,
    days: float,
    config: ProfileConfig,
) -> dict[str, float]:
    start_ns = end_ns - int(days * NS_PER_DAY)
    window = [item for item in payments if start_ns <= item.ts_ns <= end_ns]
    history = [item for item in payments if item.ts_ns < start_ns]
    inbound = [item for item in window if not item.outbound]
    outbound = [item for item in window if item.outbound]
    money_in = float(sum(item.amount for item in inbound))
    money_out = float(sum(item.amount for item in outbound))
    prior_out = [item.amount for item in history if item.outbound]
    current_out = [item.amount for item in outbound]
    if prior_out and current_out:
        size_vs_history = float(
            np.mean(current_out) / max(float(np.mean(prior_out)), 1e-12)
        )
    else:
        size_vs_history = 1.0
    splits = sum(
        1
        for item in outbound
        if config.split_low <= item.amount < config.reporting_line
    )
    activity = {
        "inbound_payments": float(len(inbound)),
        "outbound_payments": float(len(outbound)),
        "distinct_payers": float(len({item.counterparty for item in inbound})),
        "distinct_payees": float(len({item.counterparty for item in outbound})),
        "money_in": money_in,
        "money_out": money_out,
        "pass_through": (money_out / money_in) if money_in > 0 else 0.0,
        "send_pace": float(len(outbound)) / days,
        "gap_regularity": _gap_regularity([item.ts_ns for item in outbound]),
        "hour_shift": _hour_shift(window, history, config),
        "size_vs_history": size_vs_history,
        "near_threshold_splits": float(splits),
    }
    return {key: _finite(activity[key]) for key in ACTIVITY_KEYS}


def _finite(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return float(round(value, 6))


def _neighborhood(
    account_id: str,
    device_rows: list[tuple[str, int]],
    ip_rows: list[tuple[str, int]],
    device_accounts: Mapping[str, Collection[str]],
    ip_accounts: Mapping[str, Collection[str]],
    config: ProfileConfig,
) -> tuple[list[dict], list[dict], list[dict], dict[str, float], dict[str, float]]:
    # Linked account -> (shared devices, shared IPs), and its resource-allocation score:
    # each shared endpoint adds 1 / (1 + other accounts on it), so rare ones weigh most.
    via: dict[str, tuple[list[str], list[str]]] = defaultdict(lambda: ([], []))
    affinity: dict[str, float] = defaultdict(float)
    device_ranked = sorted(device_rows, key=lambda item: (-item[1], item[0]))[
        : config.max_devices
    ]
    devices = []
    other_device_accounts: set[str] = set()
    for device_id, count in device_ranked:
        others = set(device_accounts.get(device_id, ())) - {account_id}
        other_device_accounts.update(others)
        for other in others:
            via[other][0].append(device_id)
            affinity[other] += 1.0 / (1.0 + len(others))
        devices.append(
            {
                "device_id": device_id,
                "payment_count": int(count),
                "other_accounts": len(others),
            }
        )
    ip_ranked = sorted(ip_rows, key=lambda item: (-item[1], item[0]))[
        : config.max_addresses
    ]
    addresses = []
    other_ip_accounts: set[str] = set()
    for ip, count in ip_ranked:
        others = set(ip_accounts.get(ip, ())) - {account_id}
        other_ip_accounts.update(others)
        for other in others:
            via[other][1].append(ip)
            affinity[other] += 1.0 / (1.0 + len(others))
        addresses.append(
            {
                "ip": ip,
                "payment_count": int(count),
                "other_accounts": len(others),
            }
        )
    endpoints = {
        "device_count": float(len({device_id for device_id, _count in device_rows})),
        "ip_count": float(len({ip for ip, _count in ip_rows})),
        "shared_device_accounts": float(len(other_device_accounts)),
        "shared_ip_accounts": float(len(other_ip_accounts)),
        # Accounts on two or more of these endpoints: the ring signal.
        "multi_shared_accounts": float(
            sum(1 for devices_, ips_ in via.values() if len(devices_) + len(ips_) >= 2)
        ),
    }
    ranked = sorted(via.items(), key=lambda item: (-affinity[item[0]], item[0]))[
        : config.max_linked_accounts
    ]
    accounts = [
        {"account_id": other, "via_devices": shared_devices, "via_addresses": shared_ips}
        for other, (shared_devices, shared_ips) in ranked
    ]
    graph_stats = _graph_stats(account_id, devices, addresses, accounts)
    return devices, addresses, accounts, endpoints, graph_stats


def _graph_stats(
    account_id: str,
    devices: list[dict],
    addresses: list[dict],
    accounts: list[dict],
) -> dict[str, float]:
    """Subject, its devices and IPs, and the linked accounts behind them.

    The graph is bipartite (accounts to endpoints), so triangles never form. Square
    clustering counts the 4-cycles a linked account closes by sharing two endpoints.
    """

    graph = nx.Graph()
    graph.add_node(account_id)
    for item in devices:
        graph.add_edge(account_id, f"dev:{item['device_id']}")
    for item in addresses:
        graph.add_edge(account_id, f"ip:{item['ip']}")
    for item in accounts:
        for device_id in item["via_devices"]:
            graph.add_edge(f"acct:{item['account_id']}", f"dev:{device_id}")
        for ip in item["via_addresses"]:
            graph.add_edge(f"acct:{item['account_id']}", f"ip:{ip}")
    degree = float(graph.degree(account_id))
    if graph.number_of_nodes() < 3:
        return {
            "neighbor_degree": degree,
            "bridge_score": 0.0,
            "cluster_score": 0.0,
        }
    betweenness = nx.betweenness_centrality(graph)
    return {
        "neighbor_degree": degree,
        "bridge_score": _finite(float(betweenness.get(account_id, 0.0))),
        "cluster_score": _finite(float(nx.square_clustering(graph, [account_id])[account_id])),
    }


def profile_account(
    account_id: str,
    call: str,
    payments: list[Payment],
    device_rows: list[tuple[str, int]],
    ip_rows: list[tuple[str, int]],
    device_accounts: Mapping[str, Collection[str]],
    ip_accounts: Mapping[str, Collection[str]],
    config: ProfileConfig | None = None,
) -> AccountProfile:
    config = config or ProfileConfig()
    ordered = sorted(payments, key=lambda item: item.ts_ns)
    if ordered:
        observed = datetime.fromtimestamp(ordered[-1].ts_ns / 1e9, UTC).strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        end_ns = ordered[-1].ts_ns
        activity = {
            name: _window_activity(ordered, end_ns, days, config)
            for name, days in SPANS
        }
    else:
        observed = None
        activity = {name: _blank_activity() for name, _days in SPANS}
    devices, addresses, accounts, endpoints, graph_stats = _neighborhood(
        account_id,
        device_rows,
        ip_rows,
        device_accounts,
        ip_accounts,
        config,
    )
    return AccountProfile(
        account_id=account_id,
        call=call,
        observed_through=observed,
        activity=activity,
        graph_stats=graph_stats,
        endpoints=endpoints,
        devices=devices,
        addresses=addresses,
        accounts=accounts,
    )


def extract_profiles(
    labels_path: str | Path,
    transaction_path: str | Path,
    *,
    max_accounts: int | None = None,
    config: ProfileConfig | None = None,
) -> list[AccountProfile]:
    """One profile per account. A mule account's sends and receives before onset are normal.

    A mule with activity on both sides of onset yields a ``not_mule`` snapshot of its
    pre-onset history, then the ``mule`` snapshot of its full history. A mule never
    active after onset is ``not_mule``. A mule without an onset stays ``mule``.
    """

    config = config or ProfileConfig()
    labels = load_labels(labels_path)
    chosen = select_account_ids(labels, max_accounts, config.seed)
    chosen_set = set(chosen)
    selected = labels.loc[labels["account_id"].isin(chosen_set)]
    is_mule = selected["is_mule"].eq(1)
    calls = dict(
        zip(
            selected["account_id"].tolist(),
            np.where(is_mule, "mule", "not_mule").tolist(),
            strict=True,
        )
    )
    mules = selected.loc[is_mule & selected["onset_ts_ms"].notna()]
    onsets = {
        account_id: int(onset_ms) * NS_PER_MS
        for account_id, onset_ms in zip(
            mules["account_id"].tolist(), mules["onset_ts_ms"].tolist(), strict=True
        )
    }
    logger.info("profiling %s accounts", f"{len(chosen):,}")
    payments, device_rows, ip_rows, device_accounts, ip_accounts = scan_payments(
        transaction_path, chosen_set, config.chunk_size
    )
    profiles = []
    pre_onset = 0
    total = len(chosen)
    for index, account_id in enumerate(chosen, start=1):
        history = payments.pop(account_id, [])
        call = calls[account_id]
        onset_ns = onsets.get(account_id)
        if onset_ns is not None:
            before = [item for item in history if item.ts_ns < onset_ns]
            if len(before) == len(history):
                call = "not_mule"
            elif before:
                device_before, ip_before = _sender_endpoints(before)
                snapshot = profile_account(
                    account_id,
                    "not_mule",
                    before,
                    device_before,
                    ip_before,
                    _users_before(device_accounts, device_before, onset_ns),
                    _users_before(ip_accounts, ip_before, onset_ns),
                    config,
                )
                snapshot.pre_onset = True
                profiles.append(snapshot)
                pre_onset += 1
        profiles.append(
            profile_account(
                account_id,
                call,
                history,
                device_rows.get(account_id, []),
                ip_rows.get(account_id, []),
                device_accounts,
                ip_accounts,
                config,
            )
        )
        if index % 5000 == 0 or index == total:
            logger.info("profiled %s / %s accounts", f"{index:,}", f"{total:,}")
    logger.info("added %s pre-onset not_mule snapshots of mule accounts", f"{pre_onset:,}")
    return profiles
