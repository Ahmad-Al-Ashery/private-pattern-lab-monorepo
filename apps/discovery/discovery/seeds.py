"""Label-free seed gate: which transactions are worth a topology search.

Each signal comes from the benchmark's causal transaction features
(apps/benchmark/common/txn_features.py). Signals are robust z-scores (median / MAD over the
whole extract), clipped to [0, 10] so one extreme signal cannot dominate, and blended with
the weights in config ``gate.weights``. The best transaction per sending account is kept,
so seeds are distinct accounts. Ordering is (score desc, txn_idx asc): fully deterministic.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import polars as pl


def _pass_through(fr: np.ndarray, s_in: np.ndarray, s_out: np.ndarray) -> np.ndarray:
    """1 when what came in went out again (forwarding ratio ~ 1), 0 when one side is empty."""

    fr = np.asarray(fr, dtype=np.float64)
    ok = (np.asarray(s_in) > 0) & (np.asarray(s_out) > 0) & (fr > 0)
    return np.where(ok, np.minimum(fr, 1.0 / np.maximum(fr, 1e-12)), 0.0)


def signals(f: pl.DataFrame) -> dict[str, np.ndarray]:
    def col(name: str) -> np.ndarray:
        return f[name].to_numpy().astype(np.float64)

    return {
        # money that came in and went out again within 7 days (layering is about value, not counts)
        "pass_through_amount_7d": np.minimum(col("total_in_7d"), col("total_out_7d")),
        "pass_through_7d": _pass_through(col("forwarding_ratio_7d"), col("total_in_7d"), col("total_out_7d")),
        "dst_pass_through_7d": _pass_through(
            col("dst_forwarding_ratio_7d"), col("dst_total_in_7d"), col("dst_total_out_7d")
        ),
        "fan_out_7d": col("cp_out_u_7d"),
        "fan_in_7d": col("cp_in_u_7d"),
        "structuring": col("structuring_indicator"),
        "velocity_7d": col("out_n_7d"),
        "relative_size_30d": col("relative_size_30d"),
        "amount": col("amount"),
    }


def robust_z(x: np.ndarray) -> np.ndarray:
    x = np.log1p(np.maximum(np.nan_to_num(x, nan=0.0, posinf=0.0), 0.0))
    med = float(np.median(x))
    mad = float(np.median(np.abs(x - med))) * 1.4826
    scale = mad if mad > 1e-9 else float(x.std())
    if scale <= 1e-9:
        return np.zeros_like(x)
    return np.clip((x - med) / scale, 0.0, 10.0)


def describe(name: str, value: float) -> str:
    """Plain-language reason for one signal (no model names)."""

    v = float(value)
    return {
        "pass_through_amount_7d": f"{v:,.0f} received and sent on again by the sender within 7 days",
        "pass_through_7d": f"sender passed on {v:.0%} of what it received within 7 days",
        "dst_pass_through_7d": f"payee passed on {v:.0%} of what it received within 7 days",
        "fan_out_7d": f"sender paid {v:.0f} different payees in 7 days",
        "fan_in_7d": f"sender was paid by {v:.0f} different payers in 7 days",
        "structuring": f"{v:.0f} payments just under the reporting line within 48 hours",
        "velocity_7d": f"{v:.0f} outgoing payments in 7 days",
        "relative_size_30d": f"payment {v:.1f}x the sender's 30-day average",
        "amount": f"payment of {v:,.2f}, large for this customer's book",
    }.get(name, f"{name} = {v:.3g}")


def gate(features: pl.DataFrame, src: np.ndarray, cfg: dict[str, Any]) -> pl.DataFrame:
    """Seed transactions: txn_idx, src, score, reasons (top 3 signals as text)."""

    weights: dict[str, float] = cfg["gate"]["weights"]
    raw = signals(features)
    names = [n for n in weights if weights[n] > 0]
    z = np.stack([robust_z(raw[n]) * weights[n] for n in names], axis=1)
    total_w = sum(weights[n] for n in names) or 1.0
    score = z.sum(1) / total_w
    txn_idx = features["txn_idx"].to_numpy()

    n_txn = len(txn_idx)
    n_seeds = math.ceil(cfg["gate"]["frac"] * n_txn)
    n_seeds = max(n_seeds, int(cfg["gate"]["min_seeds"]))
    n_seeds = min(n_seeds, int(cfg["gate"]["max_seeds"]), n_txn)

    order = np.lexsort((txn_idx, -score))
    s_src = np.asarray(src)[txn_idx][order]
    _, first = np.unique(s_src, return_index=True)  # best txn per sending account
    keep = order[np.sort(first)]
    keep = keep[score[keep] > 0][:n_seeds]

    reasons = []
    for i in keep:
        top = np.argsort(-z[i], kind="stable")[:3]
        reasons.append([describe(names[j], raw[names[j]][i]) for j in top if z[i, j] > 0])
    return pl.DataFrame(
        {
            "txn_idx": txn_idx[keep].astype(np.int64),
            "score": score[keep].astype(np.float64),
            "reasons": reasons,
        },
        schema={"txn_idx": pl.Int64, "score": pl.Float64, "reasons": pl.List(pl.String)},
    )
