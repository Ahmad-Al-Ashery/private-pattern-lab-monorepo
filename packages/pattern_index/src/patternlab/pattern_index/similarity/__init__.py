"""Pluggable pair similarity for dedupe: gates wired into a circuit.

    from patternlab.pattern_index.similarity import Cosine, MutualKNN, CrossEncoder, NLI

    Cosine()                                            # baseline
    Cosine(t=0.88) & MutualKNN(k=10)                    # series: both must pass
    Cosine() & (CrossEncoder() | NLI(t=0.6))            # parallel: either may pass
    parse_circuit("cosine & mutual_knn & (cross_encoder | nli)")   # same, from a string
    parse_circuit("all")                                 # preset

Run one with ``run_circuit(circuit, PairContext.build(df, vectors, floor, defaults))``.
``describe_gates()`` lists every gate and its parameters.
"""

from patternlab.pattern_index.similarity.base import (
    PRESETS,
    REGISTRY,
    And,
    CircuitError,
    Gate,
    Node,
    Or,
    describe_gates,
    register,
)
from patternlab.pattern_index.similarity.context import (
    DUP,
    NOT_DUP,
    PairCache,
    PairContext,
    candidate_pairs,
    run_circuit,
)
from patternlab.pattern_index.similarity.gates import (
    DEFAULT_NLI_MODEL,
    DEFAULT_RERANKER_MODEL,
    NLI,
    Cosine,
    CrossEncoder,
    MutualKNN,
)
from patternlab.pattern_index.similarity.group import leiden_groups, medoid
from patternlab.pattern_index.similarity.parse import parse_circuit, parse_list
from patternlab.pattern_index.similarity.relations import (
    PARENT_CHILD,
    SIBLING,
    UNRELATED,
    pair_relation,
    related_mask,
)

__all__ = [
    "DEFAULT_NLI_MODEL",
    "DEFAULT_RERANKER_MODEL",
    "DUP",
    "NLI",
    "NOT_DUP",
    "PARENT_CHILD",
    "PRESETS",
    "REGISTRY",
    "SIBLING",
    "UNRELATED",
    "And",
    "CircuitError",
    "Cosine",
    "CrossEncoder",
    "Gate",
    "MutualKNN",
    "Node",
    "Or",
    "PairCache",
    "PairContext",
    "candidate_pairs",
    "describe_gates",
    "leiden_groups",
    "medoid",
    "pair_relation",
    "parse_circuit",
    "parse_list",
    "register",
    "related_mask",
    "run_circuit",
]
