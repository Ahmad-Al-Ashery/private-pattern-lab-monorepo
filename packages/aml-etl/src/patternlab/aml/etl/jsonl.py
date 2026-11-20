"""Write eval_zeroshot.py JSONL from Algorithm 2 feature rows.

Labels and typology never go into ``input``. Gold stays in ``output``.
All feature columns, including ``centrality`` and ``clustering``, go into ``tx``.
``inflow_chain`` is a JSON ``z2.py`` forest: ``[root, [[id, minutes, amount, reverse, children], ...]]``.
"""

from __future__ import annotations

import json
import logging
import math
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterator

import numpy as np
import pandas as pd

from .config import FEATURE_COLUMNS, LOOKBACK_WINDOWS_DAYS, FeatureConfig

logger = logging.getLogger(__name__)

try:
    from tqdm.auto import tqdm
except ImportError:  # pragma: no cover
    tqdm = None

INFLOW_CHAIN_COLUMN = "inflow_chain"

AMLNET_EVAL_LABELS: tuple[str, ...] = (
    "layering",
    "structuring",
    "integration",
    "benign_high_velocity",
    "benign_normal",
)

AML_TYPOLOGIES: frozenset[str] = frozenset({"layering", "structuring", "integration"})
BENIGN_LABELS: tuple[str, ...] = (
    "benign_high_velocity",
    "benign_normal",
)
ASK_FIELDS: list[str] = ["label", "reason", "confidence", "updates"]

HIGH_VELOCITY_PERCENTILE = 97
VELOCITY_THRESHOLD_BASELINE_COLUMN = "velocity_30d"
JSONL_BATCH_SIZE = 1_024
JSONL_TX_COLUMNS: tuple[str, ...] = FEATURE_COLUMNS


def features_to_eval_records(
    df: pd.DataFrame,
    *,
    undersample_benign: int | None = None,
    seed: int = 7,
    config: FeatureConfig | None = None,
    batch_size: int = JSONL_BATCH_SIZE,
    reason_provider: str | None = None,
    reason_model: str | None = None,
    include_gold: bool = True,
    score_txn_ids: set[str] | None = None,
    source: str = "AMLNet",
) -> list[dict[str, Any]]:
    """Convert a feature table into eval JSONL records (one per transaction)."""

    return [
        record
        for _index, record in _iter_eval_records(
            df,
            undersample_benign=undersample_benign,
            seed=seed,
            config=config,
            batch_size=batch_size,
            progress=False,
            reason_provider=reason_provider,
            reason_model=reason_model,
            include_gold=include_gold,
            score_txn_ids=score_txn_ids,
            source=source,
        )
    ]


