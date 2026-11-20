"""Event sequences from the per-account stream, for the Seq benchmark.

A sequence is the last ``L`` events of one account ending at an anchor event
(inclusive), left-padded. AML anchor = the target txn on the sender's stream;
Mule anchor = the account's latest event.

Token numeric features: log amount, outbound flag, log hours since previous
event, log hours before anchor, hour / weekday cycles, weekend, same
counterparty as the target payee, anchor flag.
Token categoricals: txn_type, transfer_type, channel, device_type.
"""

from __future__ import annotations

import numpy as np
import torch

from .config import MS_PER_DAY, MS_PER_HOUR
from .data import Store

TOKEN_CATS = ("txn_type", "transfer_type", "channel", "device_type")
N_TOKEN_NUM = 11


class SeqBuilder:
    def __init__(self, store: Store):
        self.ptr = np.asarray(store.ev_ptr)
        self.acc = np.asarray(store.ev_acc)
        self.ts = np.asarray(store.ev_ts)
        self.amt = np.log1p(np.asarray(store.ev_amount, dtype=np.float32))
        self.dir = np.asarray(store.ev_dir).astype(np.float32)
        self.cp = np.asarray(store.ev_cp)
        ev_txn = np.asarray(store.ev_txn)
        self.cats = np.stack([np.asarray(store.txn(c))[ev_txn].astype(np.int64) for c in TOKEN_CATS], 1)
        self.cards = [int(self.cats[:, i].max()) + 1 for i in range(len(TOKEN_CATS))]

    def batch(self, anchor: np.ndarray, length: int, target_cp: np.ndarray | None = None):
        """anchor: event positions (B,). Returns (num, cat, mask) torch tensors."""

        anchor = np.asarray(anchor, dtype=np.int64)
        start = self.ptr[self.acc[anchor]]
        pos = anchor[:, None] - np.arange(length - 1, -1, -1)[None, :]
        mask = pos >= start[:, None]
        pos = np.where(mask, pos, anchor[:, None])
        ts = self.ts[pos]
        prev = np.where(pos - 1 >= start[:, None], self.ts[np.maximum(pos - 1, 0)], ts)
        dt_prev = np.log1p((ts - prev) / MS_PER_HOUR)
        before = np.log1p((ts[:, -1:] - ts) / MS_PER_HOUR)
        hour = (ts // MS_PER_HOUR) % 24
        wday = (ts // MS_PER_DAY + 3) % 7
        same = (self.cp[pos] == target_cp[:, None]) if target_cp is not None else np.zeros_like(mask)
        anchor_flag = np.zeros_like(mask)
        anchor_flag[:, -1] = True
        num = np.stack(
            [
                self.amt[pos],
                self.dir[pos],
                dt_prev,
                before,
                np.sin(2 * np.pi * hour / 24),
                np.cos(2 * np.pi * hour / 24),
                np.sin(2 * np.pi * wday / 7),
                np.cos(2 * np.pi * wday / 7),
                (wday >= 5).astype(np.float32),
                same.astype(np.float32),
                anchor_flag.astype(np.float32),
            ],
            -1,
        ).astype(np.float32)
        num = num * mask[..., None]
        cat = np.where(mask[..., None], self.cats[pos] + 1, 0)  # 0 = padding
        return torch.from_numpy(num), torch.from_numpy(cat), torch.from_numpy(mask)


# ---------------------------------------------------------------------------
# ATO: login sequences of the account (RBA dataset)
# ---------------------------------------------------------------------------
ATO_TOKEN_NUM = 14
ATO_TOP_K = 64  # browser / os codes are frequency-ranked; rarer values share one bucket


class AtoSeqBuilder:
    """Last ``L`` logins of the account up to and including the analysed one.

    IPs / UAs / ASNs are never used by value: only "changed vs previous login" and
    "first time in this window" flags. No RTT, country, region, city or attack-IP.
    The analysed login's own outcome is masked.
    """

    def __init__(self, store):
        from .ato_data import KeyIndex

        self.idx = KeyIndex(store.user, store.ts)
        self.pos_of_row = np.empty(store.n, dtype=np.int64)
        self.pos_of_row[self.idx.rows] = np.arange(store.n)
        r = self.idx.rows
        self.ts = store.ts[r] + store.ts_min
        self.user = store.user[r]
        self.ok = store.success[r].astype(np.float32)
        self.ip, self.ua, self.asn = store.ip[r], store.ua[r], store.asn[r]
        dev = store.col("device")[r].astype(np.int64)
        brw = store.col("browser")[r].astype(np.int64)
        os_ = store.col("os")[r].astype(np.int64)
        self.cats = np.stack([np.clip(dev, -1, 10) + 1, np.where((brw >= 0) & (brw < ATO_TOP_K), brw, ATO_TOP_K),
                              np.where((os_ >= 0) & (os_ < ATO_TOP_K), os_, ATO_TOP_K)], 1)
        self.cards = [12, ATO_TOP_K + 1, ATO_TOP_K + 1]

    def batch(self, rows: np.ndarray, length: int):
        anchor = self.pos_of_row[np.asarray(rows, dtype=np.int64)]
        start = self.idx.ptr[self.user[anchor]]
        pos = anchor[:, None] - np.arange(length - 1, -1, -1)[None, :]
        mask = pos >= start[:, None]
        pos = np.where(mask, pos, anchor[:, None])
        has_prev = (pos - 1) >= start[:, None]
        prev = np.where(has_prev, pos - 1, pos)
        ts = self.ts[pos]
        hour = (ts // MS_PER_HOUR) % 24
        wday = (ts // MS_PER_DAY + 3) % 7
        gap = np.log1p((ts - self.ts[prev]) / MS_PER_HOUR)
        before = np.log1p((ts[:, -1:] - ts) / MS_PER_HOUR)

        def first_in_window(v):
            vals = np.where(mask, v[pos], -1 - np.arange(length)[None, :])
            eq = vals[:, :, None] == vals[:, None, :]
            earlier = np.tril(np.ones((length, length), bool), -1)
            return ~(eq & earlier[None]).any(2)

        ok = self.ok[pos].copy()
        ok[:, -1] = 0.0  # analysed login's outcome masked
        anchor_flag = np.zeros_like(mask)
        anchor_flag[:, -1] = True
        num = np.stack([
            np.sin(2 * np.pi * hour / 24), np.cos(2 * np.pi * hour / 24),
            np.sin(2 * np.pi * wday / 7), np.cos(2 * np.pi * wday / 7), (wday >= 5),
            ok, gap, before,
            has_prev & (self.ip[pos] != self.ip[prev]), has_prev & (self.ua[pos] != self.ua[prev]),
            has_prev & (self.asn[pos] != self.asn[prev]),
            first_in_window(self.ip), first_in_window(self.ua), anchor_flag,
        ], -1).astype(np.float32) * mask[..., None]
        cat = np.where(mask[..., None], self.cats[pos], 0)
        return torch.from_numpy(num), torch.from_numpy(cat), torch.from_numpy(mask)
