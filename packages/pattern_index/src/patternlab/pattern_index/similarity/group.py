"""Duplicate groups with Leiden, and the medoid of each group as its canonical row.

Connected components put every row linked by *any* chain of duplicate pairs
into one group, so A~B, B~C, C~D makes {A, B, C, D} even when A and D have
nothing in common. Leiden finds densely linked communities in the duplicate
graph instead (edge weight = cosine), so weak chains are split.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import numpy as np

log = logging.getLogger(__name__)


def leiden_groups(
    edges_i: np.ndarray,
    edges_j: np.ndarray,
    weights: np.ndarray,
    resolution: float = 1.0,
    seed: int = 42,
) -> list[list[int]]:
    """Communities (size >= 2) of the graph given by the edges, as lists of row indices.

    Only rows that appear in an edge are in the graph. Communities of one row are
    dropped: that row is unique after all.
    """
    if len(edges_i) == 0:
        return []
    import igraph as ig
    import leidenalg

    nodes = np.unique(np.concatenate([edges_i, edges_j]))
    pos = {int(n): k for k, n in enumerate(nodes)}
    graph = ig.Graph(
        n=len(nodes),
        edges=[(pos[int(a)], pos[int(b)]) for a, b in zip(edges_i, edges_j)],
        directed=False,
    )
    graph.es["weight"] = [float(w) for w in weights]
    partition = leidenalg.find_partition(
        graph,
        leidenalg.RBConfigurationVertexPartition,
        weights="weight",
        resolution_parameter=resolution,
        seed=seed,
    )
    groups = [sorted(int(nodes[v]) for v in community) for community in partition]
    return sorted((g for g in groups if len(g) >= 2), key=min)


def medoid(rows: Sequence[int], vectors: np.ndarray, tie_break: Sequence[tuple] | None = None) -> int:
    """The row with the highest summed cosine to the other rows of its group.

    ``tie_break[k]`` (smaller wins) settles exact ties, e.g. source priority.
    """
    rows = list(rows)
    v = vectors[rows]
    total = (v @ v.T).sum(axis=1)
    keys = tie_break or [(r,) for r in rows]
    best = max(range(len(rows)), key=lambda k: (round(float(total[k]), 6), tuple(-x for x in keys[k])))
    return rows[best]
