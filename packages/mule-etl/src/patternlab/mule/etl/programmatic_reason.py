"""Gold account marks. Tokens name the pattern and never repeat a number."""

from __future__ import annotations

import re

from .config import MARK_ORDER, POSITIVE_MARKS, ProfileConfig
from .extract import AccountProfile

_TOKEN = re.compile(r"^[a-z]+(?:_[a-z]+)*$")


def assert_marks(marks: list[str]) -> list[str]:
    for mark in marks:
        if not _TOKEN.fullmatch(mark):
            raise ValueError(f"mark must be a short token without digits: {mark!r}")
    return marks


def build_marks(profile: AccountProfile, config: ProfileConfig | None = None) -> list[str]:
    config = config or ProfileConfig()
    quarter = profile.activity["quarter"]
    day = profile.activity["day"]
    week = profile.activity["week"]
    present: set[str] = set()

    same_day_forward = (
        day["inbound_payments"] > 0
        and day["outbound_payments"] > 0
        and day["pass_through"] >= config.pass_through_min
    )
    if quarter["money_in"] > 0 and quarter["pass_through"] >= config.pass_through_min:
        present.add("pass_through")
    else:
        present.add("no_pass_through")
    if quarter["distinct_payers"] >= config.fan_in_payers:
        present.add("fan_in")
    if same_day_forward:
        present.add("rapid_forward")
    if day["send_pace"] >= config.fast_sending_pace:
        present.add("fast_sending")
    if quarter["near_threshold_splits"] > 0:
        present.add("near_threshold")
    if profile.endpoints["shared_device_accounts"] > 0:
        present.add("shared_device")
    else:
        present.add("unique_device")
    if profile.endpoints["shared_ip_accounts"] > 0:
        present.add("shared_ip")
    if quarter["hour_shift"] >= config.off_hours_shift:
        present.add("off_hours")
    quarter_payments = quarter["inbound_payments"] + quarter["outbound_payments"]
    week_payments = week["inbound_payments"] + week["outbound_payments"]
    if quarter_payments > 0 and quarter_payments == week_payments:
        present.add("short_history")

    marks = [mark for mark in MARK_ORDER if mark in present]
    return assert_marks(marks)


def verdict_score(call: str, marks: list[str], config: ProfileConfig | None = None) -> float:
    config = config or ProfileConfig()
    if call == "not_mule":
        return float(config.not_mule_score)
    evidence = sum(1 for mark in marks if mark in POSITIVE_MARKS)
    trials = max(int(config.gold_k_max), 1)
    successes = min(max(evidence, 1), trials)
    return round((successes + 0.5) / (trials + 1.0), 3)
