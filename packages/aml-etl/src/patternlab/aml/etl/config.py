"""AMLNet detection feature settings from Huda et al. (arXiv:2509.11595)."""

from dataclasses import dataclass

# Shared day windows for relative_size_*, velocity_*, periodicity_*, and flow_*.
# Change this tuple only.
LOOKBACK_WINDOWS_DAYS: tuple[int, ...] = (7, 30, 90)

FLOW_WINDOW_BASES: tuple[str, ...] = (
    "in_n",
    "cp_in_u",
    "cp_out_u",
    "total_in",
    "total_out",
    "forwarding_ratio",
)


def relative_size_column(days: int) -> str:
    return f"relative_size_{days}d"


def velocity_window_column(days: int) -> str:
    return f"velocity_{days}d"


def periodicity_column(days: int) -> str:
    return f"periodicity_{days}d"


def flow_window_column(base: str, days: int) -> str:
    return f"{base}_{days}d"


def feature_columns(
    windows: tuple[int, ...] | None = None,
) -> tuple[str, ...]:
    days = LOOKBACK_WINDOWS_DAYS if windows is None else windows
    flow = tuple(
        name
        for base in FLOW_WINDOW_BASES
        for name in (base, *(flow_window_column(base, d) for d in days))
    )
    return (
        "amount",
        *(relative_size_column(d) for d in days),
        "structuring_indicator",
        "velocity",
        *(velocity_window_column(d) for d in days),
        *(periodicity_column(d) for d in days),
        "temporal_deviation",
        "degree",
        "centrality",
        "clustering",
        "repeat_payee",
        "reverse_payee",
        *flow,
    )


FEATURE_COLUMNS: tuple[str, ...] = feature_columns()

# Paper bands are AUD. Input money is Omani rial. Round to nearest 10 OMR
# so 10_000 AUD → 2,750 OMR, not 2747.6999999999994.
AUD_TO_OMR: float = 0.27476999999999996


def omr_from_aud(aud: float, *, ndigits: int = -1) -> float:
    return float(round(aud * AUD_TO_OMR, ndigits))


PASSTHROUGH_COLUMNS: tuple[str, ...] = (
    "step",
    "timestamp",
    "txn_id",
    "type",
    "category",
    "nameOrig",
    "nameDest",
    "nameOrig_source",
    "nameDest_source",
    "customer_id",
    "payer_account_number",
    "payee_account_number",
    "hour",
    "day_of_week",
    "day_of_month",
    "month",
    "isFraud",
    "isMoneyLaundering",
    "laundering_typology",
)


@dataclass(frozen=True)
class FeatureConfig:
    """
    Detection-unit parameters from Algorithm 2 / Section 3.3.

    Batch size 1,000 is the paper's detection-unit size (unused here).
    Network metrics use the originator/destination in-out counterparty chain.
    Cash bands are the paper's AUD thresholds converted to OMR (AUD_TO_OMR,
    rounded): reporting OMR 2,750; tight splits OMR 2,340–OMR 2,720;
    sequence band from OMR 550.
    """

    batch_size: int = 1_000
    # A/B in-out chain graph: hop cap and unique counterparties per direction.
    network_max_depth: int = 7
    network_max_children: int = 5
    reporting_threshold: float = omr_from_aud(10_000)
    # Tight band: paper's "just below threshold" splits, in OMR.
    structuring_low: float = omr_from_aud(8_500)
    structuring_high: float = omr_from_aud(9_900)
    # Broader band for split sequences that stay under the reporting threshold.
    structuring_sequence_low: float = omr_from_aud(2_000)
    business_hour_start: int = 9
    business_hour_end: int = 17
    velocity_lookback_hours: float = 24.0
    structuring_lookback_hours: float = 48.0
    lookback_windows_days: tuple[int, ...] = LOOKBACK_WINDOWS_DAYS
    # Second lookback window (index 1 → 30d with the default tuple).
    inflow_chain_window_index: int = 1
    # Related-tx band vs the A→B amount: remaining after 0%–80% laundering cut.
    inflow_chain_commission_max: float = 0.80
    inflow_chain_max_depth: int = 3
    inflow_chain_max_children: int = 5
    # day_of_week : 5 = Saturday, 6 = Sunday
    weekend_days: tuple[int, ...] = (5, 6)
    # Gold JSONL confidence score (jsonl.py). k_max is binomial n.
    gold_k_max: int = 4
    gold_complete_floor: float = 0.95
    gold_enlighten_k: int = 3
