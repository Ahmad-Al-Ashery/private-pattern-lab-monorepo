#!/usr/bin/env python3
"""Entity-grouped, label-stratified JSONL split.

All records for one `entity_id` stay in one split. Entities are grouped by their
rarest label so uncommon AML classes still appear in train, validation, and test.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

STRATUM_PRIORITY = (
    "integration",
    "structuring",
    "benign_high_velocity",
    "layering",
    "benign_normal",
)
SPLIT_NAMES = ("train", "validation", "test")


def record_label(record: dict[str, Any]) -> str:
    output = record.get("output") or {}
    label = output.get("label")
    if not isinstance(label, str) or not label:
        raise ValueError("each record needs output.label for stratified splitting")
    return label


def stratum_for_labels(labels: set[str]) -> str:
    for name in STRATUM_PRIORITY:
        if name in labels:
            return name
    return sorted(labels)[0]


def allocate_counts(
    size: int, validation_fraction: float, test_fraction: float
) -> dict[str, int]:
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
    by_remainder = sorted(
        SPLIT_NAMES, key=lambda name: raw[name] - counts[name], reverse=True
    )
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


def assign_entities(
    entity_ids: list[str],
    validation_fraction: float,
    test_fraction: float,
    seed: int,
    salt: str,
) -> dict[str, str]:
    ordered = sorted(entity_ids)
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
        for entity_id in ordered[index : index + count]:
            assignment[entity_id] = split
        index += count
    return assignment


def split_records(
    records: list[dict[str, Any]],
    validation_fraction: float,
    test_fraction: float,
    seed: int,
) -> dict[str, list[dict[str, Any]]]:
    if validation_fraction + test_fraction >= 1.0:
        raise ValueError("validation + test fractions must be below one")
    by_entity: dict[str, list[dict[str, Any]]] = defaultdict(list)
    entity_labels: dict[str, set[str]] = defaultdict(set)
    for index, record in enumerate(records):
        entity_id = str(record.get("entity_id", ""))
        if not entity_id:
            raise ValueError(f"record {index + 1} has no entity_id")
        by_entity[entity_id].append(record)
        entity_labels[entity_id].add(record_label(record))

    strata: dict[str, list[str]] = defaultdict(list)
    for entity_id, labels in entity_labels.items():
        strata[stratum_for_labels(labels)].append(entity_id)

    entity_split: dict[str, str] = {}
    for stratum, entity_ids in sorted(strata.items()):
        entity_split.update(
            assign_entities(
                entity_ids, validation_fraction, test_fraction, seed, stratum
            )
        )

    splits: dict[str, list[dict[str, Any]]] = {name: [] for name in SPLIT_NAMES}
    for entity_id, rows in by_entity.items():
        splits[entity_split[entity_id]].extend(rows)
    return splits


def label_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for record in records:
        counts[record_label(record)] += 1
    return dict(sorted(counts.items()))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output-directory", default="data")
    parser.add_argument("--validation-fraction", type=float, default=0.1)
    parser.add_argument("--test-fraction", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    records = []
    with Path(args.input).open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{args.input}:{line_number}: {exc}") from exc
    if not records:
        raise ValueError(f"{args.input} contains no examples")

    splits = split_records(
        records, args.validation_fraction, args.test_fraction, args.seed
    )
    destination = Path(args.output_directory)
    destination.mkdir(parents=True, exist_ok=True)
    summary = {}
    for name, rows in splits.items():
        path = destination / f"{name}.jsonl"
        with path.open("w", encoding="utf-8") as handle:
            for record in rows:
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        summary[name] = {"examples": len(rows), "labels": label_counts(rows)}
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
