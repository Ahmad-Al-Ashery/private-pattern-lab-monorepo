"""Graph tokenizer: graph input -> graph embeddings -> graph tokens (the GI -> GE -> GT stages of a GTokenLLM).

* ``HeteroGraphEncoder``  message passing over the heterogeneous login graph -> node embeddings
* ``FeatureTokenizer``    one embedding per group of the analysed login's tabular features
* ``GraphTokenizer``      fixed, ordered token slots projected into the LLM embedding space:
      [analysed login, analysed account]                       anchor tokens
      [attention pool of each node type]                       one per node type
      [Q-Former queries over all nodes]                        ``queries`` tokens
      [feature groups]                                         one per feature group
  The projection ends with an RMS rescale to the LLM's own embedding scale, so graph tokens are
  in-distribution for the LLM from the first step.
"""

from __future__ import annotations

import math

import torch
import torch.nn.functional as F
from torch import nn
from torch_geometric.nn import HeteroConv, SAGEConv
from torch_geometric.utils import scatter, softmax, to_dense_batch


class HeteroGraphEncoder(nn.Module):
    def __init__(
        self,
        node_dims: dict[str, int],
        vocab_sizes: dict[str, int],
        edge_types: list[tuple[str, str, str]],
        hidden: int,
        layers: int,
        dropout: float,
    ):
        super().__init__()
        self.node_types = list(node_dims)
        self.dropout = dropout
        self.inputs = nn.ModuleDict({t: nn.Linear(d, hidden) for t, d in node_dims.items()})
        self.identity = nn.ModuleDict({t: nn.Embedding(v, hidden) for t, v in vocab_sizes.items()})
        self.layers = nn.ModuleList(
            HeteroConv({et: SAGEConv(hidden, hidden) for et in edge_types}, aggr="sum") for _ in range(layers)
        )
        self.norms = nn.ModuleList(
            nn.ModuleDict({t: nn.LayerNorm(hidden) for t in self.node_types}) for _ in range(layers)
        )

    def forward(self, graph) -> dict[str, torch.Tensor]:
        h = {}
        for t in self.node_types:
            x = self.inputs[t](graph[t].x)
            if t in self.identity:
                x = x + self.identity[t](graph[t].vocab)
            h[t] = F.gelu(x)
        for conv, norms in zip(self.layers, self.norms):
            messages = conv(h, graph.edge_index_dict)
            h = {
                t: norms[t](x + F.dropout(F.gelu(messages[t]), self.dropout, self.training)) if t in messages else x
                for t, x in h.items()
            }
        return h


class FeatureTokenizer(nn.Module):
    def __init__(self, groups: list[list[int]], hidden: int, dropout: float):
        super().__init__()
        self.groups = [torch.tensor(g, dtype=torch.long) for g in groups]
        self.mlps = nn.ModuleList(
            nn.Sequential(nn.Linear(len(g), hidden), nn.GELU(), nn.Dropout(dropout), nn.Linear(hidden, hidden))
            for g in groups
        )

    def forward(self, tab: torch.Tensor) -> torch.Tensor:
        return torch.stack([mlp(tab[:, idx.to(tab.device)]) for idx, mlp in zip(self.groups, self.mlps)], dim=1)


class GraphTokenizer(nn.Module):
    def __init__(
        self,
        node_types: list[str],
        n_feature_groups: int,
        hidden: int,
        queries: int,
        heads: int,
        llm_dim: int,
        embed_rms: float,
        dropout: float,
    ):
        super().__init__()
        self.node_types = list(node_types)
        self.n_structure = 2 + len(self.node_types) + queries
        self.n_tokens = self.n_structure + n_feature_groups
        self.pool_query = nn.Parameter(torch.randn(len(self.node_types), hidden) / math.sqrt(hidden))
        self.pool_key = nn.Linear(hidden, hidden, bias=False)
        self.type_embedding = nn.Parameter(torch.zeros(len(self.node_types), hidden))
        self.queries = nn.Parameter(torch.randn(queries, hidden) / math.sqrt(hidden)) if queries else None
        if queries:
            self.cross = nn.MultiheadAttention(hidden, heads, dropout=dropout, batch_first=True)
            self.cross_norm = nn.LayerNorm(hidden)
            self.cross_ffn = nn.Sequential(nn.Linear(hidden, 2 * hidden), nn.GELU(), nn.Linear(2 * hidden, hidden))
        self.slot_embedding = nn.Parameter(torch.zeros(self.n_tokens, hidden))
        self.project = nn.Sequential(
            nn.LayerNorm(hidden), nn.Linear(hidden, llm_dim), nn.GELU(), nn.Linear(llm_dim, llm_dim)
        )
        self.embed_rms = embed_rms
        self.gain = nn.Parameter(torch.ones(llm_dim))

    def _pool(self, i: int, x: torch.Tensor, batch: torch.Tensor, size: int) -> torch.Tensor:
        score = (self.pool_key(x) * self.pool_query[i]).sum(-1) / math.sqrt(x.size(-1))
        alpha = softmax(score, batch, num_nodes=size)
        return scatter(alpha.unsqueeze(-1) * x, batch, dim=0, dim_size=size, reduce="sum")

    def forward(self, h: dict[str, torch.Tensor], graph, feature_tokens: torch.Tensor,
                drop: frozenset[str] = frozenset()) -> torch.Tensor:
        """[B, n_tokens, llm_dim]. ``drop`` zeroes token groups: "structure" and / or "features"."""
        size = feature_tokens.size(0)
        slots = [
            h["session"][graph["session"].target_mask],
            h["account"][graph["account"].target_mask],
        ]
        slots += [self._pool(i, h[t], graph[t].batch, size) for i, t in enumerate(self.node_types)]
        tokens = torch.stack(slots, dim=1)
        if self.queries is not None:
            nodes = torch.cat([h[t] + self.type_embedding[i] for i, t in enumerate(self.node_types)])
            batch = torch.cat([graph[t].batch for t in self.node_types])
            order = torch.argsort(batch, stable=True)
            dense, mask = to_dense_batch(nodes[order], batch[order], batch_size=size)
            q = self.queries.unsqueeze(0).expand(size, -1, -1)
            attended, _ = self.cross(q, dense, dense, key_padding_mask=~mask, need_weights=False)
            q = self.cross_norm(q + attended)
            tokens = torch.cat([tokens, q + self.cross_ffn(q)], dim=1)
        tokens = torch.cat([tokens, feature_tokens], dim=1) + self.slot_embedding
        out = self.project(tokens)
        out = out * torch.rsqrt(out.pow(2).mean(-1, keepdim=True) + 1e-6) * self.embed_rms * self.gain
        if drop:
            keep = torch.ones(self.n_tokens, device=out.device, dtype=out.dtype)
            if "structure" in drop:
                keep[: self.n_structure] = 0
            if "features" in drop:
                keep[self.n_structure:] = 0
            out = out * keep[None, :, None]
        return out
