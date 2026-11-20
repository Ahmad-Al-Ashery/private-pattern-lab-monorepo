"""Call-stratified JSONL split. Every snapshot of an account lands in the same split."""

from __future__ import annotations

import json
import random
from collections import defaultdict
from pathlib import Path
from typing import Any


SPLIT_NAMES = ("train", "validation", "test")
# Rare mule accounts are assigned before the large not_mule pool.
STRATUM_PRIORITY = ("mule", "not_mule")


def record_call(record: dict[str, Any]) -> str:
    verdict = record.get("verdict") or {}
    call = verdict.get("call")
    if not isinstance(call, str) or not call:
        raise ValueError("each record needs verdict.call for stratified splitting")
    return call


def allocate_counts(size: int, validation_fraction: float, test_fraction: float) -> dict[str, int]:
    if size <= 0:
        return {name: 0 for name in SPLIT_NAMES}
    fractions = {
        "test": test_fraction,
        "validation": validation_fraction,
        "train": 1.0 - validation_fraction - test_fraction,
    }
    raw = {name: size * fractions[name] for name in SPLIT_NAMES}
    counts = {name: int(raw[name]) for name in SPLIT_NAMES}
    leftover = size - sum(counts.values())
    by_remainder = sorted(SPLIT_NAMES, key=lambda name: raw[name] - counts[name], reverse=True)
    for name in by_remainder[:leftover]:
        counts[name] += 1
    if counts["train"] == 0 and size >= 1:
        donor = max(
            (name for name in SPLIT_NAMES if name != "train"),
            key=lambda name: counts[name],
        )
        if counts[donor] > 0:
            counts[donor] -= 1
            counts["train"] += 1
    return counts


def assign_accounts(
    account_ids: list[str],
    validation_fraction: float,
    test_fraction: float,
    seed: int,
    salt: str,
) -> dict[str, str]:
    ordered = sorted(account_ids)
    rng = random.Random(f"{seed}:{salt}")
    rng.shuffle(ordered)
    counts = allocate_counts(len(ordered), validation_fraction, test_fraction)
    assignment: dict[str, str] = {}
    index = 0
    for split, count in (
        ("test", counts["test"]),
        ("validation", counts["validation"]),
        ("train", counts["train"]),
    ):
        for account_id in ordered[index : index + count]:
            assignment[account_id] = split
        index += count
    return assignment


def split_records(
    records: list[dict[str, Any]],
    *,
    validation_fraction: float = 0.1,
    test_fraction: float = 0.1,
    seed: int = 7,
) -> dict[str, list[dict[str, Any]]]:
    if validation_fraction < 0 or test_fraction < 0 or validation_fraction + test_fraction >= 1:
        raise ValueError("split fractions must be non-negative and sum to less than 1")
    # A mule account also has a pre-onset not_mule snapshot. It is stratified as mule.
    account_calls: dict[str, str] = {}
    for record in records:
        account_id = str(record.get("account_id") or "")
        if not account_id:
            raise ValueError("each record needs account_id")
        call = record_call(record)
        if account_calls.get(account_id) != "mule":
            account_calls[account_id] = call
    by_call: dict[str, list[str]] = defaultdict(list)
    for account_id, call in account_calls.items():
        by_call[call].append(account_id)
    assignment: dict[str, str] = {}
    for call in STRATUM_PRIORITY:
        if call not in by_call:
            continue
        assignment.update(
            assign_accounts(by_call.pop(call), validation_fraction, test_fraction, seed, call)
        )
    for call, account_ids in sorted(by_call.items()):
        assignment.update(
            assign_accounts(account_ids, validation_fraction, test_fraction, seed, call)
        )
    grouped: dict[str, list[dict[str, Any]]] = {name: [] for name in SPLIT_NAMES}
    for record in records:
        grouped[assignment[str(record["account_id"])]].append(record)
    return grouped


def write_splits(
    input_path: str | Path,
    output_directory: str | Path,
    *,
    validation_fraction: float = 0.1,
    test_fraction: float = 0.1,
    seed: int = 7,
) -> dict[str, int]:
    records = []
    with Path(input_path).open(encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if text:
                records.append(json.loads(text))
    grouped = split_records(
        records,
        validation_fraction=validation_fraction,
        test_fraction=test_fraction,
        seed=seed,
    )
    output_directory = Path(output_directory)
    output_directory.mkdir(parents=True, exist_ok=True)
    counts = {}
    for name, rows in grouped.items():
        path = output_directory / f"{name}.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        counts[name] = len(rows)
    return counts
