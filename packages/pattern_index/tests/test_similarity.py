"""Circuit parsing and evaluation, gates, Leiden grouping and medoids (no models needed)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

import numpy as np
import pandas as pd
import pytest
from patternlab.pattern_index import dedupe
from patternlab.pattern_index.similarity import (
    PRESETS,
    REGISTRY,
    And,
    CircuitError,
    Cosine,
    Gate,
    MutualKNN,
    Or,
    PairContext,
    leiden_groups,
    medoid,
    pair_relation,
    parse_circuit,
    run_circuit,
)


def frame(rows: list[tuple[str, str, str]]) -> pd.DataFrame:
    """(source_id, parent_id, text) -> a minimal v3 catalog frame."""
    return pd.DataFrame(
        {
            "uid": [f"v3:{s}" for s, _, _ in rows],
            "source": "v3",
            "source_id": [s for s, _, _ in rows],
            "parent_id": [p for _, p, _ in rows],
            "name": [s for s, _, _ in rows],
            "text": [t for _, _, t in rows],
        }
    )


def unit(*vectors: list[float]) -> np.ndarray:
    v = np.asarray(vectors, dtype=np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def ctx_for(df: pd.DataFrame, vectors: np.ndarray, floor: float = 0.5, **defaults) -> PairContext:
    base = {"threshold": 0.9, "related_threshold": 0.95, "reranker_model": "x", "nli_model": "y"}
    return PairContext.build(df, vectors, floor=floor, defaults={**base, **defaults})


# --------------------------------------------------------------------------- parser


def test_parse_builds_tree_and_round_trips():
    c = parse_circuit("cosine(t=0.85) & mutual_knn(k=7) & (cross_encoder | nli(t=0.6))")
    assert isinstance(c, And)
    assert isinstance(c.children[2], Or)
    assert str(c) == "cosine(t=0.85) & mutual_knn(k=7) & (cross_encoder | nli(t=0.6))"
    assert str(parse_circuit(str(c))) == str(c)


def test_parse_word_operators_positional_args_and_presets():
    assert str(parse_circuit("cosine and (nli or mutual_knn(5))")) == "cosine & (nli | mutual_knn(k=5))"
    assert str(parse_circuit("baseline")) == "cosine"
    assert str(parse_circuit("all")) == PRESETS["all"]


@pytest.mark.parametrize(
    "bad",
    ['__import__("os")', "cosine.t", "cosine(t=1+1)", "foo", "cosine(z=1)", "cosine +", "", "cosine(**{})"],
)
def test_parse_rejects_unsafe_or_unknown(bad):
    with pytest.raises(CircuitError):
        parse_circuit(bad)


def test_python_operators_flatten():
    c = Cosine() & MutualKNN() & Cosine(t=0.5)
    assert isinstance(c, And) and len(c.children) == 3


# --------------------------------------------------------------------------- evaluation


@dataclass(frozen=True)
class Recorder(Gate):
    """Test gate: passes rows in ``ok``; records which rows it had to score."""

    tag: str = "r"
    ok: tuple = ()

    columns: ClassVar[tuple[str, ...]] = ("rec",)
    score_fields: ClassVar[tuple[str, ...]] = ("tag",)
    seen: ClassVar[dict[str, list[int]]] = {}

    def score(self, ctx, rows):
        Recorder.seen.setdefault(self.tag, []).extend(rows.tolist())
        return {"rec": rows.astype(float)}

    def passes(self, ctx, scores, rows):
        return np.isin(rows, self.ok)


Recorder.name = "recorder"


@pytest.fixture()
def four_pairs():
    # 4 nearly identical rows -> 6 candidate pairs
    df = frame([(f"R{k}", "", f"text {k}") for k in range(4)])
    vectors = unit([1, 0.01, 0], [1, 0.02, 0], [1, 0.03, 0], [1, 0.04, 0])
    Recorder.seen = {}
    return ctx_for(df, vectors)


def test_and_only_scores_survivors(four_pairs):
    ctx = four_pairs
    rows = np.arange(len(ctx.pairs))
    first = Recorder(tag="a", ok=(0, 1, 2))
    second = Recorder(tag="b", ok=(1, 2, 3))
    mask = (first & second).evaluate(ctx, rows)
    assert rows[mask].tolist() == [1, 2]
    assert sorted(Recorder.seen["b"]) == [0, 1, 2]  # never saw rows rejected by `a`


def test_or_only_scores_rejects(four_pairs):
    ctx = four_pairs
    rows = np.arange(len(ctx.pairs))
    first = Recorder(tag="a", ok=(0,))
    second = Recorder(tag="b", ok=(3,))
    mask = (first | second).evaluate(ctx, rows)
    assert rows[mask].tolist() == [0, 3]
    assert 0 not in Recorder.seen["b"]


def test_scores_are_memoised_per_score_key(four_pairs):
    ctx = four_pairs
    rows = np.arange(len(ctx.pairs))
    Recorder(tag="a", ok=()).evaluate(ctx, rows)
    Recorder(tag="a", ok=(1,)).evaluate(ctx, rows)  # other threshold, same scores
    assert len(Recorder.seen["a"]) == len(rows)


def test_cosine_holds_related_pairs_to_their_own_threshold():
    df = frame([("P", "", "parent"), ("P-V1", "P", "child"), ("X", "", "other")])
    # all three pairs at cosine ~0.93
    vectors = unit([1, 0, 0], [0.93, 0.3676, 0], [0.93, -0.3676, 0])
    ctx = ctx_for(df, vectors)
    log = run_circuit(parse_circuit("cosine"), ctx).set_index(["uid_a", "uid_b"])
    assert log.loc[("v3:P", "v3:P-V1"), "relation"] == "parent_child"
    assert log.loc[("v3:P", "v3:P-V1"), "decision"] == "not_dup"  # 0.93 < 0.95
    assert log.loc[("v3:P", "v3:X"), "decision"] == "dup"  # 0.93 >= 0.90
    looser = run_circuit(parse_circuit("cosine(t_related=0.9)"), ctx).set_index(["uid_a", "uid_b"])
    assert looser.loc[("v3:P", "v3:P-V1"), "decision"] == "dup"


def test_pair_relation():
    df = frame([("P", "", ""), ("P-V1", "P", ""), ("P-V2", "P", ""), ("Q", "", "")])
    i, j = np.array([0, 1, 0]), np.array([1, 2, 3])
    assert pair_relation(df, i, j).tolist() == ["parent_child", "sibling", ""]


def test_mutual_knn():
    # rows 0 and 1 are each other's nearest; row 2's nearest is 1, but 2 is not in 1's top-1
    df = frame([("A", "", ""), ("B", "", ""), ("C", "", "")])
    vectors = unit([1, 0, 0], [0.99, 0.14, 0], [0.9, 0.43, 0])
    ctx = ctx_for(df, vectors, floor=0.0)
    log = run_circuit(parse_circuit("mutual_knn(k=1)"), ctx).set_index(["uid_a", "uid_b"])
    assert log.loc[("v3:A", "v3:B"), "decision"] == "dup"
    assert log.loc[("v3:B", "v3:C"), "decision"] == "not_dup"
    assert log.loc[("v3:B", "v3:C"), "mutual_knn"] == 2


def test_prd_reworded_texts_are_duplicates():
    """PRD unit test: two texts that differ only in wording are flagged as duplicates."""
    df = frame(
        [
            ("A", "", "Fraudster swaps the victim's SIM and drains the account"),
            ("B", "", "Attacker moves victim's number to a new SIM, then empties the account"),
            ("C", "", "Merchant inflates refunds"),
        ]
    )
    vectors = unit([1, 0.2, 0], [1, 0.25, 0], [0, 0, 1])  # what an embedder gives reworded texts
    log = run_circuit(parse_circuit("baseline"), ctx_for(df, vectors))
    dups = log[log["decision"] == "dup"]
    assert dups[["uid_a", "uid_b"]].values.tolist() == [["v3:A", "v3:B"]]


def test_registry_has_the_four_gates():
    assert {"cosine", "mutual_knn", "cross_encoder", "nli"} <= set(REGISTRY)


# --------------------------------------------------------------------------- grouping


def test_leiden_splits_a_weak_chain_that_components_would_merge():
    # two triangles joined by one weak edge: components = 1 group, Leiden = 2
    i = np.array([0, 0, 1, 3, 3, 4, 2])
    j = np.array([1, 2, 2, 4, 5, 5, 3])
    w = np.array([0.97, 0.96, 0.95, 0.97, 0.96, 0.95, 0.90])
    groups = leiden_groups(i, j, w)
    assert groups == [[0, 1, 2], [3, 4, 5]]


def test_medoid_picks_the_central_row():
    vectors = unit([1, 0.3, 0], [1, 0, 0], [1, -0.3, 0])
    assert medoid([0, 1, 2], vectors) == 1


def test_assign_groups_uses_medoid_as_canonical():
    df = frame([("A", "", ""), ("B", "", ""), ("C", "", ""), ("D", "", "")])
    vectors = unit([1, 0.3, 0], [1, 0, 0], [1, -0.3, 0], [0, 0, 1])
    pairs = pd.DataFrame(
        {"_i": [0, 1, 0], "_j": [1, 2, 2], "cosine": [0.95, 0.95, 0.91], "decision": ["dup"] * 3}
    )
    out = dedupe.assign_groups(df, pairs, vectors)
    assert out["duplicate_of"].tolist() == ["v3:B", None, "v3:B", None]
    assert out["dup_group"].tolist() == ["dg0001", "dg0001", "dg0001", None]
