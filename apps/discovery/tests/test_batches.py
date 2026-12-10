"""Time batches: the plan fits the memory limit, each batch only extracts its own slice, the
batch and merge Jobs are sane, and a batched run still finds the planted patterns."""

import json
from argparse import Namespace

import polars as pl
import pytest
import yaml

from discovery import batches, job, main, settings, sql
from tests import synth

H0 = 482_136  # 2025-01-01 00:00 UTC in unix hours


def test_plan_fits_max_rows_and_covers_every_hour():
    hours = [(H0 + i, 100 + (i % 7) * 40) for i in range(0, 300, 2)]  # gaps between hours
    total = sum(n for _, n in hours)
    plan = batches.plan(hours, max_rows=5_000, total_seeds=40)
    assert sum(b.rows for b in plan) == total
    assert all(b.rows <= 5_000 for b in plan)
    assert plan[0].start_h == hours[0][0] and plan[-1].end_h == hours[-1][0] + 1
    assert all(a.end_h == b.start_h for a, b in zip(plan, plan[1:]))  # contiguous, no hour lost
    for b in plan:
        assert sum(n for h, n in hours if b.start_h <= h < b.end_h) == b.rows
    assert [b.index for b in plan] == list(range(1, len(plan) + 1))
    assert 40 <= sum(b.seeds for b in plan) <= 40 + len(plan)


def test_plan_folds_a_small_tail_into_the_last_batch():
    plan = batches.plan([(H0, 900), (H0 + 1, 900), (H0 + 2, 50)], max_rows=1_000, total_seeds=10)
    assert [b.rows for b in plan] == [900, 950]
    plan = batches.plan([(H0, 600), (H0 + 1, 50)], max_rows=1_000, total_seeds=10)
    assert [b.rows for b in plan] == [650]


def test_plan_stops_when_one_hour_does_not_fit():
    with pytest.raises(ValueError, match="raise JOB_MEMORY"):
        batches.plan([(H0, 10), (H0 + 1, 2_000)], max_rows=1_000, total_seeds=5)


def test_seed_budget_matches_the_unbatched_gate():
    cfg = settings.load()
    assert batches.seed_budget(cfg, 12_307_591) == cfg["gate"]["max_seeds"]
    assert batches.seed_budget(cfg, 1_000) == cfg["gate"]["min_seeds"]
    assert batches.seed_budget(cfg, 20) == 20


def test_batch_sql_only_reads_its_slice():
    cfg = settings.load()
    q = sql.extract_sql(cfg, ["id", "txn_timestamp"], b"k", True, "2025-01-08 13:00:00", "2025-01-15 02:00:00")
    assert "txn_timestamp >= toDateTime64('2025-01-08 13:00:00', 3, 'UTC')" in q
    assert "txn_timestamp <  toDateTime64('2025-01-15 02:00:00', 3, 'UTC')" in q
    assert "toDateTime64('2025-01-01 00:00:00', 3, 'UTC')" in q  # the window bounds stay
    c = sql.count_sql(cfg, True, "2025-01-08 13:00:00", "2025-01-15 02:00:00")
    assert "FINAL" in c and "2025-01-08 13:00:00" in c
    h = sql.hourly_sql(cfg, True)
    assert "toStartOfHour(txn_timestamp, 'UTC')" in h and "GROUP BY h" in h and "FINAL" in h
    with pytest.raises(ValueError, match="bad batch bound"):
        sql.extract_sql(cfg, ["id"], b"k", False, "2025-01-08'; DROP TABLE x; --", None)


