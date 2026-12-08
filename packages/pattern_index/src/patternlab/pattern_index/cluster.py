"""Unlabeled clustering of every pattern text, as a second view next to the v3 categories.

Clusterers see the vectors only: no family, category, parent or source is used.
Pick any of them, like the dedupe gates:

    run_clusterers(df, vectors, "all")
    run_clusterers(df, vectors, "umap_hdbscan(min_cluster_size=8), agglomerative")

Each adds a ``cluster_<name>`` column (``-1`` = noise / unclustered). The report
compares each result with the v3 Category and Family *afterwards* (ARI / NMI),
only as a diagnostic.

Register a new one with ``@register_clusterer("name")`` on a function
``(vectors, **params) -> labels``.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable

import numpy as np
import pandas as pd

from patternlab.pattern_index.similarity.base import CircuitError
from patternlab.pattern_index.similarity.parse import parse_list

log = logging.getLogger(__name__)

Clusterer = Callable[..., np.ndarray]
CLUSTERERS: dict[str, Clusterer] = {}
NONE = "none"
ALL = "all"


def register_clusterer(name: str) -> Callable[[Clusterer], Clusterer]:
    def wrap(fn: Clusterer) -> Clusterer:
        CLUSTERERS[name] = fn
        return fn

    return wrap


@register_clusterer("umap_hdbscan")
def umap_hdbscan(
    vectors: np.ndarray,
    n_components: int = 10,
    n_neighbors: int = 15,
    min_cluster_size: int = 5,
    min_samples: int | None = None,
    seed: int = 42,
) -> np.ndarray:
    """UMAP (cosine) down to ~10 dims, then HDBSCAN; noise = -1."""
    import umap  # [cluster] extra
    from sklearn.cluster import HDBSCAN

    reduced = umap.UMAP(
        n_components=n_components,
        n_neighbors=n_neighbors,
        min_dist=0.0,
        metric="cosine",
        random_state=seed,
    ).fit_transform(vectors)
    return HDBSCAN(min_cluster_size=min_cluster_size, min_samples=min_samples, copy=True).fit_predict(reduced)


@register_clusterer("agglomerative")
def agglomerative(vectors: np.ndarray, distance_threshold: float = 0.25) -> np.ndarray:
    """Agglomerative clustering, average linkage, cut at a cosine distance threshold."""
    from sklearn.cluster import AgglomerativeClustering  # [cluster] extra

    return AgglomerativeClustering(
        n_clusters=None,
        metric="cosine",
        linkage="average",
        distance_threshold=distance_threshold,
    ).fit_predict(vectors)


def parse_clusterers(spec: str | None) -> list[tuple[str, dict]]:
    """``"none"`` / ``"all"`` / ``"a, b(x=1)"`` -> [(name, params)]."""
    spec = (spec or NONE).strip()
    if spec.lower() == NONE:
        return []
    if spec.lower() == ALL:
        return [(name, {}) for name in CLUSTERERS]
    out = []
    for name, args, kwargs in parse_list(spec, "clusterers"):
        if name not in CLUSTERERS:
            raise CircuitError(f"unknown clusterer {name!r}; known: {sorted(CLUSTERERS)}, all, none")
        if args:
            raise CircuitError(f"{name}: use keyword arguments, e.g. {name}(param=value)")
        allowed = list(inspect.signature(CLUSTERERS[name]).parameters)[1:]
        bad = sorted(set(kwargs) - set(allowed))
        if bad:
            raise CircuitError(f"{name} has no parameter(s) {bad}; parameters: {allowed}")
        out.append((name, kwargs))
    return out


def describe_clusterers() -> str:
    lines = ["Clusterers (comma-separated, or all / none):", ""]
    for name, fn in CLUSTERERS.items():
        params = list(inspect.signature(fn).parameters.values())[1:]
        sig = ", ".join(f"{p.name}={p.default!r}" for p in params)
        lines.append(f"  {name}({sig})")
        lines.append(f"      {(fn.__doc__ or '').strip().splitlines()[0]}")
    return "\n".join(lines)


def _against(labels: np.ndarray, truth: pd.Series) -> tuple[float, float]:
    from sklearn.metrics import adjusted_rand_score, normalized_mutual_info_score

    mask = truth.fillna("").astype(str).to_numpy() != ""
    if mask.sum() < 2:
        return float("nan"), float("nan")
    t = truth.to_numpy()[mask]
    return (
        round(float(adjusted_rand_score(t, labels[mask])), 4),
        round(float(normalized_mutual_info_score(t, labels[mask])), 4),
    )


def run_clusterers(
    df: pd.DataFrame, vectors: np.ndarray, spec: str | None
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Add ``cluster_<name>`` columns to a copy of ``df``; return it and the report."""
    out = df.copy()
    rows = []
    for name, params in parse_clusterers(spec):
        log.info("Clustering with %s %s", name, params or "")
        labels = np.asarray(CLUSTERERS[name](vectors, **params), dtype=np.int64)
        column = f"cluster_{name}"
        out[column] = labels
        clustered = labels[labels >= 0]
        sizes = np.bincount(clustered) if clustered.size else np.zeros(0, int)
        sizes = sizes[sizes > 0]
        ari_cat, nmi_cat = _against(labels, out.get("category_label", pd.Series(dtype=str)))
        ari_fam, nmi_fam = _against(labels, out.get("family", pd.Series(dtype=str)))
        rows.append(
            {
                "clusterer": name,
                "params": ", ".join(f"{k}={v!r}" for k, v in params.items()),
                "column": column,
                "clusters": int(sizes.size),
                "noise_share": round(float((labels < 0).mean()), 4),
                "singletons": int((sizes == 1).sum()),
                "largest": int(sizes.max()) if sizes.size else 0,
                "median_size": float(np.median(sizes)) if sizes.size else 0.0,
                "ari_vs_category": ari_cat,
                "nmi_vs_category": nmi_cat,
                "ari_vs_family": ari_fam,
                "nmi_vs_family": nmi_fam,
            }
        )
        log.info("%s: %d clusters, noise %.1f%%", name, sizes.size, 100 * (labels < 0).mean())
    return out, pd.DataFrame(rows)
