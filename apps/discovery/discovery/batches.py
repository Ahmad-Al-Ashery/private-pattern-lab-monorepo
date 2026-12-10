"""Time batches: the window is cut into consecutive slices that each fit the Job's memory. Every
slice runs on its own (``discovery.main --batch``), then ``merge`` joins the batch candidates
into one ranked report.

    python -m discovery.batches plan --hourly FILE --rows N --max-rows M [--config FILE]
        FILE is the output of ``discovery.sql hourly`` (UTC hour start in unix seconds, rows).
        Prints one line per batch: index, start, end (UTC, end exclusive), rows, seeds.
    python -m discovery.batches merge --batches DIR --count N --out DIR [--config FILE]
        --customer NAME --run-id ID [--expected-rows N]

Seeds: the gate settings give the seed budget of the whole window (as one unbatched run would
use), and each batch gets its share in proportion to its rows.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import polars as pl

from . import settings

log = logging.getLogger("discovery.batches")

COUNTS = ("rows_extracted", "rows_used", "dropped_no_payer_or_payee", "dropped_bad_amount_or_time",
          "dropped_status", "dropped_duplicate_txn_id")


@dataclass(frozen=True)
class Batch:
    index: int
    start_h: int  # unix hours, end exclusive
    end_h: int
    rows: int
    seeds: int


def utc(hour: int) -> str:
    return datetime.fromtimestamp(hour * 3600, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def seed_budget(cfg: dict[str, Any], rows: int) -> int:
    """Seeds of the whole window: the same rule as seeds.gate on one unbatched run."""

    g = cfg["gate"]
    n = max(math.ceil(float(g["frac"]) * rows), int(g["min_seeds"]))
    return min(n, int(g["max_seeds"]), rows)


def plan(hours: list[tuple[int, int]], max_rows: int, total_seeds: int) -> list[Batch]:
    """Pack consecutive hours into batches of about equal size, none above ``max_rows``."""

    hours = sorted((h, n) for h, n in hours if n > 0)
    if not hours:
        raise ValueError("no rows in the window")
    h_big, n_big = max(hours, key=lambda x: (x[1], -x[0]))
    if n_big > max_rows:
        raise ValueError(f"the hour from {utc(h_big)} UTC alone has {n_big:,} rows, more than one batch "
                         f"holds ({max_rows:,}); raise JOB_MEMORY")
    total = sum(n for _, n in hours)
    target = math.ceil(total / math.ceil(total / max_rows))
    spans: list[list[int]] = []  # first hour, last hour, rows
    for h, n in hours:
        if spans and spans[-1][2] + n <= target:
            spans[-1][1:] = [h, spans[-1][2] + n]
        else:
            spans.append([h, h, n])
    if len(spans) > 1 and spans[-2][2] + spans[-1][2] <= max_rows:
        last = spans.pop()
        spans[-1][1:] = [last[1], spans[-1][2] + last[2]]
    out = []
    for i, (first, last, n) in enumerate(spans):
        end = spans[i + 1][0] if i + 1 < len(spans) else last + 1
        out.append(Batch(i + 1, first, end, n, min(n, max(1, math.ceil(total_seeds * n / total)))))
    return out


def read_hourly(path: str | Path) -> list[tuple[int, int]]:
    hours = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        sec, n = line.split("\t")
        if int(sec) % 3600:
            raise ValueError(f"not an hour start: {sec}")
        hours.append((int(sec) // 3600, int(n)))
    return hours


# ---------------------------------------------------------------- one batch


def write_batch(out: Path, records: list[dict], stats: dict, n_seeds: int, accounts: pl.Series,
                started: str) -> dict:
    """candidates.jsonl, accounts.parquet (to count distinct accounts over all batches) and
    batch.json, written last: a batch without batch.json did not finish."""

    out.mkdir(parents=True, exist_ok=True)
    with open(out / "candidates.jsonl", "w") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")
    pl.DataFrame({"account_id": accounts}).write_parquet(out / "accounts.parquet")
    meta = {
        "started_utc": started,
        "finished_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "n_seeds": n_seeds,
        "candidates": len(records),
        "stats": stats,
    }
    (out / "batch.json").write_text(json.dumps(meta, indent=1))
    return meta


# ---------------------------------------------------------------- merge


def _combine(group: list[dict], examples: int) -> dict:
    if len(group) == 1:
        return dict(group[0])
    accounts: dict[str, list] = {}
    flows: dict[tuple[str, str], list] = {}
    for r in group:
        for name, v in r["accounts"].items():
            a = accounts.setdefault(name, [0.0, 0.0, 0, 0])
            for k in range(4):
                a[k] += v[k]
        for s, d, n, amount, lo, hi in r["flows"]:
            f = flows.setdefault((s, d), [0, 0.0, lo, hi])
            f[0] += n
            f[1] += amount
            f[2], f[3] = min(f[2], lo), max(f[3], hi)
    best = min(group, key=lambda r: (-r["seed_score"], r["first_ms"], r["candidate_id"]))
    template = group[0]["template"]
    names = sorted(accounts)
    return {
        "candidate_id": "C" + hashlib.sha256((template + "|" + "|".join(names)).encode()).hexdigest()[:10],
        "template": template,
        "distance": min(r["distance"] for r in group),
        "cycle": any(r["cycle"] for r in group),
        "seed_score": best["seed_score"],
        "rank_score": 0.0,
        "reasons": best["reasons"],
        "n_seeds": sum(r["n_seeds"] for r in group),
        "money": sum(r["money"] for r in group),
        "n_txn": sum(r["n_txn"] for r in group),
        "first_ms": min(r["first_ms"] for r in group),
        "last_ms": max(r["last_ms"] for r in group),
        "accounts": accounts,
        "flows": [[s, d, *f] for (s, d), f in flows.items()],
        "examples": sorted((e for r in group for e in r["examples"]), key=lambda e: (-e[2], e[3], e[0], e[1]))[:examples],
    }


def merge_records(batches: list[list[dict]], cfg: dict[str, Any]) -> list[dict]:
    """Join candidates of the same shape from different batches that share at least
    rank.merge_overlap accounts (hub accounts, in more than rank.HUB_SEEDS candidates, do not
    count), then rank them like rank.build_candidates does."""

    from .rank import HUB_SEEDS, _UF

    rcfg = cfg["rank"]
    recs = [(b, r) for b, rs in enumerate(batches) for r in rs]
    uf = _UF(len(recs))
    by_template: dict[str, list[int]] = {}
    for i, (_, r) in enumerate(recs):
        by_template.setdefault(r["template"], []).append(i)
    overlap = int(rcfg["merge_overlap"])
    for idx in by_template.values():
        owner: dict[str, list[int]] = {}
        for i in idx:
            for name in recs[i][1]["accounts"]:
                owner.setdefault(name, []).append(i)
        pair_count: dict[tuple[int, int], int] = {}
        for lst in owner.values():
            if len(lst) > HUB_SEEDS:
                continue
            for a_ in range(len(lst)):
                for b_ in range(a_ + 1, len(lst)):
                    i, j = lst[a_], lst[b_]
                    if recs[i][0] != recs[j][0]:  # inside one batch rank.build_candidates already decided
                        pair_count[(i, j)] = pair_count.get((i, j), 0) + 1
        for (i, j), c in sorted(pair_count.items()):
            if c >= overlap:
                uf.union(i, j)

    groups: dict[int, list[dict]] = {}
    for i, (_, r) in enumerate(recs):
        groups.setdefault(uf.find(i), []).append(r)
    weights = rcfg.get("shape_weight") or {}
    examples = int(rcfg["examples_per_candidate"])
    cands = []
    for g in groups.values():
        c = _combine(g, examples)
        if len(c["accounts"]) < int(rcfg["min_accounts"]) or c["n_txn"] == 0:
            continue
        c["rank_score"] = (
            c["seed_score"]
            * float(weights.get(c["template"], 1.0))
            * (1.0 - c["distance"])
            * math.log1p(c["money"])
            * math.log1p(len(c["accounts"]))
        )
        cands.append(c)
    cands.sort(key=lambda c: (-round(c["rank_score"], 9), c["candidate_id"]))
    for r, c in enumerate(cands, 1):
        c["rank"] = r
    return cands


def merge_stats(stats: list[dict], accounts: int) -> dict:
    out: dict[str, Any] = {k: sum(int(s[k]) for s in stats) for k in COUNTS}
    out["accounts"] = accounts
    firsts = [s["first_ts"] for s in stats if s["first_ts"]]
    lasts = [s["last_ts"] for s in stats if s["last_ts"]]
    out["first_ts"] = min(firsts, key=datetime.fromisoformat) if firsts else ""
    out["last_ts"] = max(lasts, key=datetime.fromisoformat) if lasts else ""
    out["currencies"] = sorted({c for s in stats for c in s["currencies"]})[:5]
    n = max(out["rows_extracted"], 1)
    cols = list(dict.fromkeys(c for s in stats for c in s["column_fill"]))
    out["column_fill"] = {
        c: round(sum(s["column_fill"].get(c, 0.0) * s["rows_extracted"] for s in stats) / n, 4) for c in cols
    }
    return out


def merge(batch_dir: Path, count: int, out: Path, config: str | None, customer: str, run_id: str,
          expected_rows: int | None = None) -> dict:
    from . import main, rank, report

    t0 = time.time()
    cfg = settings.load(config)
    report.SHAPE_TEXT.update(rank.SHAPE_TEXT)
    dirs = [batch_dir / str(k) for k in range(1, count + 1)]
    missing = [d.name for d in dirs if not (d / "batch.json").exists()]
    if missing:
        raise ValueError(f"batches without results: {', '.join(missing)}")
    metas = [json.loads((d / "batch.json").read_text()) for d in dirs]
    batches = [[json.loads(x) for x in (d / "candidates.jsonl").read_text().splitlines() if x] for d in dirs]
    accounts = pl.scan_parquet([str(d / "accounts.parquet") for d in dirs]).select(pl.col("account_id").n_unique())
    stats = merge_stats([m["stats"] for m in metas], int(accounts.collect().item()))
    if expected_rows is not None and stats["rows_extracted"] != int(expected_rows):
        raise ValueError(f"batches hold {stats['rows_extracted']:,} rows, ClickHouse counted {int(expected_rows):,}")
    cands = merge_records(batches, cfg)
    log.info("merged %s batches: %s candidates from %s", count, len(cands), sum(len(b) for b in batches))
    evidences = [report.evidence_from(c, c["rank"]) for c in cands[: int(cfg["rank"]["top_k"])]]
    report.assert_no_raw_ids(evidences)
    started = min(m["started_utc"] for m in metas)
    n_seeds = sum(int(m["n_seeds"]) for m in metas)
    extra = {"batches": count, "batch_rows": max(int(m["stats"]["rows_extracted"]) for m in metas)}
    out.mkdir(parents=True, exist_ok=True)
    return main.finish(out, cfg, run_id, customer, started, t0, n_seeds, stats, evidences, len(cands), extra)


def cli(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="discovery.batches")
    sub = p.add_subparsers(dest="cmd", required=True)
    pp = sub.add_parser("plan")
    pp.add_argument("--hourly", required=True)
    pp.add_argument("--rows", type=int, required=True, help="rows in the window (the ClickHouse count)")
    pp.add_argument("--max-rows", type=int, required=True)
    pp.add_argument("--config")
    pm = sub.add_parser("merge")
    pm.add_argument("--batches", required=True)
    pm.add_argument("--count", type=int, required=True)
    pm.add_argument("--out", required=True)
    pm.add_argument("--config")
    pm.add_argument("--customer", default="customer")
    pm.add_argument("--run-id", required=True)
    pm.add_argument("--expected-rows", type=int)
    a = p.parse_args(argv)
    if a.cmd == "plan":
        hours = read_hourly(a.hourly)
        got = sum(n for _, n in hours)
        if got != a.rows:
            sys.exit(f"rows per hour add up to {got:,}, but the window has {a.rows:,}")
        try:
            batches = plan(hours, a.max_rows, seed_budget(settings.load(a.config), a.rows))
        except ValueError as e:
            sys.exit(str(e))
        for b in batches:
            print(f"{b.index}\t{utc(b.start_h)}\t{utc(b.end_h)}\t{b.rows}\t{b.seeds}")
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stdout)
    merge(Path(a.batches), a.count, Path(a.out), a.config, a.customer, a.run_id, a.expected_rows)
    return 0


if __name__ == "__main__":
    sys.exit(cli())