def write_eval_jsonl(
    records: list[dict[str, Any]],
    path: str | Path,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
    return path


def write_eval_jsonl_from_features(
    df: pd.DataFrame,
    path: str | Path,
    *,
    undersample_benign: int | None = None,
    seed: int = 7,
    config: FeatureConfig | None = None,
    batch_size: int = JSONL_BATCH_SIZE,
    reason_provider: str | None = None,
    reason_model: str | None = None,
    include_gold: bool = True,
    score_txn_ids: set[str] | None = None,
    source: str = "AMLNet",
) -> tuple[Path, dict[str, int]]:
    """Write JSONL in one sequential pass. One record is in memory at a time."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    counts: Counter[str] = Counter()
    with path.open("w", encoding="utf-8") as handle:
        for _index, record in _iter_eval_records(
            df,
            undersample_benign=undersample_benign,
            seed=seed,
            config=config,
            batch_size=batch_size,
            progress=True,
            reason_provider=reason_provider,
            reason_model=reason_model,
            include_gold=include_gold,
            score_txn_ids=score_txn_ids,
            source=source,
        ):
            handle.write(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            if include_gold:
                counts[str(record["output"]["label"])] += 1
            else:
                counts["records"] += 1
    return path, dict(counts)


def _progress(total: int, desc: str):
    if tqdm is None or total <= 0:
        return _NullProgress()
    return tqdm(total=total, desc=desc, unit="tx", smoothing=0.05)


class _NullProgress:
    def update(self, n: int = 1) -> None:
        return None

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _iter_eval_records(
    df: pd.DataFrame,
    *,
    undersample_benign: int | None,
    seed: int,
    config: FeatureConfig | None,
    batch_size: int,
    progress: bool = True,
    reason_provider: str | None = None,
    reason_model: str | None = None,
    include_gold: bool = True,
    score_txn_ids: set[str] | None = None,
    source: str = "AMLNet",
) -> Iterator[tuple[int, dict[str, Any]]]:
    if df.empty:
        return
    missing = [c for c in JSONL_TX_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"Feature table is missing columns: {missing}")

    cfg = config or FeatureConfig()
    work = _ensure_time_order(df)
    n = len(work)
    if include_gold:
        velocity_thresholds = _normal_velocity_threshold(work)
        keep = _undersample_benign_index_set(
            work, velocity_thresholds, cap=undersample_benign, seed=seed
        )
    else:
        velocity_thresholds = np.full(n, np.nan, dtype=np.float64)
        keep = None
    window = _window_label()
    states: dict[str, dict[str, Any]] = {}
    reason_fn = None
    n_keep = n if keep is None else len(keep)
    logger.info(
        "JSONL will write %s / %s rows%s",
        f"{n_keep:,}",
        f"{n:,}",
        "; gold reason codes only on those kept rows"
        if include_gold
        else " (no gold output)",
    )

    with _progress(n_keep if progress else 0, "JSONL") as pbar:
        for i, row in enumerate(work.itertuples(index=False)):
            if keep is not None and i not in keep:
                continue
            txn_id = _row_txn_id(row, "")
            if score_txn_ids is not None and txn_id not in score_txn_ids:
                continue
            threshold = (
                float(velocity_thresholds[i])
                if np.isfinite(velocity_thresholds[i])
                else float("inf")
            )
            record = _row_to_record(
                row,
                i,
                threshold,
                window,
                include_gold=include_gold,
                source=source,
            )
            if include_gold:
                entity_id = str(record["entity_id"])
                state = states.get(entity_id)
                if state is None:
                    state = {"k_seq": 0, "prior_ids": []}
                    states[entity_id] = state
                _apply_gold_confidence(record, row, i, state, cfg)
                if reason_fn is None:
                    reason_fn = _bind_reason_fn(reason_provider, reason_model)
                record["output"]["reason"] = reason_fn(record)
            yield i, record
            if progress:
                pbar.update(1)


def _bind_reason_fn(reason_provider: str | None, reason_model: str | None):
    name = (reason_provider or "programmatic").strip().lower()
    if name in {"programmatic", "template", "local", "none", ""}:
        from .programmatic_reason import build_reason

        logger.info("gold reasons via programmatic reason codes on kept rows only")
        return build_reason
    from functools import partial

    from .reason_builder import _resolve_llm, build_reason

    provider, model = _resolve_llm(reason_provider, reason_model)
    logger.info("gold reasons via %s (%s) on kept rows only", provider, model)
    return partial(build_reason, provider=provider, model=model)


def _ensure_time_order(df: pd.DataFrame) -> pd.DataFrame:
    """Causal gold needs timestamp order; extract already sorts, from-features may not."""

    if "timestamp" not in df.columns:
        return df
    ts = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    if bool(
        ts.is_monotonic_increasing
    ):  # checks whether values are sorted in ascending order
        return df
    return df.sort_values("timestamp", kind="mergesort", ignore_index=True)


def _gold_labels_array(df: pd.DataFrame, velocity_thresholds: np.ndarray) -> np.ndarray:
    if "laundering_typology" in df.columns:
        typology = df["laundering_typology"].astype(str).str.strip().str.lower()
    else:
        typology = pd.Series(["normal"] * len(df), dtype="object")
    labels = typology.to_numpy(dtype=object)
    aml = np.isin(labels, list(AML_TYPOLOGIES))
    if VELOCITY_THRESHOLD_BASELINE_COLUMN in df.columns:
        velocity = pd.to_numeric(
            df[VELOCITY_THRESHOLD_BASELINE_COLUMN], errors="coerce"
        ).to_numpy(dtype=np.float64)
    else:
        velocity = np.zeros(len(df), dtype=np.float64)
    high = (
        np.isfinite(velocity)
        & np.isfinite(velocity_thresholds)
        & (velocity > velocity_thresholds)
    )
    out = np.where(aml, labels, np.where(high, "benign_high_velocity", "benign_normal"))
    return out.astype(object, copy=False)


def _undersample_benign_index_set(
    df: pd.DataFrame,
    velocity_thresholds: np.ndarray,
    *,
    cap: int | None,
    seed: int,
) -> set[int] | None:
    """Keep every AML row; random-undersample the two benign gold labels.

    ``cap`` is the number of benign rows to keep (``benign_normal`` and
    ``benign_high_velocity`` together, in proportion to how they appear).
    ``None`` writes the full table. ``0`` writes AML only.
    """

    if cap is None:
        return None
    if cap < 0:
        raise ValueError("undersample_benign must be >= 0")
    labels = _gold_labels_array(df, velocity_thresholds)
    unique_labels, inverse = np.unique(labels, return_inverse=True)
    by_label = {
        str(label): np.flatnonzero(inverse == i)
        for i, label in enumerate(unique_labels)
    }
    benign_counts = {label: len(by_label.get(label, [])) for label in BENIGN_LABELS}
    total_benign = sum(benign_counts.values())
    if cap >= total_benign:
        return None
    take = _proportional_take(benign_counts, cap)
    rng = random.Random(seed)
    picked: list[int] = []
    for label in AML_TYPOLOGIES:
        picked.extend(by_label.get(label, []))
    for label in BENIGN_LABELS:
        idxs = list(by_label.get(label, []))
        rng.shuffle(idxs)
        picked.extend(idxs[: take.get(label, 0)])
    return set(picked)


def _proportional_take(counts: dict[str, int], cap: int) -> dict[str, int]:
    """Largest-remainder allocation of ``cap`` across labels, capped by availability."""

    labels = [label for label, n in counts.items() if n > 0]
    total = sum(counts[label] for label in labels)
    if not labels or cap <= 0 or total <= 0:
        return {label: 0 for label in counts}
    if cap >= total:
        return dict(counts)
    quotas = {label: cap * counts[label] / total for label in labels}
    take = {label: min(counts[label], int(quotas[label])) for label in labels}
    leftover = cap - sum(take.values())
    remainder_order = sorted(
        labels,
        key=lambda label: (quotas[label] - take[label], counts[label]),
        reverse=True,
    )
    for label in remainder_order:
        if leftover <= 0:
            break
        room = counts[label] - take[label]
        if room <= 0:
            continue
        add = min(room, leftover)
        take[label] += add
        leftover -= add
    return {label: take.get(label, 0) for label in counts}


def _normal_velocity_threshold(df: pd.DataFrame) -> np.ndarray:
    """Return each account's normal 30d-rate percentile for every row."""

    required = {
        "laundering_typology",
        "nameOrig",
        VELOCITY_THRESHOLD_BASELINE_COLUMN,
    }
    if not required.issubset(df.columns):
        return np.full(len(df), np.nan, dtype=np.float64)
    typology = df["laundering_typology"].astype(str).str.strip().str.lower()
    originators = df["nameOrig"].astype(str)
    baseline_velocity = pd.to_numeric(
        df[VELOCITY_THRESHOLD_BASELINE_COLUMN], errors="coerce"
    )
    normal_velocity = baseline_velocity.where(typology == "normal")
    thresholds = normal_velocity.groupby(originators, sort=False).transform(
        lambda group: group.quantile(
            HIGH_VELOCITY_PERCENTILE / 100.0,
            interpolation="higher",
        )
    )
    return thresholds.to_numpy(dtype=np.float64)


def _gold_label(row: Any, velocity_threshold: float) -> str:
    typology = str(getattr(row, "laundering_typology", "normal")).strip().lower()
    if typology in {"layering", "structuring", "integration"}:
        return typology
    velocity = float(getattr(row, VELOCITY_THRESHOLD_BASELINE_COLUMN, 0.0) or 0.0)
    if velocity > velocity_threshold:
        return "benign_high_velocity"
    return "benign_normal"


def _row_txn_id(row: Any, fallback: str) -> str:
    value = getattr(row, "txn_id", None)
    try:
        if value is None or pd.isna(value):
            return fallback
    except (TypeError, ValueError):
        if value is None:
            return fallback
    if isinstance(value, (np.integer, int)):
        return str(int(value))
    if isinstance(value, (np.floating, float)) and math.isfinite(float(value)):
        if float(value).is_integer():
            return str(int(value))
        return str(float(value))
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "nat"}:
        return fallback
    return text


