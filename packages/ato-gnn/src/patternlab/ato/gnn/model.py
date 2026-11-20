"""Heterogeneous message-passing network that scores the target login of each graph.

Readout = [target login, target account, mean of all logins, encoded tabular features of the login].
The tabular branch lets the network use the Freeman / account statistics directly, while message
passing adds what only the neighbourhood shows (shared IPs/UAs with other accounts, their failures...).
"""

from __future__ import annotations

import torch
import torch.nn.functional as F
from torch import nn
from torch_geometric.nn import GATv2Conv, HeteroConv, SAGEConv, global_mean_pool


def _conv(kind: str, hidden: int, heads: int, dropout: float) -> nn.Module:
    if kind == "sage":
        return SAGEConv(hidden, hidden, aggr="mean")
    if kind == "gatv2":
        return GATv2Conv(hidden, hidden // heads, heads=heads, dropout=dropout, add_self_loops=False)
    raise ValueError(f"unknown conv {kind!r}")


class HeteroATOGNN(nn.Module):
    def __init__(
        self,
        node_dims: dict[str, int],
        vocab_sizes: dict[str, int],
        edge_types: list[tuple[str, str, str]],
        tab_dim: int,
        hidden: int = 128,
        layers: int = 3,
        dropout: float = 0.2,
        conv: str = "sage",
        heads: int = 4,
    ):
        super().__init__()
        self.node_types = list(node_dims)
        self.dropout = dropout
        self.encode = nn.ModuleDict({t: nn.Linear(d, hidden) for t, d in node_dims.items()})
        self.embed = nn.ModuleDict({t: nn.Embedding(v, hidden) for t, v in vocab_sizes.items()})
        self.convs = nn.ModuleList(
            HeteroConv({et: _conv(conv, hidden, heads, dropout) for et in edge_types}, aggr="sum")
            for _ in range(layers)
        )
        self.norms = nn.ModuleList(
            nn.ModuleDict({t: nn.LayerNorm(hidden) for t in self.node_types}) for _ in range(layers)
        )
        self.tab = nn.Sequential(nn.Linear(tab_dim, hidden), nn.GELU(), nn.Dropout(dropout), nn.Linear(hidden, hidden))
        self.head = nn.Sequential(
            nn.Linear(4 * hidden, hidden),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden, 1),
        )

    def forward(self, batch) -> torch.Tensor:
        x = {}
        for t in self.node_types:
            h = self.encode[t](batch[t].x)
            if t in self.embed:
                h = h + self.embed[t](batch[t].vocab)
            x[t] = F.gelu(h)

        for conv, norms in zip(self.convs, self.norms):
            out = conv(x, batch.edge_index_dict)
            x = {
                t: norms[t](h + F.dropout(F.gelu(out[t]), self.dropout, self.training)) if t in out else h
                for t, h in x.items()
            }

        sessions = x["session"]
        target = sessions[batch["session"].target_mask]
        account = x["account"][batch["account"].target_mask]
        pooled = global_mean_pool(sessions, batch["session"].batch, size=target.size(0))
        tab = self.tab(batch.tab)
        return self.head(torch.cat([target, account, pooled, tab], dim=-1)).squeeze(-1)
