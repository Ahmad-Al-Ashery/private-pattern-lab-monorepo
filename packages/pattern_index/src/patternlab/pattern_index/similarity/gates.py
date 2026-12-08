"""The built-in gates. Each is a frozen dataclass; its fields are the gate's parameters.

    cosine          embedding cosine (the baseline); related v3 pairs get their own threshold
    mutual_knn      both rows are in each other's k nearest neighbours
    cross_encoder   a cross-encoder / reranker reads both texts together
    nli             bidirectional entailment: A => B and B => A

``None`` parameters come from the run's defaults (config / env), see
``Gate.default_from``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

import numpy as np

from patternlab.pattern_index.similarity.base import Gate, register
from patternlab.pattern_index.similarity.relations import UNRELATED

if TYPE_CHECKING:
    from patternlab.pattern_index.similarity.context import PairContext

log = logging.getLogger(__name__)

DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-base"
DEFAULT_NLI_MODEL = "cross-encoder/nli-deberta-v3-base"


@register("cosine")
@dataclass(frozen=True)
class Cosine(Gate):
    """Embedding cosine >= t (>= t_related for v3 parent/child and sibling pairs)."""

    t: float | None = None
    t_related: float | None = None

    columns: ClassVar[tuple[str, ...]] = ("cosine",)
    default_from: ClassVar[dict[str, str]] = {"t": "threshold", "t_related": "related_threshold"}

    def score(self, ctx: PairContext, rows: np.ndarray) -> dict[str, np.ndarray]:
        return {"cosine": ctx.pairs["cosine"].to_numpy()[rows]}

    def passes(self, ctx: PairContext, scores: dict[str, np.ndarray], rows: np.ndarray) -> np.ndarray:
        related = ctx.pairs["relation"].to_numpy()[rows] != UNRELATED
        cut = np.where(related, self.param(ctx, "t_related"), self.param(ctx, "t"))
        return scores["cosine"] >= cut


def _rank_matrix(sims: np.ndarray) -> np.ndarray:
    """``R[a, b]`` = position of b in a's neighbour list (1 = nearest); self is 0."""
    s = sims.copy()
    np.fill_diagonal(s, np.inf)
    order = np.argsort(-s, axis=1, kind="stable")
    ranks = np.empty_like(order, dtype=np.int32)
    np.put_along_axis(ranks, order, np.arange(s.shape[1], dtype=np.int32)[None, :], axis=1)
    return ranks


@register("mutual_knn")
@dataclass(frozen=True)
class MutualKNN(Gate):
    """Each row is among the other's k nearest neighbours (score = the worse of the two ranks)."""

    k: int = 10

    columns: ClassVar[tuple[str, ...]] = ("mutual_knn",)

    def score(self, ctx: PairContext, rows: np.ndarray) -> dict[str, np.ndarray]:
        ranks = ctx.shared("rank_matrix", lambda: _rank_matrix(ctx.sims))
        i, j = ctx.ij(rows)
        return {"mutual_knn": np.maximum(ranks[i, j], ranks[j, i]).astype(float)}

    def passes(self, ctx: PairContext, scores: dict[str, np.ndarray], rows: np.ndarray) -> np.ndarray:
        return scores["mutual_knn"] <= self.k


def _load_cross_encoder(model: str, device: str | None):
    from sentence_transformers import CrossEncoder as _CrossEncoder  # [rerank] extra

    log.info("Loading cross-encoder %s", model)
    return _CrossEncoder(model, device=device)


def _predict(ctx: PairContext, model_name: str, a: list[str], b: list[str], **kwargs) -> np.ndarray:
    model = ctx.shared(("cross_encoder_model", model_name), lambda: _load_cross_encoder(model_name, ctx.device))
    return np.asarray(
        model.predict(
            list(zip(a, b)),
            batch_size=ctx.batch_size,
            show_progress_bar=len(a) > 256,
            convert_to_numpy=True,
            **kwargs,
        )
    )


@register("cross_encoder")
@dataclass(frozen=True)
class CrossEncoder(Gate):
    """Cross-encoder relevance (mean of A->B and B->A, 0..1) >= t, e.g. bge-reranker or stsb-roberta-large."""

    model: str | None = None
    t: float = 0.5

    columns: ClassVar[tuple[str, ...]] = ("cross_encoder",)
    score_fields: ClassVar[tuple[str, ...]] = ("model",)
    default_from: ClassVar[dict[str, str]] = {"model": "reranker_model"}

    def score(self, ctx: PairContext, rows: np.ndarray) -> dict[str, np.ndarray]:
        model = self.param(ctx, "model")
        i, j = ctx.ij(rows)

        def compute(a: list[str], b: list[str]) -> np.ndarray:
            return _predict(ctx, model, a, b).reshape(len(a))

        ab = ctx.directional_scores("cross_encoder", model, i, j, compute)
        ba = ctx.directional_scores("cross_encoder", model, j, i, compute)
        return {"cross_encoder": (ab + ba) / 2}

    def passes(self, ctx: PairContext, scores: dict[str, np.ndarray], rows: np.ndarray) -> np.ndarray:
        return scores["cross_encoder"] >= self.t


def _entailment_index(model) -> int:
    for owner in (model, getattr(model, "model", None)):
        config = getattr(owner, "config", None)
        id2label = getattr(config, "id2label", None)
        if id2label:
            for idx, label in id2label.items():
                if "entail" in str(label).lower():
                    return int(idx)
    raise ValueError("NLI model has no 'entailment' label in its config")


@register("nli")
@dataclass(frozen=True)
class NLI(Gate):
    """Bidirectional NLI: P(A entails B) >= t and P(B entails A) >= t."""

    model: str | None = None
    t: float = 0.5

    columns: ClassVar[tuple[str, ...]] = ("nli_ab", "nli_ba")
    score_fields: ClassVar[tuple[str, ...]] = ("model",)
    default_from: ClassVar[dict[str, str]] = {"model": "nli_model"}

    def score(self, ctx: PairContext, rows: np.ndarray) -> dict[str, np.ndarray]:
        model_name = self.param(ctx, "model")
        i, j = ctx.ij(rows)

        def compute(premise: list[str], hypothesis: list[str]) -> np.ndarray:
            model = ctx.shared(
                ("cross_encoder_model", model_name),
                lambda: _load_cross_encoder(model_name, ctx.device),
            )
            probs = _predict(ctx, model_name, premise, hypothesis, apply_softmax=True)
            return probs[:, _entailment_index(model)]

        return {
            "nli_ab": ctx.directional_scores("nli_entailment", model_name, i, j, compute),
            "nli_ba": ctx.directional_scores("nli_entailment", model_name, j, i, compute),
        }

    def passes(self, ctx: PairContext, scores: dict[str, np.ndarray], rows: np.ndarray) -> np.ndarray:
        return np.minimum(scores["nli_ab"], scores["nli_ba"]) >= self.t