def _row_timestamp_ns(row: Any, row_index: int) -> int:
    value = getattr(row, "timestamp", None)
    try:
        if value is None or pd.isna(value):
            return row_index
    except (TypeError, ValueError):
        if value is None:
            return row_index
    ts = pd.Timestamp(value)
    if pd.isna(ts):
        return row_index
    return int(ts.value)


def _jeffreys_score(successes: int, trials: int) -> float:
    """Jeffreys posterior mean for x successes in n trials: (x + 1/2) / (n + 1)."""

    n = max(int(trials), 1)
    x = min(max(int(successes), 0), n)
    return (x + 0.5) / (n + 1.0)


def _layering_flags(tx: dict[str, Any]) -> tuple[bool, bool, bool]:
    forest = tx.get(INFLOW_CHAIN_COLUMN) or []
    has_child = False
    has_grandchild = False
    if isinstance(forest, list):
        for tree in forest:
            if not isinstance(tree, (list, tuple)) or len(tree) != 2:
                continue
            children = tree[1]
            if not isinstance(children, list) or not children:
                continue
            has_child = True
            for child in children:
                if (
                    isinstance(child, (list, tuple))
                    and len(child) > 4
                    and isinstance(child[4], list)
                    and child[4]
                ):
                    has_grandchild = True
                    break
            if has_grandchild:
                break
    passthrough = float(tx.get("forwarding_ratio") or 0.0) > 0.0
    return has_child, has_grandchild, passthrough


