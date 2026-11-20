"""Validate exported instruction JSONL files (see tools/split_jsonl.py) against the instruction bank and
the graph context: field types, prompts, answers, labels, and that no account leaks across parts.

    python -m tools.validate_jsonl                # every file under data/jsonl
    python -m tools.validate_jsonl data/jsonl/fold0/test.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import polars as pl

from patternlab.ato.graphtoken.constants import CONFIG_PATH, DATA_DIR, GRAPH_TOKEN, INSTRUCTION_BY_KEY, options, prompt_text
from patternlab.ato.graphtoken.schema import load_config

FIELDS = {
    "target": int, "row_id": int, "user": int, "fold": int, "part": str, "label": int, "scenario": (str, type(None)),
    "instruction": str, "kind": str, "held_out": bool, "prompt": str, "options": list, "answer": str,
}


def check_line(line: dict, truth: dict | None) -> list[str]:
    errors = [f"{k}: expected {t}" for k, t in FIELDS.items() if not isinstance(line.get(k), t)]
    if errors:
        return errors
    ins = INSTRUCTION_BY_KEY.get(line["instruction"])
    if ins is None:
        return [f"unknown instruction {line['instruction']!r}"]
    if (line["kind"], line["held_out"]) != (ins.kind, ins.held_out):
        errors.append("kind / held_out do not match the instruction bank")
    if line["prompt"] != prompt_text(ins) or line["prompt"].count(GRAPH_TOKEN) != 1:
        errors.append("prompt differs from the instruction bank rendering")
    if ins.kind != "random" and line["options"] != list(options(ins)):
        errors.append("options differ from the instruction bank")
    if line["answer"] != (ins.ato_word if line["label"] == 1 else ins.benign_word):
        errors.append("answer does not match label and instruction")
    if line["label"] not in (0, 1):
        errors.append("label must be 0 or 1")
    if truth is not None:
        for key in ("row_id", "user", "label", "fold" if line["part"] == "test" else None):
            if key and truth[key] != line[key]:
                errors.append(f"{key} differs from the context")
        expected = "test" if truth["fold"] == line["fold"] else ("val" if truth["inner_val"] else "train")
        if expected != line["part"]:
            errors.append(f"login belongs to part {expected!r} of fold {line['fold']}, not {line['part']!r}")
    return errors


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("paths", nargs="*", type=Path, default=[DATA_DIR / "jsonl"])
    p.add_argument("--config", type=Path, default=CONFIG_PATH)
    p.add_argument("--no-context", action="store_true", help="skip the cross-check against targets.parquet")
    args = p.parse_args(argv)

    files = sorted(f for path in args.paths for f in ([path] if path.is_file() else path.rglob("*.jsonl")))
    if not files:
        sys.exit(f"no JSONL files under {args.paths}")
    truth = None
    if not args.no_context:
        cfg = load_config(args.config)
        targets = pl.read_parquet(cfg.path(cfg.data.context_dir) / "targets.parquet")
        truth = {r["target"]: r for r in targets.select("target", "row_id", "user", "label", "fold", "inner_val").iter_rows(named=True)}

    users = defaultdict(set)  # (fold, part) -> users
    n_lines, problems = 0, []
    for file in files:
        for number, raw in enumerate(file.open(), 1):
            n_lines += 1
            try:
                line = json.loads(raw)
            except json.JSONDecodeError as exc:
                problems.append(f"{file}:{number}: invalid JSON ({exc})")
                continue
            for error in check_line(line, truth.get(line.get("target")) if truth else None):
                problems.append(f"{file}:{number}: {error}")
            if isinstance(line.get("user"), int):
                users[(line["fold"], line["part"])].add(line["user"])
    for fold in sorted({f for f, _ in users}):
        for a, b in (("train", "test"), ("val", "test"), ("train", "val")):
            shared = users[(fold, a)] & users[(fold, b)]
            if shared:
                problems.append(f"fold {fold}: {len(shared)} accounts appear in both {a} and {b}")

    print(f"{len(files)} files, {n_lines} lines, {len(problems)} problems")
    for problem in problems[:20]:
        print("  " + problem)
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
