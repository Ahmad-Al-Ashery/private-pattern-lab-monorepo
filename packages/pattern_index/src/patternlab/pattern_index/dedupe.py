"""Step 4: semantic dedupe. Pairs are judged by a similarity circuit, grouped with Leiden.

    pairs = similarity.run_circuit(circuit, ctx)      # see patternlab.pattern_index.similarity
    catalog = assign_groups(df, pairs, vectors)       # dup_group + duplicate_of (medoid)

v3 parent/child and sibling pairs are no longer skipped: they go through the
same circuit, and the cosine gate holds them to ``related_threshold`` (stricter
by default) instead of ``threshold``. The log's ``relation`` column says which.

This module also holds the hand-labelling helpers: ``sample_pairs`` (score bands,
split into unrelated / related pairs) and ``tune_threshold``.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import numpy as np
import pandas as pd

from patternlab.pattern_index.loaders import (
    EXTENSIVE,
    FRM_FAMILY,
    FRM_RULE,
    GRAPH,
    SCENARIO,
    SEED,
    V3,
)
from patternlab.pattern_index.similarity import DUP, NOT_DUP, UNRELATED, leiden_groups, medoid  # noqa: F401

log = logging.getLogger(__name__)

# Ties between equally central rows of a group go to the first source in this order.
SOURCE_PRIORITY: tuple[str, ...] = (
    V3,
    FRM_FAMILY,
    EXTENSIVE,
    SCENARIO,
    SEED,
    GRAPH,
    FRM_RULE,
)

DEFAULT_THRESHOLD = 0.90
DEFAULT_RELATED_THRESHOLD = 0.95
DEFAULT_CANDIDATE_FLOOR = 0.80
DEFAULT_LEIDEN_RESOLUTION = 1.0
DEFAULT_BANDS: tuple[tuple[float, float], ...] = (
    (0.80, 0.85),
    (0.85, 0.90),
    (0.90, 0.95),
)
# Bands for parent/child and sibling pairs (their threshold sits higher).
DEFAULT_RELATED_BANDS: tuple[tuple[float, float], ...] = (
    (0.90, 0.95),
    (0.95, 0.975),
    (0.975, 1.0001),
)

RELATED = "related"
UNRELATED_GROUP = "unrelated"

_DUP_LABELS = {"dup", "duplicate", "yes", "y", "1", "true", "t", "x"}
_NOT_DUP_LABELS = {"not_dup", "not dup", "notdup", "no", "n", "0", "false", "f"}


# --------------------------------------------------------------------------- groups


def assign_groups(
    df: pd.DataFrame,
    pairs: pd.DataFrame,
    vectors: np.ndarray,
    resolution: float = DEFAULT_LEIDEN_RESOLUTION,
    seed: int = 42,
) -> pd.DataFrame:
    """Add ``dup_group`` and ``duplicate_of`` to a copy of ``df``.

    The ``dup`` pairs form a graph (edge weight = cosine); Leiden splits it into
    groups. The canonical row of a group is its medoid (highest summed cosine to
    the other members; ties by ``SOURCE_PRIORITY``, then rows without a parent,
    then input order). Every other member gets ``duplicate_of = medoid uid``.
    Rows in no group keep both as None.
    """
    out = df.copy()
    n = len(out)
    dups = pairs[pairs["decision"] == DUP]
    groups = leiden_groups(
        dups["_i"].to_numpy(),
        dups["_j"].to_numpy(),
        dups["cosine"].to_numpy(),
        resolution=resolution,
        seed=seed,
    )

    rank = {s: k for k, s in enumerate(SOURCE_PRIORITY)}
    sources = out["source"].to_numpy()
    has_parent = (out["parent_id"].fillna("") != "").to_numpy()
    uids = out["uid"].to_numpy()

    dup_group: list[str | None] = [None] * n
    duplicate_of: list[str | None] = [None] * n
    for g, rows in enumerate(groups, start=1):
        ties = [(rank.get(sources[r], len(rank)), int(has_parent[r]), r) for r in rows]
        canonical = medoid(rows, vectors, ties)
        label = f"dg{g:04d}"
        for r in rows:
            dup_group[r] = label
            if r != canonical:
                duplicate_of[r] = uids[canonical]

    in_dup_pair = len(set(dups["_i"]).union(dups["_j"]))
    out["dup_group"] = pd.Series(dup_group, index=out.index, dtype=object)
    out["duplicate_of"] = pd.Series(duplicate_of, index=out.index, dtype=object)
    log.info(
        "Leiden (resolution %.2f): %d duplicate groups from %d rows in dup pairs; %d rows marked duplicate",
        resolution,
        len(groups),
        in_dup_pair,
        sum(d is not None for d in duplicate_of),
    )
    return out


def dedupe_log(pairs: pd.DataFrame) -> pd.DataFrame:
    """The public log columns (drops the internal row indices)."""
    return pairs.drop(columns=["_i", "_j"], errors="ignore")


# --------------------------------------------------------------------------- threshold tuning


def _edge(x: float) -> str:
    text = f"{min(x, 1.0):.3f}"
    return text[:-1] if text.endswith("0") else text


def _band_label(lo: float, hi: float) -> str:
    return f"{_edge(lo)}-{_edge(hi)}"


def _relation_group(relation: pd.Series) -> pd.Series:
    return np.where(relation.fillna("").astype(str) == UNRELATED, UNRELATED_GROUP, RELATED)


def sample_pairs(
    df: pd.DataFrame,
    pairs: pd.DataFrame,
    bands: Sequence[tuple[float, float]] = DEFAULT_BANDS,
    related_bands: Sequence[tuple[float, float]] = DEFAULT_RELATED_BANDS,
    per_band: int = 30,
    seed: int = 42,
) -> pd.DataFrame:
    """~``per_band`` random pairs per cosine band, with names and texts, for hand labelling.

    Unrelated pairs are sampled over ``bands``; v3 parent/child and sibling pairs
    over ``related_bands``, so each threshold can be tuned on its own.
    """
    by_uid = df.set_index("uid")
    group = _relation_group(pairs["relation"])
    samples = []
    for name, band_set in ((UNRELATED_GROUP, bands), (RELATED, related_bands)):
        pool = pairs[group == name]
        for lo, hi in band_set:
            band = pool[(pool["cosine"] >= lo) & (pool["cosine"] < hi)]
            picked = band.sample(n=min(per_band, len(band)), random_state=seed)
            samples.append(picked.assign(band=_band_label(lo, hi)))
            log.info(
                "%s band %s: %d pairs, sampled %d", name, _band_label(lo, hi), len(band), len(picked)
            )
    out = pd.concat(samples, ignore_index=True) if samples else pairs.head(0).assign(band="")
    for side in ("a", "b"):
        rows = by_uid.loc[out[f"uid_{side}"]]
        out[f"name_{side}"] = rows["name"].to_numpy()
        out[f"text_{side}"] = rows["text"].to_numpy()
    out["score"] = out["cosine"]
    out["relation"] = out["relation"].replace({UNRELATED: UNRELATED_GROUP})
    out["label"] = ""
    return out[
        ["relation", "band", "score", "uid_a", "name_a", "uid_b", "name_b", "label", "text_a", "text_b"]
    ].sort_values(["relation", "band", "score"], ascending=[False, True, False], ignore_index=True)


def parse_label(value: object) -> float:
    text = str(value).strip().lower() if value is not None else ""
    if text in _DUP_LABELS:
        return 1.0
    if text in _NOT_DUP_LABELS:
        return 0.0
    return np.nan


def tune_threshold(
    labels: pd.DataFrame,
    bands: Sequence[tuple[float, float]] = DEFAULT_BANDS,
    min_precision: float = 0.9,
    relation: str = UNRELATED_GROUP,
) -> tuple[pd.DataFrame, float | None]:
    """Share of real duplicates per band from hand labels, and the suggested threshold.

    ``labels`` needs ``score`` and ``label`` columns (dup / not_dup, yes / no,
    1 / 0; blanks are ignored). With a ``relation`` column, only rows of the
    given group are used (``unrelated`` or ``related``); files without it count
    as unrelated. The suggestion is the lowest band edge such that that band and
    every band above it reach ``min_precision``. None means even the top band is
    not clean enough.
    """
    if not {"score", "label"} <= set(labels.columns):
        raise KeyError(f"labels need 'score' and 'label' columns, got {list(labels.columns)}")
    if "relation" in labels.columns:
        rel = labels["relation"].fillna("").astype(str).replace({"": UNRELATED_GROUP})
        rel = rel.where(rel == UNRELATED_GROUP, RELATED)
        labels = labels[rel == relation]
    elif relation != UNRELATED_GROUP:
        labels = labels.head(0)
    is_dup = labels["label"].map(parse_label)
    score = pd.to_numeric(labels["score"], errors="coerce")

    rows = []
    for lo, hi in bands:
        in_band = (score >= lo) & (score < hi) & is_dup.notna()
        n = int(in_band.sum())
        n_dup = int(is_dup[in_band].sum())
        rows.append(
            {
                "band": _band_label(lo, hi),
                "lo": lo,
                "labelled": n,
                "dup": n_dup,
                "not_dup": n - n_dup,
                "dup_rate": round(n_dup / n, 3) if n else np.nan,
            }
        )
    table = pd.DataFrame(rows)

    suggested = None
    for row in table.sort_values("lo", ascending=False).itertuples():
        if row.labelled == 0 or row.dup_rate < min_precision:
            break
        suggested = float(row.lo)
    return table.drop(columns="lo"), suggested