def _evidence_k(
    label: str,
    k_seq: int,
    tx: dict[str, Any],
    config: FeatureConfig,
) -> int:
    k = int(k_seq)
    if label == "structuring":
        indicator = float(tx.get("structuring_indicator") or 0.0)
        k = max(k, int(indicator))
    elif label == "layering":
        child, grandchild, passthrough = _layering_flags(tx)
        k += int(child) + int(grandchild) + int(passthrough)
    elif label == "integration":
        if float(tx.get("amount") or 0.0) >= float(config.reporting_threshold):
            k += 1
    return max(k, 1)


def _apply_gold_confidence(
    record: dict[str, Any],
    row: Any,
    row_index: int,
    state: dict[str, Any],
    config: FeatureConfig,
) -> None:
    """Set causal output.confidence and output.updates. Never rewrite prior rows."""

    n_trials = max(int(config.gold_k_max), 1)
    enlighten = max(int(config.gold_enlighten_k), 1)
    floor = float(config.gold_complete_floor)
    label = str(record["output"]["label"])
    if label in BENIGN_LABELS:
        record["output"]["confidence"] = round(floor, 3)
        record["output"]["updates"] = {}
        return
    state["k_seq"] = int(state["k_seq"]) + 1
    k = _evidence_k(label, int(state["k_seq"]), record["input"]["tx"], config)
    x = min(k, n_trials)
    confidence = round(_jeffreys_score(x, n_trials), 3)
    record["output"]["confidence"] = confidence
    prior_ids: list[str] = state["prior_ids"]
    if k < enlighten:
        record["output"]["updates"] = {}
    else:
        record["output"]["updates"] = {tid: confidence for tid in prior_ids}
    prior_ids.append(_row_txn_id(row, str(record["trigger_id"])))


