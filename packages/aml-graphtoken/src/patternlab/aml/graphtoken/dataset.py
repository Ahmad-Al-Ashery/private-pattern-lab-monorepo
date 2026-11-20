"""Dataset, categorical vocabularies, and PyG-aware collation."""

from __future__ import annotations

from dataclasses import dataclass

import torch
from torch.utils.data import Dataset
from torch_geometric.data import Batch

from .features import FeatureStats
from .graph import build_pyg_graph
from .schema import ParsedExample


@dataclass(frozen=True)
class Vocabularies:
    trigger_types: dict[str, int]
    trigger_categories: dict[str, int]

    @classmethod
    def fit(cls, examples: list[ParsedExample]) -> "Vocabularies":
        def make(values: set[str]) -> dict[str, int]:
            return {value: index + 1 for index, value in enumerate(sorted(values))}

        return cls(
            make({example.trigger_type for example in examples}),
            make({example.trigger_category for example in examples}),
        )


class GraphTokenDataset(Dataset):
    def __init__(
        self,
        examples: list[ParsedExample],
        feature_stats: FeatureStats,
        vocabularies: Vocabularies,
        label_to_id: dict[str, int],
        allow_unlabeled: bool = False,
    ) -> None:
        self.examples = examples
        self.feature_stats = feature_stats
        self.vocabularies = vocabularies
        self.label_to_id = label_to_id
        self.allow_unlabeled = allow_unlabeled

    def __len__(self) -> int:
        return len(self.examples)

    def __getitem__(self, index: int) -> dict:
        example = self.examples[index]
        values, present = self.feature_stats.encode(example.tx_features)
        if example.label is None and self.allow_unlabeled:
            label_id = -1
        elif example.label not in self.label_to_id:
            raise ValueError(f"Unknown evaluation label: {example.label}")
        else:
            label_id = self.label_to_id[example.label]
        return {
            "graph": build_pyg_graph(example),
            "features": torch.from_numpy(values),
            "feature_present": torch.from_numpy(present),
            "trigger_type": self.vocabularies.trigger_types.get(
                example.trigger_type, 0
            ),
            "trigger_category": self.vocabularies.trigger_categories.get(
                example.trigger_category, 0
            ),
            "label": label_id,
            "reason": list(example.reason or ()),
            "confidence": example.confidence,
            "entity_id": example.entity_id,
            "trigger_id": example.trigger_id,
        }


def collate_graph_token_batch(items: list[dict]) -> dict:
    return {
        "graph": Batch.from_data_list([item["graph"] for item in items]),
        "features": torch.stack([item["features"] for item in items]),
        "feature_present": torch.stack([item["feature_present"] for item in items]),
        "trigger_type": torch.tensor(
            [item["trigger_type"] for item in items], dtype=torch.long
        ),
        "trigger_category": torch.tensor(
            [item["trigger_category"] for item in items], dtype=torch.long
        ),
        "labels": torch.tensor([item["label"] for item in items], dtype=torch.long),
        "reasons": [item["reason"] for item in items],
        "confidences": [item["confidence"] for item in items],
        "entity_ids": [item["entity_id"] for item in items],
        "trigger_ids": [item["trigger_id"] for item in items],
    }
