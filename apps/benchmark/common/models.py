"""GNN encoders (GraphSAGE, GAT) and sequence encoders (GRU, Transformer)."""

from __future__ import annotations

import torch
from torch import nn
from torch_geometric.nn import GATv2Conv, SAGEConv


class DirConv(nn.Module):
    """Direction-aware layer: one conv over forward edges (payers -> payee),
    one over reversed edges (payees -> payer), plus a root transform."""

    def __init__(self, kind: str, dim_in: int, dim_out: int, edge_dim: int, heads: int, dropout: float):
        super().__init__()
        self.kind = kind
        if kind == "sage":
            self.fwd = SAGEConv(dim_in, dim_out, aggr="mean", root_weight=False)
            self.bwd = SAGEConv(dim_in, dim_out, aggr="mean", root_weight=False)
        elif kind == "gat":
            assert dim_out % heads == 0
            kw = dict(heads=heads, edge_dim=edge_dim, add_self_loops=False, dropout=dropout)
            self.fwd = GATv2Conv(dim_in, dim_out // heads, **kw)
            self.bwd = GATv2Conv(dim_in, dim_out // heads, **kw)
        else:
            raise ValueError(kind)
        self.root = nn.Linear(dim_in, dim_out)

    def forward(self, x, edge_index, edge_attr):
        is_fwd = edge_attr[:, 0] > 0.5
        ef, eb = edge_index[:, is_fwd], edge_index[:, ~is_fwd]
        if self.kind == "sage":
            hf, hb = self.fwd(x, ef), self.bwd(x, eb)
        else:
            hf = self.fwd(x, ef, edge_attr[is_fwd])
            hb = self.bwd(x, eb, edge_attr[~is_fwd])
        return hf + hb + self.root(x)


class GNNEncoder(nn.Module):
    def __init__(self, kind: str, dim_in: int, hidden: int, edge_dim: int, layers: int = 2, heads: int = 4, dropout: float = 0.2):
        super().__init__()
        self.inp = nn.Sequential(nn.Linear(dim_in, hidden), nn.GELU())
        self.convs = nn.ModuleList(DirConv(kind, hidden, hidden, edge_dim, heads, dropout) for _ in range(layers))
        self.norms = nn.ModuleList(nn.LayerNorm(hidden) for _ in range(layers))
        self.drop = nn.Dropout(dropout)

    def forward(self, x, edge_index, edge_attr):
        h = self.inp(x)
        for conv, norm in zip(self.convs, self.norms):
            h = h + self.drop(torch.nn.functional.gelu(norm(conv(h, edge_index, edge_attr))))
        return h


def mlp(dim_in: int, hidden: int, dropout: float) -> nn.Sequential:
    return nn.Sequential(
        nn.Linear(dim_in, hidden), nn.GELU(), nn.Dropout(dropout), nn.Linear(hidden, hidden // 2), nn.GELU(), nn.Linear(hidden // 2, 1)
    )


class TabularEncoder(nn.Module):
    """Numeric features + embedded categorical codes -> hidden vector."""

    def __init__(self, n_num: int, cat_cards: list[int], hidden: int, dropout: float):
        super().__init__()
        self.embs = nn.ModuleList(nn.Embedding(c + 1, 8) for c in cat_cards)
        self.net = nn.Sequential(nn.Linear(n_num + 8 * len(cat_cards), hidden), nn.GELU(), nn.Dropout(dropout), nn.Linear(hidden, hidden), nn.GELU())

    def forward(self, num, cat):
        parts = [num] + [emb(cat[:, i]) for i, emb in enumerate(self.embs)]
        return self.net(torch.cat(parts, 1))


class NodeClassifier(nn.Module):
    def __init__(self, kind: str, dim_in: int, hidden: int, edge_dim: int, dropout: float = 0.2):
        super().__init__()
        self.enc = GNNEncoder(kind, dim_in, hidden, edge_dim, dropout=dropout)
        self.head = mlp(hidden + dim_in, hidden, dropout)

    def forward(self, x, edge_index, edge_attr, n_seed: int):
        h = self.enc(x, edge_index, edge_attr)[:n_seed]
        return self.head(torch.cat([h, x[:n_seed]], 1)).squeeze(-1)


class EdgeClassifier(nn.Module):
    """Transaction = edge (src, dst) + its own features."""

    def __init__(self, kind: str, dim_in: int, hidden: int, edge_dim: int, n_num: int, cat_cards: list[int], dropout: float = 0.2):
        super().__init__()
        self.enc = GNNEncoder(kind, dim_in, hidden, edge_dim, dropout=dropout)
        self.txn = TabularEncoder(n_num, cat_cards, hidden, dropout)
        self.head = mlp(4 * hidden, hidden, dropout)

    def forward(self, x, edge_index, edge_attr, pair, num, cat):
        h = self.enc(x, edge_index, edge_attr)
        hs, hd = h[pair[0]], h[pair[1]]
        return self.head(torch.cat([hs, hd, hs * hd, self.txn(num, cat)], 1)).squeeze(-1)


# ---------------------------------------------------------------------------
# Sequence models (Seq benchmark)
# ---------------------------------------------------------------------------
class SeqClassifier(nn.Module):
    """Event sequence (+ the item's tabular features) -> logit.

    kind = "gru" | "transformer". Padding is on the left; the last position is
    the anchor event (the target transaction / the account's latest event).
    """

    def __init__(self, kind: str, tok_num: int, tok_cards: list[int], side_num: int, side_cards: list[int], hidden: int = 128, max_len: int = 256, dropout: float = 0.2):
        super().__init__()
        self.kind = kind
        self.tok_embs = nn.ModuleList(nn.Embedding(c + 1, 8) for c in tok_cards)
        self.tok_in = nn.Linear(tok_num + 8 * len(tok_cards), hidden)
        if kind == "gru":
            self.rnn = nn.GRU(hidden, hidden, num_layers=2, batch_first=True, dropout=dropout)
        elif kind == "transformer":
            self.pos = nn.Parameter(torch.zeros(1, max_len, hidden))
            layer = nn.TransformerEncoderLayer(hidden, 4, hidden * 2, dropout, batch_first=True, norm_first=True)
            self.tf = nn.TransformerEncoder(layer, 2)
            self.cls_norm = nn.LayerNorm(hidden)
        else:
            raise ValueError(kind)
        self.side = TabularEncoder(side_num, side_cards, hidden, dropout) if side_num or side_cards else None
        self.head = mlp(hidden * (3 if self.side is not None else 2), hidden, dropout)

    def forward(self, tok_num, tok_cat, mask, side_num=None, side_cat=None):
        parts = [tok_num] + [emb(tok_cat[..., i]) for i, emb in enumerate(self.tok_embs)]
        z = self.tok_in(torch.cat(parts, -1))
        if self.kind == "gru":
            out, _ = self.rnn(z)
        else:
            z = z + self.pos[:, -z.shape[1]:]
            out = self.cls_norm(self.tf(z, src_key_padding_mask=~mask))
        last = out[:, -1]
        m = mask.unsqueeze(-1).float()
        mean = (out * m).sum(1) / m.sum(1).clamp(min=1.0)
        feats = [last, mean]
        if self.side is not None:
            feats.append(self.side(side_num, side_cat))
        return self.head(torch.cat(feats, 1)).squeeze(-1)


class EgoClassifier(nn.Module):
    """One small causal graph per login (ATO). Readout = analysed account, its IP, its UA,
    mean over the graph, plus the login's tabular features."""

    def __init__(self, kind: str, dim_in: int, hidden: int, edge_dim: int, n_tab: int, dropout: float = 0.2):
        super().__init__()
        self.enc = GNNEncoder(kind, dim_in, hidden, edge_dim, dropout=dropout)
        self.tab = TabularEncoder(n_tab, [], hidden, dropout)
        self.head = mlp(5 * hidden, hidden, dropout)

    def forward(self, x, edge_index, edge_attr, batch, anchors, n_graphs, tab):
        from torch_geometric.nn import global_mean_pool

        h = self.enc(x, edge_index, edge_attr)
        pooled = global_mean_pool(h, batch, size=n_graphs)
        empty = torch.zeros((tab.shape[0], 0), dtype=torch.long, device=tab.device)
        z = torch.cat([h[anchors[0]], h[anchors[1]], h[anchors[2]], pooled, self.tab(tab, empty)], 1)
        return self.head(z).squeeze(-1)
