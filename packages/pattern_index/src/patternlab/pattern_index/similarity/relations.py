"""v3 family ties between rows: parent/child and siblings (same ``Parent ID``).

Related rows are *not* excluded from dedupe any more; the cosine gate judges them
against their own (stricter) threshold. Categorize uses ``related_mask`` to keep
a row's relatives out of its own leave-one-out kNN vote.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from patternlab.pattern_index.loaders import V3

PARENT_CHILD = "parent_child"
SIBLING = "sibling"
UNRELATED = ""


def _id_codes(df: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """(source_id code, parent_id code) per row, from one shared vocabulary; '' -> -1.

    Only v3 rows carry a parent, and ids are compared within v3 only.
    """
    is_v3 = (df["source"] == V3).to_numpy()
    sid = df["source_id"].fillna("").astype(str).to_numpy()
    parent = df["parent_id"].fillna("").astype(str).to_numpy()
    vocab = {v: k for k, v in enumerate(pd.unique(np.concatenate([sid, parent])))}
    sid_code = np.array([vocab[s] if s else -1 for s in sid])
    parent_code = np.array([vocab[p] if p else -1 for p in parent])
    sid_code[~is_v3] = -2  # never equals any v3 code
    parent_code[~is_v3] = -1
    return sid_code, parent_code


def pair_relation(df: pd.DataFrame, i: np.ndarray, j: np.ndarray) -> np.ndarray:
    """``parent_child`` / ``sibling`` / ``''`` for each pair (i[k], j[k])."""
    sid, parent = _id_codes(df)
    pc = ((parent[i] == sid[j]) & (parent[i] >= 0)) | ((parent[j] == sid[i]) & (parent[j] >= 0))
    sib = (parent[i] >= 0) & (parent[i] == parent[j])
    return np.where(pc, PARENT_CHILD, np.where(sib, SIBLING, UNRELATED)).astype(object)


def related_mask(df: pd.DataFrame, rows: np.ndarray, cols: np.ndarray) -> np.ndarray:
    """``len(rows) x len(cols)`` bool: row is the col itself, its parent, child or sibling."""
    sid, parent = _id_codes(df)
    r_sid, r_par = sid[rows][:, None], parent[rows][:, None]
    c_sid, c_par = sid[cols][None, :], parent[cols][None, :]
    same = rows[:, None] == cols[None, :]
    pc = ((r_par == c_sid) & (r_par >= 0)) | ((c_par == r_sid) & (c_par >= 0))
    sib = (r_par >= 0) & (r_par == c_par)
    return same | pc | sib
