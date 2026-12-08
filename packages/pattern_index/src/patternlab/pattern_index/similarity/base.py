"""Gates and the ``&`` / ``|`` circuit they form.

A *gate* is one way of judging whether a candidate pair is a duplicate. Gates
compose like a circuit:

    a & b       series:   the pair must pass a AND b  (b only scores a's survivors)
    a | b       parallel: the pair must pass a OR b   (b only scores a's rejects)

so ``Cosine() & MutualKNN(k=10) & (CrossEncoder() | NLI())`` is a circuit, and so
is ``Cosine()`` alone. Expensive gates placed late in a series only see the few
pairs that are still alive.

A leaf gate does two things:

    score(ctx, rows)          raw scores for candidate rows -> {column: values}
    passes(ctx, scores, rows) bool mask from those scores (thresholds live here)

Scores depend only on ``score_key()`` (e.g. the model), not on the thresholds, so
two circuits that use ``cross_encoder(t=0.5)`` and ``cross_encoder(t=0.8)`` share
one set of scores.

Register a new gate with ``@register("name")`` on a frozen dataclass subclass of
``Gate``; the parser, ``--list-gates`` and the dedupe log pick it up from there.
"""

from __future__ import annotations

import dataclasses
from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, ClassVar

import numpy as np

if TYPE_CHECKING:
    from patternlab.pattern_index.similarity.context import PairContext

REGISTRY: dict[str, type[Gate]] = {}

# Named circuits usable anywhere a gate name is (CLI, env, compare).
PRESETS: dict[str, str] = {
    "baseline": "cosine",
    "all": "cosine & mutual_knn & cross_encoder & nli",
}


class CircuitError(ValueError):
    """A circuit string that cannot be parsed or a gate with bad parameters."""


def register(name: str):
    """Class decorator: make a ``Gate`` subclass available as ``name`` in circuits."""

    def wrap(cls: type[Gate]) -> type[Gate]:
        if name in REGISTRY or name in PRESETS:
            raise ValueError(f"gate name {name!r} is already taken")
        cls.name = name
        REGISTRY[name] = cls
        return cls

    return wrap


class Node(ABC):
    """Anything in a circuit: a leaf gate or an And / Or of nodes."""

    @abstractmethod
    def evaluate(self, ctx: PairContext, rows: np.ndarray) -> np.ndarray:
        """Bool mask over ``rows`` (indices into ``ctx.pairs``): which pass."""

    @abstractmethod
    def leaves(self) -> Iterator[Gate]:
        """Every leaf gate, left to right."""

    def __and__(self, other: Node) -> And:
        return And(*_flatten(self, And), *_flatten(other, And))

    def __or__(self, other: Node) -> Or:
        return Or(*_flatten(self, Or), *_flatten(other, Or))


def _flatten(node: Node, kind: type) -> tuple[Node, ...]:
    return node.children if isinstance(node, kind) else (node,)


class And(Node):
    """Series: a pair passes only if it passes every child, left to right."""

    def __init__(self, *children: Node) -> None:
        self.children = children

    def evaluate(self, ctx: PairContext, rows: np.ndarray) -> np.ndarray:
        alive = rows
        for child in self.children:
            if alive.size == 0:
                break
            alive = alive[child.evaluate(ctx, alive)]
        return np.isin(rows, alive)

    def leaves(self) -> Iterator[Gate]:
        for child in self.children:
            yield from child.leaves()

    def __str__(self) -> str:
        return " & ".join(f"({c})" if isinstance(c, Or) else str(c) for c in self.children)

    def __repr__(self) -> str:
        return f"And({', '.join(map(repr, self.children))})"


class Or(Node):
    """Parallel: a pair passes if it passes any child; later children only see the rejects."""

    def __init__(self, *children: Node) -> None:
        self.children = children

    def evaluate(self, ctx: PairContext, rows: np.ndarray) -> np.ndarray:
        remaining = rows
        passed: list[np.ndarray] = []
        for child in self.children:
            if remaining.size == 0:
                break
            mask = child.evaluate(ctx, remaining)
            passed.append(remaining[mask])
            remaining = remaining[~mask]
        return np.isin(rows, np.concatenate(passed)) if passed else np.zeros(rows.size, bool)

    def leaves(self) -> Iterator[Gate]:
        for child in self.children:
            yield from child.leaves()

    def __str__(self) -> str:
        return " | ".join(f"({c})" if isinstance(c, And) else str(c) for c in self.children)

    def __repr__(self) -> str:
        return f"Or({', '.join(map(repr, self.children))})"


class Gate(Node):
    """A leaf gate. Subclasses are frozen dataclasses whose fields are the parameters.

    A field left as ``None`` takes its value from the run's defaults
    (``ctx.defaults``, i.e. the config / env), see ``param``.
    """

    name: ClassVar[str] = ""
    columns: ClassVar[tuple[str, ...]] = ()
    # Fields that change the scores (the rest are thresholds used by ``passes``).
    score_fields: ClassVar[tuple[str, ...]] = ()
    # field -> key in ctx.defaults used when the field is None
    default_from: ClassVar[dict[str, str]] = {}

    @abstractmethod
    def score(self, ctx: PairContext, rows: np.ndarray) -> dict[str, np.ndarray]:
        """Raw scores for ``rows``: one array per name in ``columns``."""

    @abstractmethod
    def passes(
        self, ctx: PairContext, scores: dict[str, np.ndarray], rows: np.ndarray
    ) -> np.ndarray:
        """Bool mask over ``rows`` given their scores."""

    # ------------------------------------------------------------------ helpers

    def param(self, ctx: PairContext, field: str) -> Any:
        value = getattr(self, field)
        if value is None and field in self.default_from:
            value = ctx.defaults[self.default_from[field]]
        if value is None:
            raise CircuitError(f"{self.name}: parameter {field!r} has no value")
        return value

    def score_key(self, ctx: PairContext) -> tuple:
        return (self.name, *(self.param(ctx, f) for f in self.score_fields))

    def evaluate(self, ctx: PairContext, rows: np.ndarray) -> np.ndarray:
        scores = ctx.scores_for(self, rows)
        return np.asarray(self.passes(ctx, scores, rows), dtype=bool)

    def leaves(self) -> Iterator[Gate]:
        yield self

    def __str__(self) -> str:
        given = [
            f"{f.name}={getattr(self, f.name)!r}"
            for f in dataclasses.fields(self)  # type: ignore[arg-type]
            if getattr(self, f.name) != f.default
        ]
        return f"{self.name}({', '.join(given)})" if given else self.name


def describe_gates() -> str:
    """Human-readable list of every registered gate, its parameters and the presets."""
    lines = ["Gates (combine with & for series, | for parallel, parentheses to group):", ""]
    for name, cls in REGISTRY.items():
        params = ", ".join(
            f"{f.name}={'<' + cls.default_from[f.name] + '>' if f.default is None and f.name in cls.default_from else repr(f.default)}"
            for f in dataclasses.fields(cls)  # type: ignore[arg-type]
        )
        doc = (cls.__doc__ or "").strip().splitlines()[0]
        lines.append(f"  {name}({params})")
        lines.append(f"      {doc}")
    lines += ["", "Presets:"]
    lines += [f"  {k:<9} = {v}" for k, v in PRESETS.items()]
    lines += [
        "",
        "<name> means: taken from the config / env (e.g. DEDUPE_THRESHOLD).",
        'Example: --dedupe "cosine(t=0.85) & mutual_knn(k=10) & (cross_encoder | nli)"',
    ]
    return "\n".join(lines)
