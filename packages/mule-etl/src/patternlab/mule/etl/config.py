"""Lookbacks, cash bands, and neighborhood caps for account profiles."""

from __future__ import annotations

from dataclasses import dataclass

# PhantomLedger amounts in the CSV extracts are already OMR.
USD_TO_OMR: float = 384.49 / 1000

# Generator cash rules were USD. Reporting is the $10,000 line.
REPORTING_USD: float = 10_000.0
# Just-under-reporting splits use the generator epsilon band [$8,500, $9,950).
SPLIT_LOW_USD: float = 8_500.0
SPLIT_HIGH_USD: float = 9_950.0

SPANS: tuple[tuple[str, float], ...] = (
    ("day", 1.0),
    ("week", 7.0),
    ("month", 30.0),
    ("quarter", 90.0),
)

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

MARK_ORDER: tuple[str, ...] = (
    "pass_through",
    "no_pass_through",
    "fan_in",
    "rapid_forward",
    "fast_sending",
    "near_threshold",
    "shared_device",
    "unique_device",
    "shared_ip",
    "off_hours",
    "short_history",
)

POSITIVE_MARKS: frozenset[str] = frozenset(
    {
        "pass_through",
        "fan_in",
        "rapid_forward",
        "fast_sending",
        "near_threshold",
        "shared_device",
        "shared_ip",
        "off_hours",
        "short_history",
    }
)


def omr_from_usd(usd: float) -> float:
    return float(usd * USD_TO_OMR)


@dataclass(frozen=True)
class ProfileConfig:
    """Thresholds live here. Reason tokens never repeat these numbers."""

    reporting_line: float = omr_from_usd(REPORTING_USD)
    split_low: float = omr_from_usd(SPLIT_LOW_USD)
    split_high: float = omr_from_usd(SPLIT_HIGH_USD)
    business_hour_start: int = 9
    business_hour_end: int = 17
    max_devices: int = 8
    max_addresses: int = 8
    max_linked_accounts: int = 32
    pass_through_min: float = 0.5
    fan_in_payers: int = 8
    fast_sending_pace: float = 3.0
    off_hours_shift: float = 0.5
    gold_k_max: int = 4
    not_mule_score: float = 0.95
    undersample_not_mule: int = 2000
    seed: int = 7
    chunk_size: int = 200_000
