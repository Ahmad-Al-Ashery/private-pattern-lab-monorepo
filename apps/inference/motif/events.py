"""Turn one entity's payments into a symbolic fraud journey.

A new beneficiary is the first outbound payment to a counterparty in the loaded
history. There is no beneficiary-addition table.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta


EPISODE_GAP = timedelta(hours=72)
DORMANT_GAP = timedelta(days=90)
TEST_FOLLOW = timedelta(hours=24)
DRAIN_WINDOW = timedelta(hours=2)
ATM_WINDOW = timedelta(minutes=60)
FAIL_WINDOW = timedelta(minutes=30)
FAN_WINDOW = timedelta(hours=24)

TEST_RATIO = 0.05
LARGE_RATIO = 10.0
DRAIN_RATIO = 0.85
FAN_MIN = 10
FAIL_MIN = 3

JOURNEYS: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (
        ("new_beneficiary_payment", "small_test_transfer", "large_transfer", "account_drain"),
        "NEW_BENEFICIARY_TEST_THEN_DRAIN",
        "mule",
        "cashout",
    ),
    (
        ("new_beneficiary_payment", "large_transfer", "account_drain"),
        "NEW_BENEFICIARY_THEN_DRAIN",
        "mule",
        "cashout",
    ),
    (
        ("dormant_reactivation", "new_beneficiary_payment", "account_drain"),
        "DORMANT_NEW_BENEFICIARY_DRAIN",
        "mule",
        "cashout",
    ),
    (
        ("fan_in_burst", "account_drain"),
        "FAN_IN_THEN_DRAIN",
        "mule",
        "cashout",
    ),
    (
        ("credit_then_atm_cashout",),
        "CREDIT_THEN_ATM_CASHOUT",
        "mule",
        "cashout",
    ),
)


@dataclass
class Payment:
    ts: datetime
    amount: float
    direction: str
    counterparty_id: str
    channel: str = ""
    status: str = ""
    txn_id: str = ""


@dataclass
class Episode:
    start_ts: datetime
    end_ts: datetime
    sequence: list[str]
    txn_ids: list[str]
    outbound_amount: float
    conditions: list[str] = field(default_factory=list)


def _contains(haystack: list[str], needle: tuple[str, ...]) -> bool:
    index = 0
    for item in haystack:
        if index < len(needle) and item == needle[index]:
            index += 1
    return index == len(needle)


def match_journey(sequence: list[str]) -> tuple[str, str | None, str | None]:
    """Longest known journey contained in ``sequence``, else a name from the symbols."""

    best: tuple[tuple[str, ...], str, str, str] | None = None
    for journey in JOURNEYS:
        if _contains(sequence, journey[0]) and (best is None or len(journey[0]) > len(best[0])):
            best = journey
    if best is not None:
        return best[1], best[2], best[3]
    if not sequence:
        return "NO_SYMBOLIC_PATTERN", None, None
    ordered = list(dict.fromkeys(sequence))
    return "_".join(part.upper() for part in ordered), None, None


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _distinct(window: list[tuple[datetime, str]], now: datetime) -> int:
    kept = [item for item in window if now - item[0] <= FAN_WINDOW]
    window[:] = kept
    return len({counterparty for _ts, counterparty in kept})


def symbolize(payments: list[Payment]) -> list[Episode]:
    """Split ``payments`` into episodes and attach the symbols that fired.

    Counterparties already seen earlier in ``payments`` are not new. Callers
    pass the loaded history, not a beneficiary table.
    """

    ordered = sorted(payments, key=lambda item: item.ts)
    episodes: list[Episode] = []
    current_symbols: list[str] = []
    current_txns: list[str] = []
    current_conditions: list[str] = []
    current_out = 0.0
    start_ts: datetime | None = None
    end_ts: datetime | None = None
    seen_out: set[str] = set()
    prior_out: list[float] = []
    failures: list[datetime] = []
    fan_in: list[tuple[datetime, str]] = []
    fan_out: list[tuple[datetime, str]] = []
    fan_in_done = False
    fan_out_done = False
    previous: datetime | None = None

    def close() -> None:
        nonlocal start_ts, end_ts, current_symbols, current_txns, current_conditions, current_out
        if start_ts is None or end_ts is None:
            return
        episodes.append(
            Episode(
                start_ts=start_ts,
                end_ts=end_ts,
                sequence=list(current_symbols),
                txn_ids=list(current_txns),
                outbound_amount=current_out,
                conditions=list(dict.fromkeys(current_conditions)),
            )
        )
        current_symbols = []
        current_txns = []
        current_conditions = []
        current_out = 0.0
        start_ts = None
        end_ts = None

    for index, payment in enumerate(ordered):
        if previous is not None and payment.ts - previous > EPISODE_GAP:
            close()
            fan_in_done = False
            fan_out_done = False
            fan_in.clear()
            fan_out.clear()
        if start_ts is None:
            start_ts = payment.ts
        end_ts = payment.ts
        if payment.txn_id:
            current_txns.append(payment.txn_id)

        symbols: list[str] = []
        if previous is not None and payment.ts - previous >= DORMANT_GAP:
            symbols.append("dormant_reactivation")
            current_conditions.append("gap_since_previous_event >= 90d")

        median = _median(prior_out)
        if payment.direction == "out" and payment.counterparty_id:
            if payment.counterparty_id not in seen_out:
                symbols.append("new_beneficiary_payment")
                current_conditions.append(
                    "counterparty not seen in this entity's earlier outbound payments"
                )
                seen_out.add(payment.counterparty_id)
            later = any(
                later_payment.direction == "out"
                and later_payment.counterparty_id == payment.counterparty_id
                and later_payment.amount > payment.amount
                and later_payment.ts - payment.ts <= TEST_FOLLOW
                for later_payment in ordered[index + 1 :]
            )
            small = median is not None and payment.amount <= TEST_RATIO * median and later
            if small:
                symbols.append("small_test_transfer")
                current_conditions.append(
                    "amount <= 5% of prior outbound median, then a larger payment to the same counterparty within 24h"
                )
            if median is not None and payment.amount >= LARGE_RATIO * median:
                symbols.append("large_transfer")
                current_conditions.append("amount >= 10x prior outbound median")
            inflow = sum(
                earlier.amount
                for earlier in ordered[: index + 1]
                if earlier.direction == "in" and payment.ts - DRAIN_WINDOW <= earlier.ts <= payment.ts
            )
            if inflow > 0 and payment.amount >= DRAIN_RATIO * inflow:
                symbols.append("account_drain")
                current_conditions.append("outflow >= 85% of inflow within 2h")
            if "ATM" in payment.channel.upper():
                credited = any(
                    earlier.direction == "in" and payment.ts - ATM_WINDOW <= earlier.ts <= payment.ts
                    for earlier in ordered[: index + 1]
                )
                if credited:
                    symbols.append("credit_then_atm_cashout")
                    current_conditions.append("ATM cash-out within 60m of a credit")
            prior_out.append(payment.amount)
            current_out += payment.amount
            fan_out.append((payment.ts, payment.counterparty_id))
            if not fan_out_done and _distinct(fan_out, payment.ts) >= FAN_MIN:
                symbols.append("fan_out_burst")
                current_conditions.append(">= 10 distinct receivers in 24h")
                fan_out_done = True

        if payment.direction == "in" and payment.counterparty_id:
            fan_in.append((payment.ts, payment.counterparty_id))
            if not fan_in_done and _distinct(fan_in, payment.ts) >= FAN_MIN:
                symbols.append("fan_in_burst")
                current_conditions.append(">= 10 distinct senders in 24h")
                fan_in_done = True

        if payment.status == "failed":
            failures.append(payment.ts)
        elif payment.status == "success":
            recent = [stamp for stamp in failures if payment.ts - stamp <= FAIL_WINDOW]
            if len(recent) >= FAIL_MIN:
                symbols.append("failed_then_success")
                current_conditions.append("3 or more failures then a success within 30m")
            failures = recent

        current_symbols.extend(symbols)
        previous = payment.ts

    close()
    return episodes


def window_label(start: datetime, end: datetime) -> str:
    seconds = max(0, int((end - start).total_seconds()))
    if seconds < 3600:
        return f"{max(1, seconds // 60) if seconds else 0}m"
    if seconds < 86400:
        return f"{max(1, seconds // 3600)}h"
    return f"{max(1, seconds // 86400)}d"
