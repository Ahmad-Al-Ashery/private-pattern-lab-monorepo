"""Turn the context membership into one PyG ``HeteroData`` per analysed login, on the fly.

Nodes
  session   one per login in the graph (the analysed row is flagged ``target_mask``)
  account   one per account owning those logins (the analysed account is flagged ``target_mask``)
  ip, asn, country, region, city, ua, browser, os, device
            one per distinct value used by those logins

Edges (+ reverse "rev_*"): account -> session -> ip -> asn / city -> region -> country, asn -> country,
session -> ua -> browser / os / device.

Graph-level ``tab``: the analysed login's standardised tabular features (Freeman statistics, account
behaviour, paper features), fed straight into the classifier head next to the graph embedding.

Entity nodes carry Freeman-style novelty w.r.t. the analysed account (used before? how often? how
recently?) and their global popularity, so "this IP/country/UA is new for this account" is explicit.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import polars as pl
import torch
from torch_geometric.data import HeteroData

from .config import EDGE_TYPES, ENTITY_TYPES, HOUR_MS, NODE_TYPES
from .context import LOW32, pair_key
from .features import LOGIN_FEATURES, login_features
from .sampling import fold_parts
from .store import VOCAB_DIR
from .utils import read_json

SESSION_DYNAMIC = ("is_target", "same_account", "age", "success", "success_known")
ACCOUNT_FEATURES = ("n_sessions", "fail_rate", "n_ip", "n_ua", "n_country", "is_target_account")
ENTITY_FEATURES = (
    "n_sessions",
    "n_accounts",
    "fail_rate",
    "attack_rate",
    "touches_target",
    "seen_by_account",  # used by the analysed account before the analysed login
    "account_share",  # share of the account's previous logins that used it
    "account_recency",  # 1 = used just before, 0 = never / longest ago
    "global_popularity",
)

NODE_DIMS = {
    "session": len(LOGIN_FEATURES) + len(SESSION_DYNAMIC),
    "account": len(ACCOUNT_FEATURES),
    **{t: len(ENTITY_FEATURES) for t in ENTITY_TYPES},
}
ALL_EDGE_TYPES = EDGE_TYPES + tuple((dst, f"rev_{rel}", src) for src, rel, dst in EDGE_TYPES)


def _per_group_distinct(group: np.ndarray, values: np.ndarray, n_groups: int) -> np.ndarray:
    ok = values >= 0
    pairs = np.unique(pair_key(group[ok], values[ok]))
    return np.bincount(pairs >> 32, minlength=n_groups)


def _edge_index(src: np.ndarray, dst: np.ndarray) -> torch.Tensor:
    return torch.from_numpy(np.stack([src, dst]).astype(np.int64))


class GraphStore:
    """Context artifacts held in memory (numpy, fork-shared by DataLoader workers)."""

    def __init__(self, context_dir: Path, use_attack_ip: bool = True, mask_target_success: bool = True):
        self.meta = read_json(context_dir / "meta.json")
        self.use_attack_ip = use_attack_ip
        self.mask_target_success = mask_target_success

        sessions = pl.read_parquet(context_dir / "sessions.parquet")
        if not use_attack_ip:
            sessions = sessions.with_columns(pl.lit(False).alias("attack_ip"))
        self.ts = sessions["ts_ms"].to_numpy()
        self.user = sessions["user"].to_numpy()
        self.success = sessions["success"].to_numpy().astype(np.float32)
        self.attack = sessions["attack_ip"].to_numpy().astype(np.float32)
        self.codes = {t: sessions[t].to_numpy() for t in ENTITY_TYPES}
        self.static = login_features(sessions, self.meta["rtt_log_mean"], self.meta["rtt_log_std"])
        del sessions

        store_dir = Path(self.meta["store"])
        self.popularity = {}
        for t in ENTITY_TYPES:
            count = pl.read_parquet(store_dir / VOCAB_DIR / f"{t}.parquet", columns=["count"])["count"].to_numpy()
            self.popularity[t] = (np.log1p(count) / np.log1p(max(count.max(), 1))).astype(np.float32)

        members = np.load(context_dir / "members.npz")
        self.ptr = members["ptr"]
        self.idx = members["idx"]

        self.targets = pl.read_parquet(context_dir / "targets.parquet")
        self.labels = self.targets["label"].to_numpy().astype(np.float32)
        self.fold = self.targets["fold"].to_numpy()
        self.inner_val = self.targets["inner_val"].to_numpy()
        self.hard = self.targets["hard"].to_numpy()

        self.feature_names, self.tab = self._tabular(context_dir)
        self.embed_k = self.meta["embed_vocab"]
        cfg = self.meta["config"]
        self.age_scale = float(np.log1p(max(cfg["window_days"], cfg["own_window_days"]) * 24))

    def _tabular(self, context_dir: Path) -> tuple[list[str], np.ndarray]:
        names = list(self.meta["feature_names"])
        x = np.load(context_dir / "target_features.npy")
        x = (x - np.asarray(self.meta["feature_mean"], dtype=np.float32)) / np.asarray(self.meta["feature_std"], dtype=np.float32)
        keep = [i for i, n in enumerate(names) if self.use_attack_ip or "attack" not in n]
        return [names[i] for i in keep], np.clip(x[:, keep], -8, 8).astype(np.float32)

    @property
    def vocab_sizes(self) -> dict[str, int]:
        """Embedding table sizes: top-k codes plus one shared "other" slot."""
        return {t: k + 1 for t, k in self.embed_k.items() if k > 0}

    @property
    def n_folds(self) -> int:
        return int(self.meta["n_folds"])

    def fold_ids(self, fold: int) -> dict[str, np.ndarray]:
        return fold_parts(self.fold, self.inner_val, fold)

    def sessions_of(self, target: int) -> np.ndarray:
        return self.idx[self.ptr[target] : self.ptr[target + 1]]

    def build(self, target: int, drop_sessions: float = 0.0, tab_noise: float = 0.0) -> HeteroData:
        """Graph of one analysed login. ``drop_sessions`` / ``tab_noise`` are training-time augmentations."""
        s = self.sessions_of(target)
        if drop_sessions > 0 and len(s) > 1:
            keep = torch.rand(len(s)).numpy() >= drop_sessions
            keep[0] = True
            s = s[keep]
        n = len(s)
        ts = self.ts[s]
        user = self.user[s]
        attack = self.attack[s]
        success = self.success[s].copy()
        known = np.ones(n, dtype=np.float32)
        if self.mask_target_success:
            success[0] = 0.0
            known[0] = 0.0
        fail = (1.0 - success) * known
        is_target = np.zeros(n, dtype=np.float32)
        is_target[0] = 1.0
        same_account = (user == user[0]).astype(np.float32)
        own_history = same_account * (1.0 - is_target)
        age_hours = np.maximum(ts[0] - ts, 0) / HOUR_MS
        age = np.log1p(age_hours) / self.age_scale

        data = HeteroData()
        data["session"].x = torch.from_numpy(
            np.column_stack([self.static[s], is_target, same_account, age, success, known]).astype(np.float32)
        )
        data["session"].target_mask = torch.from_numpy(is_target.astype(bool))

        accounts, account_of = np.unique(user, return_inverse=True)
        n_acc = len(accounts)
        n_known = np.bincount(account_of, known, minlength=n_acc)
        codes = {t: self.codes[t][s] for t in ENTITY_TYPES}
        data["account"].x = torch.from_numpy(
            np.column_stack(
                [
                    np.log1p(np.bincount(account_of, minlength=n_acc)),
                    np.bincount(account_of, fail, minlength=n_acc) / np.maximum(n_known, 1),
                    np.log1p(_per_group_distinct(account_of, codes["ip"], n_acc)),
                    np.log1p(_per_group_distinct(account_of, codes["ua"], n_acc)),
                    np.log1p(_per_group_distinct(account_of, codes["country"], n_acc)),
                    accounts == user[0],
                ]
            ).astype(np.float32)
        )
        data["account"].target_mask = torch.from_numpy(accounts == user[0])

        n_own = max(own_history.sum(), 1.0)
        node_of = {"session": np.arange(n), "account": account_of}
        for t in ENTITY_TYPES:
            c = codes[t]
            ok = c >= 0
            values, inv = np.unique(c[ok], return_inverse=True)
            m = len(values)
            node = np.full(n, -1, dtype=np.int64)
            node[ok] = inv
            node_of[t] = node
            count = np.bincount(inv, minlength=m)
            own_uses = np.bincount(inv, own_history[ok], minlength=m)
            last_use = np.full(m, np.inf)
            mine = own_history[ok] > 0
            np.minimum.at(last_use, inv[mine], age_hours[ok][mine])
            seen = np.isfinite(last_use)
            recency = np.where(seen, 1.0 - np.log1p(np.where(seen, last_use, 0.0)) / self.age_scale, 0.0)
            data[t].x = torch.from_numpy(
                np.column_stack(
                    [
                        np.log1p(count),
                        np.log1p(_per_group_distinct(inv, account_of[ok], m)),
                        np.bincount(inv, fail[ok], minlength=m) / np.maximum(np.bincount(inv, known[ok], minlength=m), 1),
                        np.bincount(inv, attack[ok], minlength=m) / np.maximum(count, 1),
                        values == c[0],
                        own_uses > 0,
                        own_uses / n_own,
                        np.clip(recency, 0.0, 1.0),
                        self.popularity[t][values],
                    ]
                ).astype(np.float32)
            )
            data[t].vocab = torch.from_numpy(np.minimum(values, self.embed_k[t]).astype(np.int64))

        for src, rel, dst in EDGE_TYPES:
            a, b = node_of[src], node_of[dst]
            ok = (a >= 0) & (b >= 0)
            if src in ("session", "account"):
                ei = _edge_index(a[ok], b[ok])  # one edge per login, already unique
            else:
                pairs = np.unique(pair_key(a[ok], b[ok]))
                ei = _edge_index(pairs >> 32, pairs & LOW32)
            data[src, rel, dst].edge_index = ei
            data[dst, f"rev_{rel}", src].edge_index = ei.flip(0)

        tab = torch.from_numpy(self.tab[target : target + 1].copy())
        if tab_noise > 0:
            tab += tab_noise * torch.randn_like(tab)
        data.tab = tab
        data.y = torch.tensor([self.labels[target]], dtype=torch.float32)
        data.target_id = torch.tensor([target], dtype=torch.long)
        return data


class GraphDataset(torch.utils.data.Dataset):
    def __init__(self, store: GraphStore, target_ids: np.ndarray, drop_sessions: float = 0.0, tab_noise: float = 0.0):
        self.store = store
        self.target_ids = np.asarray(target_ids, dtype=np.int64)
        self.drop_sessions = drop_sessions
        self.tab_noise = tab_noise

    def __len__(self) -> int:
        return len(self.target_ids)

    def __getitem__(self, i: int) -> HeteroData:
        return self.store.build(int(self.target_ids[i]), self.drop_sessions, self.tab_noise)


assert set(NODE_DIMS) == set(NODE_TYPES)
