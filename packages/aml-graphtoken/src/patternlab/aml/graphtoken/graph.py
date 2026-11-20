"""Convert each supplied transaction tree into a bidirectional PyG graph."""

from __future__ import annotations

import math

import torch
from torch_geometric.data import Data

from .schema import ParsedExample


def _node_type(node_id: str) -> tuple[float, float]:
    return float(node_id.startswith("C")), float(node_id.startswith("M"))


def build_pyg_graph(example: ParsedExample) -> Data:
    """Create two directed message edges for every deduplicated logical edge."""
    node_to_index = {node: index for index, node in enumerate(example.nodes)}
    node_features = []
    for node in example.nodes:
        is_customer, is_merchant = _node_type(node)
        node_features.append(
            [
                is_customer,
                is_merchant,
                float(node == example.target_source),
                float(node == example.target_destination),
            ]
        )

    target_amount = max(example.tx_features.get("amount", 0.0), 1e-8)
    senders: list[int] = []
    receivers: list[int] = []
    edge_features: list[list[float]] = []
    for edge in example.edges:
        u = node_to_index[edge.source]
        v = node_to_index[edge.destination]
        seconds = math.log1p(max(edge.seconds_from_target, 0.0))
        amount_uv = max(edge.source_to_destination_amount, 0.0)
        amount_vu = max(edge.destination_to_source_amount, 0.0)

        senders.extend((u, v))
        receivers.extend((v, u))
        edge_features.extend(
            (
                [
                    seconds,
                    math.log1p(amount_uv),
                    math.log1p(amount_vu),
                    math.log1p(amount_uv / target_amount),
                    math.log1p(amount_vu / target_amount),
                    1.0,
                    float(edge.depth),
                    float(edge.is_target),
                ],
                [
                    seconds,
                    math.log1p(amount_vu),
                    math.log1p(amount_uv),
                    math.log1p(amount_vu / target_amount),
                    math.log1p(amount_uv / target_amount),
                    -1.0,
                    float(edge.depth),
                    float(edge.is_target),
                ],
            )
        )

    return Data(
        x=torch.tensor(node_features, dtype=torch.float32),
        edge_index=torch.tensor([senders, receivers], dtype=torch.long),
        edge_attr=torch.tensor(edge_features, dtype=torch.float32),
        num_nodes=len(example.nodes),
    )
