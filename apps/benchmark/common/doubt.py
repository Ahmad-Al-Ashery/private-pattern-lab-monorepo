"""Doubt gate + isomorphism re-scoring (stage 2).

Stage 1 (GNN) scores everything. Only items whose score crosses the doubt
threshold ``tau`` go through the isomorphism layer, so the topology check is
not run for every account / transaction.

``tau`` is chosen on validation: the highest score that still keeps
``gate_recall`` of validation positives, but never gating more than
``max_gate_frac`` of the (weighted) population.

Stage 2 has two parts, kept apart so a small validation set cannot overfit it:
  topology scorer  logistic regression on isomorphism features ONLY, fitted on
                   gated *training* items (many more positives than validation)
  blend weight     one scalar lambda, picked on gated validation items:
                     z = logit(gnn_score) + lambda * topology_logit
                   lambda = 0 keeps the GNN ranking unchanged.
Final score:
  gated      -> tau + (1 - tau) * sigmoid(z)   (re-ranked inside the doubt band)
  not gated  -> unchanged GNN score (always < tau)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .config import IsoConfig
from .isomorphism import FEATURE_NAMES

log = logging.getLogger("doubt")

LAMBDAS = (0.0, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0)
_COUNT_FEATURES = [
    i for i, f in enumerate(FEATURE_NAMES) if f.startswith(("iso_match_", "iso_local_", "iso_seed_", "iso_subgraphs"))
]


def choose_tau(score: np.ndarray, y: np.ndarray, weight: np.ndarray | None, cfg: IsoConfig) -> float:
    w = np.ones(len(y)) if weight is None else weight
    pos = np.sort(score[y == 1])
    tau_recall = float(pos[int(np.floor((1 - cfg.gate_recall) * len(pos)))]) if len(pos) else 1.0
    order = np.argsort(-score)
    cw = np.cumsum(w[order]) / w.sum()
    k = int(np.searchsorted(cw, cfg.max_gate_frac, side="right"))
    tau_budget = float(score[order][min(k, len(order) - 1)])
    return max(tau_recall, tau_budget)


def iso_design(iso_feats: np.ndarray) -> np.ndarray:
    x = iso_feats.astype(np.float64).copy()
    x[:, _COUNT_FEATURES] = np.log1p(np.maximum(x[:, _COUNT_FEATURES], 0))
    return x


def _logit(p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-7, 1 - 1e-7)
    return np.log(p / (1 - p))


@dataclass
class Stage2:
    tau: float
    topo: object | None = None
    lam: float = 0.0
    center: float = 0.0
    info: dict = field(default_factory=dict)

    def topo_logit(self, iso_feats: np.ndarray) -> np.ndarray:
        if self.topo is None or len(iso_feats) == 0:
            return np.zeros(len(iso_feats))
        return self.topo.decision_function(iso_design(iso_feats)) - self.center

    @classmethod
    def fit(
        cls,
        tau: float,
        train_iso: np.ndarray,
        train_y: np.ndarray,
        val_score: np.ndarray,
        val_y: np.ndarray,
        val_w: np.ndarray | None,
        val_iso: np.ndarray,
    ) -> "Stage2":
        st = cls(tau)
        st.info = {"topology_fit_rows": int(len(train_y)), "topology_fit_pos": int(train_y.sum())}
        if train_y.sum() < 5 or train_y.sum() == len(train_y):
            st.info["note"] = "too few gated training positives; GNN order kept"
            return st
        st.topo = make_pipeline(StandardScaler(), LogisticRegression(C=0.5, class_weight="balanced", max_iter=5000))
        st.topo.fit(iso_design(train_iso), train_y)
        st.center = float(np.median(st.topo.decision_function(iso_design(train_iso))))
        if val_y.sum() == 0 or val_y.sum() == len(val_y):
            st.info["note"] = "validation gate is single-class; lambda=0"
            return st
        base = _logit(val_score)
        t = st.topo_logit(val_iso)
        w = None if val_w is None else val_w
        grid = {}
        for lam in LAMBDAS:
            grid[lam] = float(average_precision_score(val_y, base + lam * t, sample_weight=w))
        best = max(grid.values())
        # smallest lambda within 0.5% of the best -> prefer leaving the GNN alone
        st.lam = min(l for l, v in grid.items() if v >= best - 0.005)
        st.info.update(
            {
                "lambda": st.lam,
                "val_gated_ap_by_lambda": {str(k): round(v, 4) for k, v in grid.items()},
                "topology_val_ap_alone": float(average_precision_score(val_y, t, sample_weight=w)),
            }
        )
        return st

    def rescore(self, score: np.ndarray, gated: np.ndarray, iso_feats: np.ndarray) -> np.ndarray:
        final = score.astype(np.float64).copy()
        if not gated.any():
            return final
        z = _logit(score[gated]) + self.lam * self.topo_logit(iso_feats)
        final[gated] = self.tau + (1.0 - self.tau) / (1.0 + np.exp(-z))
        return final

    def coefficients(self) -> dict[str, float]:
        if self.topo is None:
            return {}
        lr = self.topo[-1]
        return {n: round(float(c), 4) for n, c in zip(FEATURE_NAMES, lr.coef_[0])}
