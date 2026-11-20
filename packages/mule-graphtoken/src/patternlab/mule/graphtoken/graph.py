"""Turn an account neighborhood into a bidirectional PyG graph."""

from __future__ import annotations

import math

import torch
from torch_geometric.data import Data

from .constants import EDGE_FEATURE_DIM, NODE_FEATURE_DIM
from .schema import ParsedExample


def _node_row(kind: int, crowd: float = 0.0, shared: float = 0.0) -> list[float]:
    row = [0.0, 0.0, 0.0, 0.0, math.log1p(max(crowd, 0.0)), math.log1p(max(shared, 0.0))]
    row[kind] = 1.0
    return row


def _edge_row(payment_count: float, direction: float, second_hop: float) -> list[float]:
    return [math.log1p(max(payment_count, 0.0)), direction, second_hop]


def build_pyg_graph(example: ParsedExample) -> Data:
    """Subject, its devices and IPs, and the linked accounts that sent from them.

    Linked accounts are joined only to the endpoints they share with the subject, so an
    account on two of them closes a cycle through the subject. Their labels never enter.
    """

    node_features = [_node_row(0)]
    endpoint_index: dict[tuple[str, str], int] = {}
    for item in example.devices:
        endpoint_index[("device", item.device_id)] = len(node_features)
        node_features.append(_node_row(2, crowd=float(item.other_accounts)))
    for item in example.addresses:
        endpoint_index[("ip", item.ip)] = len(node_features)
        node_features.append(_node_row(3, crowd=float(item.other_accounts)))

    senders: list[int] = []
    receivers: list[int] = []
    edge_features: list[list[float]] = []

    def add_pair(near: int, far: int, payment_count: float, second_hop: float) -> None:
        senders.extend((near, far))
        receivers.extend((far, near))
        edge_features.extend(
            (
                _edge_row(payment_count, 1.0, second_hop),
                _edge_row(payment_count, -1.0, second_hop),
            )
        )

    for item in example.devices:
        add_pair(0, endpoint_index[("device", item.device_id)], float(item.payment_count), 0.0)
    for item in example.addresses:
        add_pair(0, endpoint_index[("ip", item.ip)], float(item.payment_count), 0.0)
    for item in example.accounts:
        shared = len(item.via_devices) + len(item.via_addresses)
        account_index = len(node_features)
        node_features.append(_node_row(1, shared=float(shared)))
        for device_id in item.via_devices:
            add_pair(endpoint_index[("device", device_id)], account_index, 0.0, 1.0)
        for ip in item.via_addresses:
            add_pair(endpoint_index[("ip", ip)], account_index, 0.0, 1.0)
    if not edge_features:
        senders.append(0)
        receivers.append(0)
        edge_features.append(_edge_row(0.0, 0.0, 0.0))

    if len(node_features[0]) != NODE_FEATURE_DIM or len(edge_features[0]) != EDGE_FEATURE_DIM:
        raise RuntimeError("graph width drifted from the encoder contract")
    return Data(
        x=torch.tensor(node_features, dtype=torch.float32),
        edge_index=torch.tensor([senders, receivers], dtype=torch.long),
        edge_attr=torch.tensor(edge_features, dtype=torch.float32),
        num_nodes=len(node_features),
    )