def _window_label() -> str:
    days = ",".join(f"{d}d" for d in LOOKBACK_WINDOWS_DAYS)
    return f"24h,{days}"


def _tx_features(row: Any) -> tuple[dict[str, Any], str]:
    tx: dict[str, Any] = {name: float(getattr(row, name)) for name in JSONL_TX_COLUMNS}
    chain, chain_text = _inflow_chain_pair(getattr(row, INFLOW_CHAIN_COLUMN, None))
    tx[INFLOW_CHAIN_COLUMN] = chain
    return tx, chain_text


def _inflow_chain_pair(value: Any) -> tuple[list, str]:
    parsed = _parse_inflow_chain(value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[") or text.startswith("{"):
            return parsed, text
    if not parsed:
        return [], "[]"
    return parsed, json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def _parse_inflow_chain(value: Any) -> list:
    if isinstance(value, np.ndarray):
        value = value.tolist()
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        try:
            if pd.isna(value):
                return []
        except (TypeError, ValueError):
            return []
        value = str(value)
    text = value.strip()
    if not text or text in {"[]", "{}", "nan", "None", '""'}:
        return []
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return []
        if isinstance(parsed, list):
            return parsed
        return []
    return []


def _cell_str(row: Any, name: str, default: str = "") -> str:
    value = getattr(row, name, None)
    try:
        if value is None or pd.isna(value):
            return default
    except (TypeError, ValueError):
        if value is None:
            return default
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "nat", "<na>"}:
        return default
    return text


def _row_to_record(
    row: Any,
    row_index: int,
    velocity_threshold: float,
    window: str,
    *,
    include_gold: bool = True,
    source: str = "AMLNet",
) -> dict[str, Any]:
    payer = _cell_str(row, "payer_account_number")
    payee = _cell_str(row, "payee_account_number")
    customer_id = _cell_str(row, "customer_id")
    entity_id = customer_id or payer or f"row{row_index}"
    tx, _chain_text = _tx_features(row)
    tx["velocity_threshold"] = (
        velocity_threshold if np.isfinite(velocity_threshold) else None
    )
    trigger = {
        "type": str(getattr(row, "type", "")),
        "category": str(getattr(row, "category", "")),
        "amount": round(float(getattr(row, "amount", 0.0)), 3),
    }
    trigger_id = _row_txn_id(row, f"{entity_id}:{row_index}")
    record: dict[str, Any] = {
        "source": source,
        "entity_id": entity_id,
        "trigger_id": trigger_id,
        "customer_id": customer_id,
        "payer_account_number": payer,
        "payee_account_number": payee,
        "nameOrig": _cell_str(row, "nameOrig"),
        "nameDest": _cell_str(row, "nameDest"),
        "nameOrig_source": _cell_str(row, "nameOrig_source"),
        "nameDest_source": _cell_str(row, "nameDest_source"),
        "input": {
            "v": 2,
            "w": window,
            "tx": tx,
            "trigger": {k: v for k, v in trigger.items() if k != "amount"},
            "ask": list(ASK_FIELDS),
        },
    }
    if include_gold:
        record["output"] = {
            "label": _gold_label(row, velocity_threshold),
            "reason": [],
        }
    return record


def label_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(str(r["output"]["label"]) for r in records))
