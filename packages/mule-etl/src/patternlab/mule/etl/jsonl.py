"""Write one account JSON object per line."""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

from .config import ACTIVITY_KEYS, SPANS, ProfileConfig
from .extract import AccountProfile
from .programmatic_reason import build_marks, verdict_score


def profile_to_record(profile: AccountProfile, config: ProfileConfig | None = None) -> dict[str, Any]:
    config = config or ProfileConfig()
    marks = build_marks(profile, config)
    return {
        "origin": "PhantomLedger",
        "account_id": profile.account_id,
        "observed_through": profile.observed_through,
        "signals": {
            "span": [name for name, _days in SPANS],
            "activity": profile.activity,
            "graph_stats": profile.graph_stats,
            "endpoints": profile.endpoints,
            "neighborhood": {
                "devices": profile.devices,
                "addresses": profile.addresses,
                "accounts": profile.accounts,
            },
        },
        "verdict": {
            "call": profile.call,
            "marks": marks,
            "score": verdict_score(profile.call, marks, config),
        },
    }


def keep_index(profiles: list[AccountProfile], cap: int | None, seed: int) -> set[int] | None:
    """Keep every mule and its pre-onset snapshot. ``cap`` limits other not_mule rows. ``None`` keeps everyone."""

    if cap is None:
        return None
    if cap < 0:
        raise ValueError("undersample_not_mule must be >= 0")
    mule_idx = [
        i for i, profile in enumerate(profiles) if profile.call == "mule" or profile.pre_onset
    ]
    other_idx = [
        i for i, profile in enumerate(profiles) if profile.call != "mule" and not profile.pre_onset
    ]
    if cap >= len(other_idx):
        return None
    rng = random.Random(seed)
    rng.shuffle(other_idx)
    return set(mule_idx + other_idx[:cap])


def iter_records(
    profiles: list[AccountProfile],
    *,
    undersample_not_mule: int | None,
    seed: int,
    config: ProfileConfig | None = None,
) -> Iterator[dict[str, Any]]:
    chosen = keep_index(profiles, undersample_not_mule, seed)
    for index, profile in enumerate(profiles):
        if chosen is not None and index not in chosen:
            continue
        yield profile_to_record(profile, config)


def write_jsonl(
    profiles: list[AccountProfile],
    path: str | Path,
    *,
    undersample_not_mule: int | None,
    seed: int,
    config: ProfileConfig | None = None,
) -> tuple[Path, dict[str, int]]:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    counts: Counter[str] = Counter()
    with path.open("w", encoding="utf-8") as handle:
        for record in iter_records(
            profiles,
            undersample_not_mule=undersample_not_mule,
            seed=seed,
            config=config,
        ):
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            counts[str(record["verdict"]["call"])] += 1
    return path, dict(counts)


def write_feature_csv(profiles: list[AccountProfile], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    for profile in profiles:
        row: dict[str, Any] = {
            "account_id": profile.account_id,
            "call": profile.call,
            "observed_through": profile.observed_through,
        }
        for name, _days in SPANS:
            for key in ACTIVITY_KEYS:
                row[f"{name}_{key}"] = profile.activity[name][key]
        row.update(profile.graph_stats)
        row.update(profile.endpoints)
        rows.append(row)
    pd.DataFrame(rows).to_csv(path, index=False)
    return path
