"""Export the instruction-tuning view of the data as JSONL, one line per (analysed login, instruction).

    python -m tools.split_jsonl --folds 0 --negatives 2000 --instructions all

Writes ``data/jsonl/fold<k>/<part>.jsonl`` for the fold's train / val / test parts. The ``prompt`` field
shows a single ``<graph>`` marker; at training time it stands for the login's graph tokens. Useful to
review the prompts, to inspect class balance per part, or to feed the data to other LLM tooling.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import polars as pl

from patternlab.ato.gnn.sampling import fold_parts
from patternlab.ato.graphtoken.constants import CONFIG_PATH, DATA_DIR, INSTRUCTIONS, options, prompt_text
from patternlab.ato.graphtoken.schema import load_config

INSTRUCTION_SETS = {
    "original": lambda i: i.key == "orig",
    "train": lambda i: not i.held_out,
    "heldout": lambda i: i.held_out,
    "all": lambda i: True,
}


def select(ids: np.ndarray, labels: np.ndarray, negatives: int, rng: np.random.Generator) -> np.ndarray:
    """All positives of ``ids`` plus up to ``negatives`` random negatives (0 = all), sorted."""
    pos, neg = ids[labels[ids] == 1], ids[labels[ids] == 0]
    if negatives and negatives < len(neg):
        neg = rng.choice(neg, size=negatives, replace=False)
    return np.sort(np.concatenate([pos, neg]))


def lines(targets: pl.DataFrame, ids: np.ndarray, fold: int, part: str, instructions) -> list[dict]:
    rows = targets.select(pl.all().gather(ids)).to_dicts()
    out = []
    for row in rows:
        for ins in instructions:
            out.append({
                "target": row["target"],
                "row_id": row["row_id"],
                "user": row["user"],
                "fold": fold,
                "part": part,
                "label": row["label"],
                "scenario": row["scenario"],
                "instruction": ins.key,
                "kind": ins.kind,
                "held_out": ins.held_out,
                "prompt": prompt_text(ins),
                "options": list(options(ins)) if ins.kind != "random" else [],
                "answer": ins.ato_word if row["label"] == 1 else ins.benign_word,
            })
    return out


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=CONFIG_PATH)
    p.add_argument("--set", dest="overrides", action="append", default=[], metavar="KEY=VALUE")
    p.add_argument("--out", type=Path, default=DATA_DIR / "jsonl")
    p.add_argument("--folds", type=int, nargs="+", help="default: all folds")
    p.add_argument("--parts", nargs="+", choices=("train", "val", "test"), default=["train", "val", "test"])
    p.add_argument("--negatives", type=int, default=2000, help="benign logins per part (0 = all)")
    p.add_argument("--instructions", choices=sorted(INSTRUCTION_SETS), default="all")
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args(argv)

    cfg = load_config(args.config, args.overrides)
    context = cfg.path(cfg.data.context_dir)
    targets = pl.read_parquet(context / "targets.parquet")
    n_folds = json.loads((context / "meta.json").read_text())["n_folds"]
    labels = targets["label"].to_numpy()
    fold, inner_val = targets["fold"].to_numpy(), targets["inner_val"].to_numpy()
    chosen = [i for i in INSTRUCTIONS if INSTRUCTION_SETS[args.instructions](i)]
    rng = np.random.default_rng(args.seed)

    for k in args.folds or range(n_folds):
        parts = fold_parts(fold, inner_val, k)
        for part in args.parts:
            ids = select(parts[part], labels, args.negatives, rng)
            path = args.out / f"fold{k}" / f"{part}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w") as f:
                for line in lines(targets, ids, k, part, chosen):
                    f.write(json.dumps(line) + "\n")
            print(f"{path}: {len(ids)} logins ({int(labels[ids].sum())} ATO) x {len(chosen)} instructions")


if __name__ == "__main__":
    main()
