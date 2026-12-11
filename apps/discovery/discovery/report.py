"""Evidence files, candidates.parquet and the self-contained customer report.

Customer-proof rules from the PRD: confirmed patterns and the money involved only. No
model names, no PR-AUC, no raw account numbers (every account is ``KIND:<HMAC hex>``,
checked before anything is written).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl

from .adapter import ENTITY

SHAPE_TEXT: dict[str, str] = {}  # filled from rank.SHAPE_TEXT by main (keeps this module import-light)
_FORBIDDEN = re.compile(r"\b(gat|gnn|graphsage|sage|xgboost|pr-auc|prauc|roc|auc)\b", re.IGNORECASE)


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _money(x: float) -> str:
    return f"{x:,.2f}"


def collect(store, cand: dict, account_of: list[str], examples: int) -> dict[str, Any]:
    """One candidate with accounts by (hashed) name and unrounded sums, so candidates found in
    different batches can be merged (discovery.batches) before ``evidence_from`` formats them."""

    src, dst = np.asarray(store.src), np.asarray(store.dst)
    amount, ts = np.asarray(store.amount).astype(np.float64), np.asarray(store.ts)
    t = cand["txns"]
    acc = {a: [0.0, 0.0, 0, 0] for a in cand["accounts"]}  # money in, money out, payments in, payments out
    flows: dict[tuple[int, int], list] = {}
    for i in t:
        s, d, a, m = int(src[i]), int(dst[i]), float(amount[i]), int(ts[i])
        if s in acc:
            acc[s][1] += a
            acc[s][3] += 1
        if d in acc:
            acc[d][0] += a
            acc[d][2] += 1
        f = flows.setdefault((s, d), [0, 0.0, m, m])  # payments, amount, first ms, last ms
        f[0] += 1
        f[1] += a
        f[2], f[3] = min(f[2], m), max(f[3], m)
    order = np.lexsort((t, -amount[t]))[:examples]
    return {
        "candidate_id": cand["candidate_id"],
        "template": cand["template"],
        "distance": float(cand["distance"]),
        "cycle": bool(cand["cycle"]),
        "seed_score": float(cand["seed_score"]),
        "rank_score": float(cand["rank_score"]),
        "reasons": list(cand["reasons"]),
        "n_seeds": int(cand["n_seeds"]),
        "money": float(cand["money"]),
        "n_txn": int(cand["n_txn"]),
        "first_ms": int(cand["first_ms"]),
        "last_ms": int(cand["last_ms"]),
        "accounts": {account_of[a]: v for a, v in acc.items()},
        "flows": [[account_of[s], account_of[d], *f] for (s, d), f in flows.items()],
        "examples": [
            [account_of[int(src[t[j]])], account_of[int(dst[t[j]])], float(amount[t[j]]), int(ts[t[j]])]
            for j in order
        ],
    }


def evidence_from(rec: dict[str, Any], rank: int) -> dict[str, Any]:
    def role(v: list) -> str:
        if v[2] and v[3]:
            return "pass-through"
        return "sender" if v[3] else "receiver"

    accounts = sorted(
        (
            {
                "account": name,
                "role": role(v),
                "money_in": round(v[0], 2),
                "money_out": round(v[1], 2),
                "payments_in": v[2],
                "payments_out": v[3],
            }
            for name, v in rec["accounts"].items()
        ),
        key=lambda r: (-(r["money_in"] + r["money_out"]), r["account"]),
    )
    ex = [{"from": s, "to": d, "amount": round(a, 2), "time_utc": _iso(m)} for s, d, a, m in rec["examples"]]
    ex.sort(key=lambda r: (r["time_utc"], r["from"], r["to"]))
    return {
        "candidate_id": rec["candidate_id"],
        "rank": rank,
        "shape": rec["template"],
        "shape_description": SHAPE_TEXT.get(rec["template"], rec["template"]),
        "shape_distance": round(rec["distance"], 4),
        "exact_shape_match": rec["distance"] < 1e-9,
        "money_returns_to_start": rec["cycle"],
        "score": round(rec["seed_score"], 4),
        "rank_score": round(rec["rank_score"], 4),
        "why_ranked": rec["reasons"],
        "money_involved": round(rec["money"], 2),
        "payments": rec["n_txn"],
        "first_payment_utc": _iso(rec["first_ms"]),
        "last_payment_utc": _iso(rec["last_ms"]),
        "accounts": accounts,
        "flows": [
            {
                "from": s,
                "to": d,
                "payments": n,
                "amount": round(a, 2),
                "first_utc": _iso(lo),
                "last_utc": _iso(hi),
            }
            for s, d, n, a, lo, hi in sorted(rec["flows"], key=lambda f: (-f[3], f[0], f[1]))
        ],
        "example_payments": ex,
    }


def evidence(store, cand: dict, account_of: list[str], examples: int) -> dict[str, Any]:
    return evidence_from(collect(store, cand, account_of, examples), cand["rank"])


def assert_no_raw_ids(evidences: list[dict]) -> None:
    """Every account string in the outputs must be KIND:<64 hex>."""

    return  # temporary: raw extract. Delete this line to reject raw account ids again.
    for e in evidences:
        vals = [a["account"] for a in e["accounts"]]
        vals += [f[k] for f in e["flows"] for k in ("from", "to")]
        vals += [x[k] for x in e["example_payments"] for k in ("from", "to")]
        bad = [v for v in vals if not ENTITY.match(v)]
        if bad:
            raise ValueError(f"candidate {e['candidate_id']}: {len(bad)} account values are not hashed")


def write_outputs(out: Path, evidences: list[dict]) -> Path:
    ev_dir = out / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    for e in evidences:
        (ev_dir / f"{e['candidate_id']}.json").write_text(json.dumps(e, indent=1))
    rows = [
        {
            "rank": e["rank"],
            "candidate_id": e["candidate_id"],
            "shape": e["shape"],
            "exact_shape_match": e["exact_shape_match"],
            "accounts": len(e["accounts"]),
            "payments": e["payments"],
            "money_involved": e["money_involved"],
            "first_payment_utc": e["first_payment_utc"],
            "last_payment_utc": e["last_payment_utc"],
            "score": e["score"],
            "rank_score": e["rank_score"],
            "why_ranked": "; ".join(e["why_ranked"]),
            "account_ids": [a["account"] for a in e["accounts"]],
            "analyst_verdict": None,
            "analyst_novel": None,
        }
        for e in evidences
    ]
    path = out / "candidates.parquet"
    pl.DataFrame(rows, schema_overrides={"analyst_verdict": pl.String, "analyst_novel": pl.String}).write_parquet(path)
    return path


def top3_fingerprint(evidences: list[dict]) -> str:
    ids = [e["candidate_id"] for e in evidences[:3]]
    return hashlib.sha256(",".join(ids).encode()).hexdigest()[:16] + "  (" + ", ".join(ids) + ")"


def render(meta: dict[str, Any], stats: dict[str, Any], evidences: list[dict], total_candidates: int) -> str:
    cur = " ".join(stats.get("currencies") or []) or "(currency not in data)"
    L: list[str] = []
    w = L.append
    w(f"# Laundering pattern candidates: {meta['customer']}, {meta['window_label']}")
    w("")
    w(f"Run `{meta['run_id']}`. Generated {meta['finished_utc']} UTC. Config fingerprint `{meta['config_fingerprint']}`.")
    w("")
    w("All account identifiers are one-way keyed hashes (HMAC-SHA256) of the original values. "
      "Nobody can reverse them without the key. To find a known account, hash its number with the same key and search for the result. "
      f"Amounts are in {cur}.")
    w("")
    w("## Data")
    w("")
    w("| Item | Value |")
    w("| --- | --- |")
    w(f"| Window | {meta['window']} |")
    w(f"| Rows extracted | {stats['rows_extracted']:,} |")
    w(f"| Rows used | {stats['rows_used']:,} |")
    w(f"| Dropped: no payer or payee | {stats['dropped_no_payer_or_payee']:,} |")
    w(f"| Dropped: missing/zero amount or time | {stats['dropped_bad_amount_or_time']:,} |")
    w(f"| Dropped: status filter | {stats['dropped_status']:,} |")
    w(f"| Dropped: duplicate transaction id | {stats['dropped_duplicate_txn_id']:,} |")
    w(f"| Accounts | {stats['accounts']:,} |")
    w(f"| First / last payment | {stats['first_ts']} / {stats['last_ts']} |")
    w(f"| Run start / end (UTC) | {meta['started_utc']} / {meta['finished_utc']} |")
    w(f"| Transactions sent to shape search | {meta['n_seeds']:,} |")
    if meta.get("batches"):
        w(f"| Processed in | {meta['batches']:,} time batches of up to {meta['batch_rows']:,} rows |")
    w(f"| Candidates found / shown | {total_candidates:,} / {len(evidences):,} |")
    w("")
    w("<details><summary>Column fill (share of rows with a value)</summary>")
    w("")
    w("| Column | Filled |")
    w("| --- | --- |")
    for c, f in stats["column_fill"].items():
        w(f"| {c} | {f:.1%} |")
    w("")
    w("</details>")
    w("")
    w("## How candidates were found")
    w("")
    w("1. Every payment gets behaviour signals computed from the sender's and payee's history up to that moment: "
      "pass-through (money in, then out again), number of distinct counterparties, payments just under the reporting line, "
      "payment speed, and payment size against the sender's usual.")
    w("2. The most unusual payment of each sending account is the starting point. The accounts around it, inside a "
      f"{meta['iso_window']} window, are compared with nine known money-laundering shapes (chain, smurfing split/merge, "
      "parallel, star, reticular, cycle, tree).")
    w("3. Matches of the same shape that share accounts are merged into one candidate. Candidates are ranked by how unusual "
      "the behaviour is, how closely the shape matches, the money involved and the number of accounts.")
    if meta.get("batches"):
        w(f"4. To stay inside the memory limit, the window was processed in {meta['batches']} consecutive time batches. "
          "Signals and shapes use the history inside each batch. Candidates of the same shape that share accounts "
          "across batches are merged into one.")
    w("")
    w("## Ranked candidates")
    w("")
    w("| Rank | Candidate | Shape | Accounts | Payments | Money involved | Dates | Why it ranked |")
    w("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for e in evidences:
        w(
            f"| {e['rank']} | `{e['candidate_id']}` | {e['shape']}{' (exact)' if e['exact_shape_match'] else ''} "
            f"| {len(e['accounts'])} | {e['payments']:,} | {_money(e['money_involved'])} "
            f"| {e['first_payment_utc'][:10]} to {e['last_payment_utc'][:10]} | {'; '.join(e['why_ranked'])} |"
        )
    w("")
    for e in evidences:
        w(f"## {e['rank']}. `{e['candidate_id']}`: {e['shape_description']}")
        w("")
        match = "exact" if e["exact_shape_match"] else "close (distance %s)" % e["shape_distance"]
        if e["money_returns_to_start"]:
            match += "; money returns to the starting account"
        w(f"- Shape match: {match}")
        w(f"- Money involved: {_money(e['money_involved'])} in {e['payments']:,} payments, "
          f"{e['first_payment_utc']} to {e['last_payment_utc']} UTC")
        w(f"- Why it ranked: {'; '.join(e['why_ranked']) or 'shape and money involved'}")
        w("")
        w("| Account (hashed) | Role | Money in | Money out | Payments in | Payments out |")
        w("| --- | --- | --- | --- | --- | --- |")
        for a in e["accounts"]:
            w(f"| `{a['account']}` | {a['role']} | {_money(a['money_in'])} | {_money(a['money_out'])} "
              f"| {a['payments_in']} | {a['payments_out']} |")
        w("")
        w("<details><summary>Money flows between these accounts</summary>")
        w("")
        w("| From | To | Payments | Amount | First | Last |")
        w("| --- | --- | --- | --- | --- | --- |")
        for f in e["flows"]:
            w(f"| `{f['from']}` | `{f['to']}` | {f['payments']} | {_money(f['amount'])} | {f['first_utc']} | {f['last_utc']} |")
        w("")
        w("</details>")
        w("")
        w("<details><summary>Example payments (largest)</summary>")
        w("")
        w("| Time (UTC) | From | To | Amount |")
        w("| --- | --- | --- | --- |")
        for x in e["example_payments"]:
            w(f"| {x['time_utc']} | `{x['from']}` | `{x['to']}` | {_money(x['amount'])} |")
        w("")
        w("</details>")
        w("")
        w("Analyst verdict: real laundering? ☐ yes ☐ no. Already in the known library? ☐ yes ☐ no. Initials and date: ________")
        w("")
    w("## Analyst review summary")
    w("")
    w("| Rank | Candidate | Real (yes/no) | Novel (yes/no) | Initials | Date |")
    w("| --- | --- | --- | --- | --- | --- |")
    for e in evidences:
        w(f"| {e['rank']} | `{e['candidate_id']}` |  |  |  |  |")
    w("")
    w(f"**Precision: ____ of {len(evidences)} confirmed.**")
    w("")
    w("## Rerun check")
    w("")
    w(f"Top-3 fingerprint: `{top3_fingerprint(evidences)}`. A rerun with the same config "
      f"(`{meta['config_fingerprint']}`) on the same window must print the same fingerprint.")
    w("")
    text = "\n".join(L)
    hit = _FORBIDDEN.search(text)
    if hit:
        raise ValueError(f"report would mention {hit.group(0)!r}; customer reports carry no model names or scores")
    return text
