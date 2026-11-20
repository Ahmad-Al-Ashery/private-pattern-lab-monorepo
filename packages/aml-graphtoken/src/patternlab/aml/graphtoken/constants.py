"""Stable input feature definitions used by training and inference."""

FEATURE_NAMES = [
    "amount",
    "relative_size_7d",
    "relative_size_30d",
    "relative_size_90d",
    "structuring_indicator",
    "velocity",
    "velocity_7d",
    "velocity_30d",
    "velocity_90d",
    "periodicity_7d",
    "periodicity_30d",
    "periodicity_90d",
    "temporal_deviation",
    "degree",
    "centrality",
    "clustering",
    "repeat_payee",
    "reverse_payee",
    "in_n",
    "in_n_7d",
    "in_n_30d",
    "in_n_90d",
    "cp_in_u",
    "cp_in_u_7d",
    "cp_in_u_30d",
    "cp_in_u_90d",
    "cp_out_u",
    "cp_out_u_7d",
    "cp_out_u_30d",
    "cp_out_u_90d",
    "total_in",
    "total_in_7d",
    "total_in_30d",
    "total_in_90d",
    "total_out",
    "total_out_7d",
    "total_out_30d",
    "total_out_90d",
    "forwarding_ratio",
    "forwarding_ratio_7d",
    "forwarding_ratio_30d",
    "forwarding_ratio_90d",
    "velocity_threshold",
]

FEATURE_WINDOWS = ("current", "7d", "30d", "90d")


def feature_window(name: str) -> str:
    """Assign each snapshot feature to exactly one feature token."""
    for suffix in ("7d", "30d", "90d"):
        if name.endswith(f"_{suffix}"):
            return suffix
    return "current"


LOG1P_FEATURE_PREFIXES = (
    "amount",
    "relative_size",
    "velocity",
    "degree",
    "in_n",
    "cp_in_u",
    "cp_out_u",
    "total_in",
    "total_out",
    "forwarding_ratio",
)

NODE_FEATURE_DIM = 4
EDGE_FEATURE_DIM = 8

BENIGN_LABELS = frozenset({"benign_normal", "benign_high_velocity"})
# Gold JSON with tag-list reasons is well under 160 characters.
# 192 leaves headroom if generation emits extra tags.
MAX_GENERATION_TOKENS = 192

