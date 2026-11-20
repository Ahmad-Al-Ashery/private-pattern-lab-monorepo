"""Dataset and collation for account profiles."""

from __future__ import annotations

import torch
from torch.utils.data import Dataset
from torch_geometric.data import Batch

from .features import FeatureStats
from .graph import build_pyg_graph
from .schema import ParsedExample


class AccountDataset(Dataset):
    def __init__(
        self,
        examples: list[ParsedExample],
        feature_stats: FeatureStats,
        call_to_id: dict[str, int],
        allow_unlabeled: bool = False,
    ) -> None:
        self.examples = examples
        self.feature_stats = feature_stats
        self.call_to_id = call_to_id
        self.allow_unlabeled = allow_unlabeled

    def __len__(self) -> int:
        return len(self.examples)

    def __getitem__(self, index: int) -> dict:
        example = self.examples[index]
        values, present = self.feature_stats.encode(example.signals)
        if example.call is None and self.allow_unlabeled:
            call_id = -1
        elif example.call not in self.call_to_id:
            raise ValueError(f"Unknown account call: {example.call}")
        else:
            call_id = self.call_to_id[example.call]
        return {
            "graph": build_pyg_graph(example),
            "features": torch.from_numpy(values),
            "feature_present": torch.from_numpy(present),
            "call": call_id,
            "marks": list(example.marks or ()),
            "score": example.score,
            "account_id": example.account_id,
        }


def collate_accounts(items: list[dict]) -> dict:
    return {
        "graph": Batch.from_data_list([item["graph"] for item in items]),
        "features": torch.stack([item["features"] for item in items]),
        "feature_present": torch.stack([item["feature_present"] for item in items]),
        "calls": torch.tensor([item["call"] for item in items], dtype=torch.long),
        "marks": [item["marks"] for item in items],
        "scores": [item["score"] for item in items],
        "account_ids": [item["account_id"] for item in items],
    }