def test_batch_and_merge_jobs():
    common = dict(run_id="20261209-001711-czup", namespace="default", node="n1", uid=1000, gid=1000,
                  image="python:3.12-slim", cpu="2", memory="4Gi", timeout="3h",
                  run_dir="/apps/discovery-report/20261209-001711-czup", customer="x")
    b = yaml.safe_load(job.render(**common, expected_rows=880_000, mode="batch", batch=3, seeds=290))
    m = yaml.safe_load(job.render(**common, expected_rows=12_307_591, mode="merge", batches=14))
    assert b["metadata"]["name"] == "discovery-20261209-001711-czup-b3" == job.job_name(common["run_id"], "batch", 3)
    assert m["metadata"]["name"] == "discovery-20261209-001711-czup-merge"
    for d in (b, m):
        c = d["spec"]["template"]["spec"]["containers"][0]
        assert c["resources"]["limits"] == {"cpu": "2", "memory": "4Gi"}
        assert "nice -n 10" in c["args"][0]
    bc = b["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in bc["env"]}
    assert env["BATCH"] == "3" and env["SEEDS"] == "290" and env["EXPECTED_ROWS"] == "880000"
    assert '--csv "/work/in/batch-$BATCH.csv"' in bc["args"][0] and "--batch" in bc["args"][0]
    assert "discovery.batches merge" in m["spec"]["template"]["spec"]["containers"][0]["args"][0]
    with pytest.raises(ValueError):
        job.render(**common, expected_rows=1, mode="batch", batch=0, seeds=1)
    with pytest.raises(ValueError):
        job.render(**common, expected_rows=1, mode="rm -rf /")


def _rec(cid, template, accounts, money, first_ms, score=1.0):
    names = {a: [money / len(accounts), money / len(accounts), 1, 1] for a in accounts}
    flows = [[accounts[i], accounts[i + 1], 1, money / len(accounts), first_ms, first_ms] for i in range(len(accounts) - 1)]
    return {
        "candidate_id": cid, "template": template, "distance": 0.0, "cycle": False, "seed_score": score,
        "rank_score": 0.0, "reasons": [f"reason {cid}"], "n_seeds": 1, "money": money,
        "n_txn": len(flows), "first_ms": first_ms, "last_ms": first_ms, "accounts": names, "flows": flows,
        "examples": [[f[0], f[1], f[3], f[4]] for f in flows],
    }


def test_merge_joins_the_same_shape_across_batches_only():
    cfg = settings.load()
    acc = [f"ACCOUNT:{i:064X}" for i in range(10)]
    a = _rec("CA", "chain", acc[0:4], 400.0, 1_000, score=2.0)
    c = _rec("CC", "chain", [acc[0], acc[1], acc[9]], 30.0, 1_500)      # same batch as a
    b = _rec("CB", "chain", acc[2:6], 600.0, 9_000)                     # shares acc 2, 3 with a
    s = _rec("CS", "star", acc[0:6], 50.0, 9_500)                       # other shape: stays apart
    cands = batches.merge_records([[a, c], [b, s]], cfg)
    by = {x["template"]: x for x in cands}
    joined = by["chain"]
    assert sorted(joined["accounts"]) == acc[0:6]
    assert joined["money"] == 1_000.0 and joined["n_txn"] == 6 and joined["n_seeds"] == 2
    assert joined["first_ms"] == 1_000 and joined["last_ms"] == 9_000
    assert joined["seed_score"] == 2.0 and joined["reasons"] == ["reason CA"]
    assert joined["accounts"][acc[2]] == [100.0 + 150.0, 100.0 + 150.0, 2, 2]
    assert by["star"]["candidate_id"] == "CS"
    assert all(x["candidate_id"] != "CC" for x in cands)  # 3 accounts < rank.min_accounts
    assert [x["rank"] for x in cands] == list(range(1, len(cands) + 1))


def test_batched_run_finds_planted_patterns(tmp_path):
    csv = tmp_path / "transactions.csv"
    planted = synth.make(csv)
    rows = pl.read_csv(csv, infer_schema=False)
    cuts = ["2026-01-31 00:00:00", "2026-02-25 00:00:00"]  # smurf split on 10 Feb, cycle 2-4 Mar
    parts = [
        rows.filter(pl.col("txn_timestamp") < cuts[0]),
        rows.filter((pl.col("txn_timestamp") >= cuts[0]) & (pl.col("txn_timestamp") < cuts[1])),
        rows.filter(pl.col("txn_timestamp") >= cuts[1]),
    ]
    cfg = settings.load()
    budget = batches.seed_budget(cfg, len(rows))
    bdir = tmp_path / "batches"
    for k, part in enumerate(parts, 1):
        path = tmp_path / f"batch-{k}.csv"
        part.write_csv(path)
        seeds = max(1, -(-budget * len(part) // len(rows)))
        main.run(Namespace(csv=str(path), out=str(bdir / str(k)), work=str(tmp_path / f"cache-{k}"), config=None,
                           customer="planted", run_id="b", expected_rows=len(part), workers=1, batch=True,
                           seeds=seeds))
        assert (bdir / str(k) / "batch.json").exists()
        assert not (bdir / str(k) / "report.md").exists()

    out = tmp_path / "out"
    meta = batches.merge(bdir, 3, out, None, "planted", "merged", expected_rows=len(rows))
    assert meta["batches"] == 3 and meta["stats"]["rows_extracted"] == len(rows)
    cands = pl.read_parquet(out / "candidates.parquet").sort("rank")
    top3 = {}
    for r in cands.head(3).iter_rows(named=True):
        top3.setdefault(r["shape"], r)
    assert {"smurf_split", "cycle"} <= set(top3), cands.select("rank", "shape", "accounts", "money_involved")
    ev_smurf = json.loads((out / "evidence" / f"{top3['smurf_split']['candidate_id']}.json").read_text())
    ev_cycle = json.loads((out / "evidence" / f"{top3['cycle']['candidate_id']}.json").read_text())
    assert planted["smurf"][0] in {a["account"] for a in ev_smurf["accounts"]}
    assert set(planted["cycle"]) <= {a["account"] for a in ev_cycle["accounts"]}

    report = (out / "report.md").read_text()
    assert "| Processed in | 3 time batches" in report
    assert f"| Rows extracted | {len(rows):,} |" in report
    blobs = [report, *(p.read_text() for p in (out / "evidence").glob("*.json"))]
    for raw in planted["raw"]:
        assert all(raw not in b for b in blobs)

    again = batches.merge(bdir, 3, tmp_path / "out2", None, "planted", "merged")
    assert again["top3"] == meta["top3"]
    with pytest.raises(ValueError, match="batches without results: 4"):
        batches.merge(bdir, 4, tmp_path / "out3", None, "planted", "merged")
