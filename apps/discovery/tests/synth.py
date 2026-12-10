"""A small ClickHouse-shaped extract (already hashed) with one planted smurf split and one planted cycle."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from discovery.sql import py_hmac

SECRET = b"test-secret-not-real"
COLUMNS = [
    "id", "txn_id", "txn_timestamp", "txn_type", "category_purpose", "transaction_amount_value",
    "transaction_amount_currency", "customer_id", "payer_account_number", "payer_name",
    "payee_account_number", "payee_name", "payee_account_type", "channel", "txn_status",
    "device_id", "ip_address",
]
HASHED = {"id", "customer_id", "payer_account_number", "payer_name", "payee_account_number",
          "payee_name", "payee_account_type", "ip_address"}
# layout "account_counter": accounts only in account_id / counter_account_number, left raw with a
# hashed copy next to them (the extract when HASH_COLUMNS does not list them)
COPIED = ("account_id", "counter_account_number")


def h(v: str) -> str:
    return py_hmac(v, SECRET)


def account(raw: str) -> str:
    """The entity id discovery reports for a raw payer/payee account number."""

    return "ACCOUNT:" + h(raw)


def make(path: Path, seed: int = 1, n_accounts: int = 300, n_txn: int = 4000,
         layout: str = "payer_payee") -> dict[str, list[str]]:
    if layout not in ("payer_payee", "account_counter"):
        raise ValueError(f"unknown layout {layout!r}")
    rng = np.random.default_rng(seed)
    t0 = datetime(2026, 1, 1)
    rows = []

    def add(payer: str, payee: str, amount: float, when: datetime):
        k = len(rows)
        raw = {
            "id": f"T{k:07d}", "txn_id": f"T{k:07d}", "txn_timestamp": when.strftime("%Y-%m-%d %H:%M:%S.000"),
            "txn_type": "TRANSFER", "category_purpose": "OTHR", "transaction_amount_value": f"{amount:.2f}",
            "transaction_amount_currency": "OMR", "customer_id": f"CUST-{payer}", "payer_account_number": payer,
            "payer_name": f"Name {payer}", "payee_account_number": payee, "payee_name": f"Name {payee}",
            "payee_account_type": "SAVINGS", "channel": "MOBILE", "txn_status": "SUCCESS",
            "device_id": f"D{payer}", "ip_address": f"10.0.{hash(payer) % 255}.1",
        }
        row = {c: (h(v) if c in HASHED else v) for c, v in raw.items()}
        if layout == "account_counter":
            row.update(payer_account_number="", payee_account_number="", account_id=payer, counter_account_number=payee)
            row.update({f"{c}__hmac": h(row[c]) for c in COPIED})
        rows.append(row)

    # background: random small payments among ordinary accounts across Q1
    accs = [f"BG{i:04d}" for i in range(n_accounts)]
    for _ in range(n_txn):
        a, b = rng.choice(n_accounts, 2, replace=False)
        when = t0 + timedelta(seconds=int(rng.integers(0, 89 * 86400)))
        add(accs[a], accs[b], float(np.round(rng.lognormal(3.5, 0.8), 2)), when)

    # planted smurf split: X funds S, S splits to five fresh receivers in one day
    s, x = "SMURF-S", "SMURF-X"
    recv = [f"SMURF-R{i}" for i in range(5)]
    base = t0 + timedelta(days=40, hours=9)
    add(x, s, 48_000.0, base - timedelta(hours=6))
    for i, r in enumerate(recv):
        add(s, r, 9_400.0 + 37 * i, base + timedelta(hours=2 * i))

    # planted cycle with a parallel section: A->B->{C,D}->E->F->A within three days
    A, B, C, D, E, F = (f"CYC-{c}" for c in "ABCDEF")
    c0 = t0 + timedelta(days=60, hours=10)
    add(A, B, 40_000.0, c0)
    add(B, C, 20_000.0, c0 + timedelta(hours=5))
    add(B, D, 19_900.0, c0 + timedelta(hours=6))
    add(C, E, 19_800.0, c0 + timedelta(hours=20))
    add(D, E, 19_700.0, c0 + timedelta(hours=22))
    add(E, F, 39_000.0, c0 + timedelta(hours=40))
    add(F, A, 38_500.0, c0 + timedelta(hours=60))

    rows.sort(key=lambda r: r["txn_timestamp"], reverse=True)  # like ORDER BY txn_timestamp DESC
    columns = COLUMNS if layout == "payer_payee" else [*COLUMNS, *COPIED, *(f"{c}__hmac" for c in COPIED)]
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, quoting=csv.QUOTE_MINIMAL)
        w.writeheader()
        w.writerows(rows)
    return {
        "smurf": [account(v) for v in [s, *recv]],
        "cycle": [account(v) for v in (A, B, C, D, E, F)],
        "raw": [s, x, *recv, A, B, C, D, E, F, "BG0001"],
    }
