"""Load taxonomy.yaml once and refuse to start if it is inconsistent.

Override the file with ``TAXONOMY_PATH``.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PATH = Path(__file__).resolve().parent / "taxonomy.yaml"


class TaxonomyError(ValueError):
    pass


def _check(data: dict[str, Any]) -> None:
    intents = set(data["intents"])
    stages = set(data["tactic_stages"])
    problems: list[str] = []

    def pair(where: str, entry: dict[str, Any]) -> None:
        intent, stage = entry.get("intent"), entry.get("stage")
        if intent is not None and intent not in intents:
            problems.append(f"{where}: unknown intent {intent!r}")
        if stage is not None and stage not in stages:
            problems.append(f"{where}: unknown stage {stage!r}")

    intent_src = data["sources"]["intent"]
    for label, entry in intent_src["labels"].items():
        pair(f"sources.intent.labels.{label}", entry)
    for alias, target in (intent_src.get("aliases") or {}).items():
        if target not in intent_src["labels"]:
            problems.append(f"sources.intent.aliases.{alias}: points at unknown label {target!r}")
    for call, entry in data["sources"]["mule"]["calls"].items():
        pair(f"sources.mule.calls.{call}", entry)
    pair("sources.ato.is_ato", data["sources"]["ato"]["is_ato"])
    for symbol, stage in data["journey_stages"].items():
        if stage not in stages:
            problems.append(f"journey_stages.{symbol}: unknown stage {stage!r}")

    codes = reason_codes_of(data)
    if len(codes) != len(set(codes)):
        dupes = sorted({code for code in codes if codes.count(code) > 1})
        problems.append(f"reason codes listed twice: {dupes}")

    if problems:
        raise TaxonomyError("taxonomy.yaml is inconsistent:\n  " + "\n  ".join(problems))


def reason_codes_of(data: dict[str, Any]) -> list[str]:
    sources = data["sources"]
    return (
        list(sources["intent"]["reason_codes"])
        + list(sources["mule"]["reason_codes"])
        + list(sources["sequence"]["reason_codes"])
        + list(data["motif_reason_codes"])
    )


@lru_cache(maxsize=1)
def load() -> dict[str, Any]:
    path = Path(os.environ.get("TAXONOMY_PATH", DEFAULT_PATH))
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    _check(data)
    return data


def version() -> int:
    return int(load()["version"])


def _key(label: str) -> str:
    return label.strip().lower().replace("-", "_").replace(" ", "_")


def intent_for_label(label: str) -> tuple[str | None, str | None] | None:
    """(intent, stage) for an intent-model label, or None if it is not in the file."""

    src = load()["sources"]["intent"]
    key = _key(label)
    key = (src.get("aliases") or {}).get(key, key)
    entry = src["labels"].get(key)
    if entry is None:
        return None
    return entry["intent"], entry["stage"]


def intent_for_mule_call(call: str | None) -> tuple[str | None, str | None]:
    entry = load()["sources"]["mule"]["calls"].get(_key(call or ""), {})
    return entry.get("intent"), entry.get("stage")


def stage_for_symbol(symbol: str) -> str | None:
    return load()["journey_stages"].get(symbol)


def all_reason_codes() -> set[str]:
    return set(reason_codes_of(load()))
