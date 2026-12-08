"""Step 5: place every row into a v3 ``Category`` (108 values) by a kNN vote.

Reference rows are the v3 rows with a ``category_label``. *Every* row is voted
on by its top-k reference neighbours:

- v3 rows: leave-one-out. The row itself is never a voter, and with
  ``exclude_related`` neither are its parent, children, siblings or rows in its
  duplicate group (they share its label almost by construction, so letting them
  vote would inflate both accuracy and confidence). The row keeps its own label
  as ``category``; the vote is a check on it.
- Other rows: all references vote; the winner becomes ``category`` when
  confident enough.

``confidence = vote share x mean similarity of the winning voters``.

A row goes to the review queue when its confidence is under ``min_confidence``
or, for v3 rows, when the vote disagrees with its own label (``review_reason``).
"""

from __future__ import annotations

import logging
from collections import defaultdict

import numpy as np
import pandas as pd

from patternlab.pattern_index.loaders import V3
from patternlab.pattern_index.similarity import related_mask

log = logging.getLogger(__name__)

NEEDS_REVIEW = "needs_review"
LOW_CONFIDENCE = "low_confidence"
DISAGREES = "disagrees_with_label"
DEFAULT_K = 5
DEFAULT_MIN_CONFIDENCE = 0.6
LABEL_COLUMN = "category_label"

V3_LABEL = "v3_label"
KNN = "knn"


def _blocked_voters(df: pd.DataFrame, ref_idx: np.ndarray, exclude_related: bool) -> np.ndarray:
    """``n x len(ref_idx)`` bool: reference may not vote for this row."""
    rows = np.arange(len(df))
    if not exclude_related:
        return rows[:, None] == ref_idx[None, :]
    blocked = related_mask(df, rows, ref_idx)
    if "dup_group" in df.columns:
        codes, _ = pd.factorize(df["dup_group"], use_na_sentinel=True)
        g_rows, g_refs = codes[:, None], codes[ref_idx][None, :]
        blocked |= (g_rows >= 0) & (g_rows == g_refs)
    return blocked


def draft_categories(
    df: pd.DataFrame,
    vectors: np.ndarray,
    k: int = DEFAULT_K,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    exclude_related: bool = True,
    label_column: str = LABEL_COLUMN,
) -> pd.DataFrame:
    """Return a copy of ``df`` with the placement columns added.

    ``category``            v3: its own label; others: kNN winner, or ``needs_review``
    ``suggested_category``  kNN winner (for every row)
    ``category_confidence`` kNN confidence (for every row)
    ``placed_by``           ``v3_label`` or ``knn``
    ``agrees``              v3 rows: kNN winner == own label; others: null
    ``review_reason``       '' / ``low_confidence`` / ``disagrees_with_label`` (``;``-joined)
    ``neighbours``          the voters as ``uid=similarity(category)``
    """
    out = df.reset_index(drop=True).copy()
    n = len(out)
    label = out[label_column].fillna("").astype(str).to_numpy()
    is_ref = (out["source"] == V3).to_numpy() & (label != "")
    ref_idx = np.flatnonzero(is_ref)
    if ref_idx.size == 0:
        raise ValueError(f"no v3 rows with a {label_column!r}; cannot place categories")

    sims = vectors @ vectors[ref_idx].T
    sims = np.where(_blocked_voters(out, ref_idx, exclude_related), -np.inf, sims)
    k_eff = min(k, ref_idx.size)
    top = np.argpartition(-sims, k_eff - 1, axis=1)[:, :k_eff]
    ref_uids = out["uid"].to_numpy()[ref_idx]
    ref_label = label[ref_idx]

    suggested = np.array([""] * n, dtype=object)
    confidence = np.zeros(n, dtype=float)
    neighbours = np.array([""] * n, dtype=object)
    for row in range(n):
        cols = top[row][np.argsort(-sims[row, top[row]])]
        cols = cols[np.isfinite(sims[row, cols])]
        if cols.size == 0:
            continue
        votes: dict[str, list[float]] = defaultdict(list)
        for c in cols:
            votes[ref_label[c]].append(float(sims[row, c]))
        winner, winner_sims = max(votes.items(), key=lambda kv: (len(kv[1]), sum(kv[1])))
        suggested[row] = winner
        confidence[row] = round((len(winner_sims) / k_eff) * float(np.mean(winner_sims)), 4)
        neighbours[row] = "; ".join(f"{ref_uids[c]}={sims[row, c]:.3f}({ref_label[c]})" for c in cols)

    low = confidence < min_confidence
    disagrees = is_ref & (suggested != label)
    reason = np.array(
        [
            ";".join(r for r, on in ((LOW_CONFIDENCE, lo), (DISAGREES, dis)) if on)
            for lo, dis in zip(low, disagrees)
        ],
        dtype=object,
    )
    category = np.where(is_ref, label, np.where(low, NEEDS_REVIEW, suggested)).astype(object)

    out["category"] = category
    out["category_confidence"] = confidence
    out["suggested_category"] = suggested
    out["placed_by"] = np.where(is_ref, V3_LABEL, KNN).astype(object)
    out["agrees"] = pd.array(
        [bool(s == lab) if ref else None for s, lab, ref in zip(suggested, label, is_ref)],
        dtype="boolean",
    )
    out["review_reason"] = reason
    out["neighbours"] = neighbours

    log.info(
        "Categories (k=%d, cut %.2f, exclude_related=%s): %d v3 rows checked, leave-one-out "
        "agreement %.1f%%; %d other rows placed; %d rows to review",
        k,
        min_confidence,
        exclude_related,
        int(is_ref.sum()),
        100 * float(np.mean(~disagrees[is_ref])) if is_ref.any() else 0.0,
        int((~is_ref).sum()),
        int((reason != "").sum()),
    )
    return out


def review_queue(df: pd.DataFrame) -> pd.DataFrame:
    """Rows with a ``review_reason``, lowest confidence first."""
    cols = [
        "uid",
        "source",
        "name",
        "orig_category",
        "category_label",
        "suggested_category",
        "category_confidence",
        "review_reason",
        "duplicate_of",
        "neighbours",
        "text",
    ]
    queue = df.loc[df["review_reason"] != "", [c for c in cols if c in df.columns]]
    return queue.sort_values("category_confidence", kind="stable").reset_index(drop=True)


def category_report(df: pd.DataFrame) -> pd.DataFrame:
    """Per v3 category: size, leave-one-out agreement, mean confidence, share auto-placed."""
    ref = df[df["placed_by"] == V3_LABEL]
    if ref.empty:
        return pd.DataFrame(
            columns=["family", "category", "patterns", "agreement", "mean_confidence", "auto_placed"]
        )
    report = (
        ref.assign(
            _agree=ref["agrees"].astype(float),
            _auto=(ref["review_reason"] == "").astype(float),
        )
        .groupby(["family", "category_label"], sort=True)
        .agg(
            patterns=("uid", "size"),
            agreement=("_agree", "mean"),
            mean_confidence=("category_confidence", "mean"),
            auto_placed=("_auto", "mean"),
        )
        .reset_index()
        .rename(columns={"category_label": "category"})
    )
    return report.round({"agreement": 3, "mean_confidence": 3, "auto_placed": 3})
