"""Window MLPs and a residual GINE stack over the account neighborhood."""

from __future__ import annotations

import torch
from torch import nn
from torch_geometric.nn import GINEConv, global_add_pool
from torch_geometric.utils import to_dense_batch

from ..constants import EDGE_FEATURE_DIM, FEATURE_NAMES, FEATURE_WINDOWS, NODE_FEATURE_DIM, feature_window


def _mlp(input_size: int, hidden_size: int, output_size: int, dropout: float) -> nn.Sequential:
    return nn.Sequential(
        nn.Linear(input_size, hidden_size),
        nn.GELU(),
        nn.Dropout(dropout),
        nn.Linear(hidden_size, output_size),
    )


class SnapshotFeatureTokenizer(nn.Module):
    """One token per activity span, plus one token for endpoints and graph stats."""

    def __init__(self, hidden_size: int, llm_size: int, dropout: float) -> None:
        super().__init__()
        self.indices = {
            window: [i for i, name in enumerate(FEATURE_NAMES) if feature_window(name) == window]
            for window in FEATURE_WINDOWS
        }
        self.encoders = nn.ModuleDict(
            {
                window: _mlp(2 * len(indices), hidden_size, llm_size, dropout)
                for window, indices in self.indices.items()
            }
        )

    def forward(self, values: torch.Tensor, present: torch.Tensor) -> torch.Tensor:
        tokens = []
        for window in FEATURE_WINDOWS:
            indices = self.indices[window]
            window_input = torch.cat((values[:, indices], present[:, indices]), dim=-1)
            tokens.append(self.encoders[window](window_input))
        return torch.stack(tokens, dim=1)


class BidirectionalGraphEncoder(nn.Module):
    """Residual GINE stack over the two directed messages per relationship."""

    def __init__(self, hidden_size: int, layers: int, dropout: float) -> None:
        super().__init__()
        self.node_encoder = _mlp(NODE_FEATURE_DIM, hidden_size, hidden_size, dropout)
        self.edge_encoder = _mlp(EDGE_FEATURE_DIM, hidden_size, hidden_size, dropout)
        self.convolutions = nn.ModuleList()
        self.norms = nn.ModuleList()
        for _ in range(layers):
            update = _mlp(hidden_size, 2 * hidden_size, hidden_size, dropout)
            self.convolutions.append(GINEConv(update, train_eps=True, edge_dim=hidden_size))
            self.norms.append(nn.LayerNorm(hidden_size))
        self.dropout = nn.Dropout(dropout)

    def forward(
        self, x: torch.Tensor, edge_index: torch.Tensor, edge_attr: torch.Tensor
    ) -> torch.Tensor:
        x = self.node_encoder(x)
        edge_attr = self.edge_encoder(edge_attr)
        for convolution, norm in zip(self.convolutions, self.norms):
            update = convolution(x, edge_index, edge_attr)
            x = norm(x + self.dropout(torch.nn.functional.gelu(update)))
        return x


class SubjectConditionedGraphTokenizer(nn.Module):
    """Compress a variable neighborhood to a fixed number of subject-aware tokens."""

    def __init__(
        self,
        hidden_size: int,
        llm_size: int,
        token_count: int,
        dropout: float,
        attention_heads: int = 8,
    ) -> None:
        super().__init__()
        self.queries = nn.Parameter(torch.empty(token_count, hidden_size))
        nn.init.normal_(self.queries, std=0.02)
        self.subject_projection = nn.Linear(hidden_size, hidden_size)
        self.attention = nn.MultiheadAttention(
            hidden_size, attention_heads, dropout=dropout, batch_first=True
        )
        self.norm = nn.LayerNorm(hidden_size)
        self.output_projection = _mlp(hidden_size, hidden_size, llm_size, dropout)

    def forward(
        self,
        node_states: torch.Tensor,
        batch_index: torch.Tensor,
        subject_mask: torch.Tensor,
    ) -> torch.Tensor:
        dense_nodes, node_mask = to_dense_batch(node_states, batch_index)
        batch_size = dense_nodes.size(0)
        weighted = node_states * subject_mask.unsqueeze(-1)
        subject_sum = global_add_pool(weighted, batch_index, size=batch_size)
        subject_count = global_add_pool(
            subject_mask.unsqueeze(-1), batch_index, size=batch_size
        ).clamp_min(1.0)
        subject_context = subject_sum / subject_count
        queries = self.queries.unsqueeze(0).expand(batch_size, -1, -1)
        queries = queries + self.subject_projection(subject_context).unsqueeze(1)
        attended, _ = self.attention(
            queries,
            dense_nodes,
            dense_nodes,
            key_padding_mask=~node_mask,
            need_weights=False,
        )
        return self.output_projection(self.norm(queries + attended))
