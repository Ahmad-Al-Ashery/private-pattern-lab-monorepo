"""PRD unit test: a planted smurf split and a planted cycle both rank in the top 3, the
evidence names the planted accounts, no raw id appears anywhere, and a rerun gives the
same top 3."""

import json
from argparse import Namespace
from pathlib import Path

import polars as pl

from discovery import main
from tests import synth


def _run(tmp: Path, csv: Path, name: str) -> dict:
    out = tmp / name
    args = Namespace(csv=str(csv), out=str(out), work=str(tmp / "work"), config=None, customer="planted",
                     run_id=name, expected_rows=None, workers=1)
    meta = main.run(args)
    return {"meta": meta, "out": out}


def test_planted_patterns_rank_top3(tmp_path):
    csv = tmp_path / "transactions.csv"
    planted = synth.make(csv)
    first = _run(tmp_path, csv, "run1")
    out = first["out"]

    cands = pl.read_parquet(out / "candidates.parquet").sort("rank")
    top3 = cands.head(3)
    shapes = top3["shape"].to_list()
    assert "smurf_split" in shapes, cands.select("rank", "shape", "accounts", "money_involved")
    assert "cycle" in shapes, cands.select("rank", "shape", "accounts", "money_involved")

    by_shape = {r["shape"]: r for r in top3.iter_rows(named=True)}
    ev_smurf = json.loads((out / "evidence" / f"{by_shape['smurf_split']['candidate_id']}.json").read_text())
    ev_cycle = json.loads((out / "evidence" / f"{by_shape['cycle']['candidate_id']}.json").read_text())
    smurf_accounts = {a["account"] for a in ev_smurf["accounts"]}
    cycle_accounts = {a["account"] for a in ev_cycle["accounts"]}
    assert planted["smurf"][0] in smurf_accounts  # the splitting account
    assert len(smurf_accounts & set(planted["smurf"][1:])) >= 4
    assert set(planted["cycle"]) <= cycle_accounts
    assert len(ev_smurf["accounts"]) >= 5 and len(ev_cycle["accounts"]) >= 5

    # no raw identifier anywhere in the outputs
    blobs = [(out / "report.md").read_text()]
    blobs += [p.read_text() for p in (out / "evidence").glob("*.json")]
    blobs.append(str(cands.to_dicts()))
    for raw in planted["raw"]:
        for b in blobs:
            assert raw not in b

    report = (out / "report.md").read_text()
    assert "Precision: ____ of" in report
    for word in ("GAT", "PR-AUC", "GNN"):
        assert word not in report

    # PRD W2: a second run of the saved config gives the same top 3
    second = _run(tmp_path, csv, "run2")
    assert second["meta"]["top3"] == first["meta"]["top3"]
