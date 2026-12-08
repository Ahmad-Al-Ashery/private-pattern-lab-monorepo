"""Category placement (leave-one-out kNN, review queue) and unlabeled clustering."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from patternlab.pattern_index import categorize, cluster
from patternlab.pattern_index.similarity import CircuitError


def catalog(rows: list[tuple[str, str, str, str]]) -> pd.DataFrame:
    """(source, source_id, parent_id, category_label)."""
    return pd.DataFrame(
        {
            "uid": [f"{src}:{sid}" for src, sid, _, _ in rows],
            "source": [src for src, _, _, _ in rows],
            "source_id": [sid for _, sid, _, _ in rows],
            "parent_id": [p for _, _, p, _ in rows],
            "name": [sid for _, sid, _, _ in rows],
            "text": [sid for _, sid, _, _ in rows],
            "orig_category": "",
            "family": ["F" if lab else "" for _, _, _, lab in rows],
            "category_label": [lab for _, _, _, lab in rows],
        }
    )


def unit(*vectors: list[float]) -> np.ndarray:
    v = np.asarray(vectors, dtype=float)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def test_every_row_gets_a_real_confidence_and_v3_keeps_its_label():
    df = catalog(
        [
            ("v3", "A1", "", "cat_a"),
            ("v3", "A2", "", "cat_a"),
            ("v3", "A3", "", "cat_a"),
            ("v3", "B1", "", "cat_b"),
            ("v3", "B2", "", "cat_b"),
            ("v3", "B3", "", "cat_b"),
        ]
    )
    vectors = unit([1, 0.0], [1, 0.05], [1, 0.1], [0, 1], [0.05, 1], [0.1, 1])
    out = categorize.draft_categories(df, vectors, k=2, min_confidence=0.6)
    assert out["category"].tolist() == df["category_label"].tolist()
    assert out["suggested_category"].tolist() == df["category_label"].tolist()
    assert out["agrees"].all()
    assert (out["category_confidence"] < 1.0).all() and (out["category_confidence"] > 0.9).all()
    assert (out["review_reason"] == "").all()


def test_leave_one_out_excludes_self_and_relatives():
    # A-V1's only close neighbours are itself and its parent A / sibling A-V2, which may not vote.
    df = catalog(
        [
            ("v3", "A", "", "cat_a"),
            ("v3", "A-V1", "A", "cat_a"),
            ("v3", "A-V2", "A", "cat_a"),
            ("v3", "B", "", "cat_b"),
        ]
    )
    vectors = unit([1, 0.0], [1, 0.01], [1, 0.02], [0.6, 0.8])
    out = categorize.draft_categories(df, vectors, k=1, min_confidence=0.9)
    row = out.set_index("uid").loc["v3:A-V1"]
    assert row["suggested_category"] == "cat_b"  # relatives excluded -> B is nearest
    assert not row["agrees"]
    assert "disagrees_with_label" in row["review_reason"]
    assert row["category"] == "cat_a"  # the label itself is kept
    included = categorize.draft_categories(df, vectors, k=1, exclude_related=False)
    assert included.set_index("uid").loc["v3:A-V1", "suggested_category"] == "cat_a"


def test_prd_pattern_with_no_close_category_goes_to_review():
    """PRD unit test: no close category -> review queue, not the nearest category."""
    df = catalog(
        [
            ("v3", "A1", "", "cat_a"),
            ("v3", "A2", "", "cat_a"),
            ("seed", "S1", "", ""),
        ]
    )
    vectors = unit([1, 0, 0], [1, 0.05, 0], [0.1, 0, 1])  # S1 is far from everything
    out = categorize.draft_categories(df, vectors, k=2, min_confidence=0.6)
    s1 = out.set_index("uid").loc["seed:S1"]
    assert s1["category"] == categorize.NEEDS_REVIEW
    assert s1["suggested_category"] == "cat_a"
    assert s1["review_reason"] == categorize.LOW_CONFIDENCE
    queue = categorize.review_queue(out)
    assert "seed:S1" in queue["uid"].tolist()


def test_category_report():
    df = catalog([("v3", "A1", "", "cat_a"), ("v3", "A2", "", "cat_a"), ("v3", "B1", "", "cat_b")])
    out = categorize.draft_categories(df, unit([1, 0], [1, 0.1], [0, 1]), k=1)
    report = categorize.category_report(out)
    assert set(report["category"]) == {"cat_a", "cat_b"}
    assert report.set_index("category").loc["cat_a", "agreement"] == 1.0


def test_parse_clusterers():
    assert cluster.parse_clusterers("none") == []
    assert [n for n, _ in cluster.parse_clusterers("all")] == list(cluster.CLUSTERERS)
    assert cluster.parse_clusterers("agglomerative(distance_threshold=0.3)") == [
        ("agglomerative", {"distance_threshold": 0.3})
    ]
    with pytest.raises(CircuitError):
        cluster.parse_clusterers("kmeans")
    with pytest.raises(CircuitError):
        cluster.parse_clusterers("agglomerative(foo=1)")


def test_agglomerative_finds_the_two_blobs_and_ignores_labels():
    rng = np.random.default_rng(0)
    a = unit(*(np.array([1.0, 0, 0]) + 0.02 * rng.standard_normal(3) for _ in range(10)))
    b = unit(*(np.array([0, 1.0, 0]) + 0.02 * rng.standard_normal(3) for _ in range(10)))
    vectors = np.vstack([a, b])
    df = catalog([("v3", f"R{k}", "", "same_label") for k in range(20)])
    out, report = cluster.run_clusterers(df, vectors, "agglomerative")
    labels = out["cluster_agglomerative"].to_numpy()
    assert len(set(labels[:10])) == 1 and len(set(labels[10:])) == 1 and labels[0] != labels[10]
    assert report.loc[0, "clusters"] == 2
