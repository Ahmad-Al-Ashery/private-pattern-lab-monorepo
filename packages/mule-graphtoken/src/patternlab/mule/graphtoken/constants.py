"""Account-profile feature names used by the window tokenizers."""

from __future__ import annotations

ACTIVITY_KEYS: tuple[str, ...] = (
    "inbound_payments",
    "outbound_payments",
    "distinct_payers",
    "distinct_payees",
    "money_in",
    "money_out",
    "pass_through",
    "send_pace",
    "gap_regularity",
    "hour_shift",
    "size_vs_history",
    "near_threshold_splits",
)

SPANS: tuple[str, ...] = ("day", "week", "month", "quarter")

ENDPOINT_KEYS: tuple[str, ...] = (
    "device_count",
    "ip_count",
    "shared_device_accounts",
    "shared_ip_accounts",
    "multi_shared_accounts",
    "neighbor_degree",
    "bridge_score",
    "cluster_score",
)

FEATURE_WINDOWS: tuple[str, ...] = SPANS + ("endpoints",)

FEATURE_NAMES: tuple[str, ...] = tuple(
    f"{span}/{key}" for span in SPANS for key in ACTIVITY_KEYS
) + tuple(f"endpoints/{key}" for key in ENDPOINT_KEYS)

LOG1P_FEATURE_PREFIXES: tuple[str, ...] = (
    "inbound_payments",
    "outbound_payments",
    "distinct_payers",
    "distinct_payees",
    "money_in",
    "money_out",
    "pass_through",
    "send_pace",
    "size_vs_history",
    "near_threshold_splits",
    "device_count",
    "ip_count",
    "shared_device_accounts",
    "shared_ip_accounts",
    "multi_shared_accounts",
    "neighbor_degree",
)

# Node channels: subject, linked account, device, address, then
# log1p(other accounts on the endpoint) and log1p(endpoints a linked account shares).
NODE_FEATURE_DIM = 6
# Edge channels: log1p(subject payment count), direction away from the subject, second hop.
EDGE_FEATURE_DIM = 3
CALLS = ("mule", "not_mule")
BENIGN_CALLS = frozenset({"not_mule"})
MAX_GENERATION_TOKENS = 192


def feature_window(name: str) -> str:
    """Assign each flattened signal to one window token."""
    return name.split("/", 1)[0]


def feature_leaf(name: str) -> str:
    return name.split("/", 1)[1]
