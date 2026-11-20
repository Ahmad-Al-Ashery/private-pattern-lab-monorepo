"""Training-only feature statistics and deterministic feature transforms."""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from .constants import FEATURE_NAMES, LOG1P_FEATURE_PREFIXES
from .schema import ParsedExample


def transform_feature(name: str, value: float) -> float:
    if name.startswith(LOG1P_FEATURE_PREFIXES):
        return math.log1p(max(float(value), 0.0))
    return float(value)


@dataclass
class FeatureStats:
    means: list[float]
    standard_deviations: list[float]

    @classmethod
    def fit(cls, examples: list[ParsedExample]) -> "FeatureStats":
        matrix = []
        for example in examples:
            matrix.append(
                [
                    transform_feature(name, example.tx_features.get(name, 0.0))
                    for name in FEATURE_NAMES
                ]
            )
        values = np.asarray(matrix, dtype=np.float64)
        means = values.mean(axis=0)
        standard_deviations = values.std(axis=0)
        standard_deviations[standard_deviations < 1e-6] = 1.0
        return cls(means.tolist(), standard_deviations.tolist())

    def encode(self, features: dict[str, float]) -> tuple[np.ndarray, np.ndarray]:
        values = np.asarray(
            [
                transform_feature(name, features.get(name, 0.0))
                for name in FEATURE_NAMES
            ],
            dtype=np.float32,
        )
        present = np.asarray(
            [name in features for name in FEATURE_NAMES], dtype=np.float32
        )
        normalized = (values - np.asarray(self.means, dtype=np.float32)) / np.asarray(
            self.standard_deviations, dtype=np.float32
        )
        return normalized, present

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "FeatureStats":
        return cls(**json.loads(Path(path).read_text(encoding="utf-8")))
