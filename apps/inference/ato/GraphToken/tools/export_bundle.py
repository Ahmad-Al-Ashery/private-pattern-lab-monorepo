#!/usr/bin/env python3
"""Pack one trained fold of the graphToken project into the production model directory.

    python ato/GraphToken/tools/export_bundle.py \
        --project /path/to/ATO/gnn2/graphToken --fold 0 --select last \
        --out ato/inference/models/ato-graphtoken

Copies, without training anything:
  adapter/ tokenizer/ structured_modules.safetensors metadata.json   the checkpoint as trained
  context_meta.json        data/context/meta.json (feature mean/std, RTT stats, windows, embed_vocab)
  vocab/{browser,os,device}.parquet   the training top-k values that have an identity embedding
  calibration.json         Platt a, b of this fold, fitted on its val rows of models/scores.parquet exactly
                           as graphtoken.output.calibrate_folds does (skipped when scores.parquet is missing)
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

CHECKPOINT_FILES = ("adapter", "tokenizer", "structured_modules.safetensors", "metadata.json")
EMBEDDED = ("browser", "os", "device")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", type=Path, required=True, help="graphToken training project root")
    p.add_argument("--fold", type=int, default=0)
    p.add_argument("--select", choices=("last", "best"), default="last")
    p.add_argument("--checkpoint", type=Path, help="checkpoint dir (default <project>/models/fold<k>/<select>)")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)

    project = args.project.resolve()
    import numpy as np
    import polars as pl

    from patternlab.ato.gnn.metrics import PlattCalibrator

    checkpoint = args.checkpoint or project / "models" / f"fold{args.fold}" / args.select
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    for name in CHECKPOINT_FILES:
        src, dst = checkpoint / name, out / name
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)

    meta = json.loads((project / "data" / "context" / "meta.json").read_text())
    trained = json.loads((checkpoint / "metadata.json").read_text())
    if [n for n in meta["feature_names"] if trained["config"]["data"]["use_attack_ip"] or "attack" not in n] != trained["feature_names"]:
        raise ValueError(f"{checkpoint} was trained on different features than {project}/data/context")
    (out / "context_meta.json").write_text(json.dumps(meta, indent=2))

    store = Path(meta["store"])
    store = store if store.is_absolute() else project / store
    (out / "vocab").mkdir(exist_ok=True)
    for name in EMBEDDED:
        k = int(meta["embed_vocab"][name])
        vocab = pl.read_parquet(store / "vocab" / f"{name}.parquet").filter(pl.col("code") < k)
        vocab.with_columns(pl.col("value").cast(pl.String)).write_parquet(out / "vocab" / f"{name}.parquet")

    scores_path = project / "models" / "scores.parquet"
    if scores_path.exists():
        rows = pl.read_parquet(scores_path).filter(
            (pl.col("variant") == "original") & (pl.col("part") == "val") & (pl.col("fold") == trained["fold"])
        )
        cal = PlattCalibrator().fit(rows["score"].to_numpy(), rows["label"].to_numpy())
        (out / "calibration.json").write_text(json.dumps(
            {"a": cal.a, "b": cal.b, "fold": trained["fold"], "n_val": rows.height,
             "n_val_ato": int(np.sum(rows["label"].to_numpy()))}, indent=2))
        print(f"calibration a={cal.a:.4f} b={cal.b:.4f} from {rows.height} val rows")
    else:
        print(f"{scores_path} missing: no calibration.json (run evaluate.py in the project first)")
    print(f"bundle -> {out}")


if __name__ == "__main__":
    main()
