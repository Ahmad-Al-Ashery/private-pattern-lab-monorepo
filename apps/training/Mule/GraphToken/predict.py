#!/usr/bin/env python3
"""Predict an account call from the class head and marks from the generated JSON."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import torch

from patternlab.mule.graphtoken.checkpoint import load_checkpoint
from patternlab.mule.graphtoken.output import default_score, model_output, parse_generated_output
from patternlab.mule.graphtoken.schema import load_jsonl
from patternlab.mule.graphtoken.training import make_loader, move_batch, require_cuda


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", default="models/best")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", default="predictions.jsonl")
    parser.add_argument("--batch-size", type=int, default=2)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    checkpoint = Path(args.checkpoint)
    input_path = Path(args.input)
    output_path = Path(args.output)
    if not checkpoint.is_absolute():
        checkpoint = root / checkpoint
    if not input_path.is_absolute():
        input_path = root / input_path
    if not output_path.is_absolute():
        output_path = root / output_path

    device = require_cuda()
    model, call_to_id, stats, _metadata = load_checkpoint(checkpoint)
    id_to_call = {value: key for key, value in call_to_id.items()}
    examples = load_jsonl(input_path, require_call=False)
    loader = make_loader(
        examples,
        stats,
        call_to_id,
        args.batch_size,
        0,
        False,
        allow_unlabeled=True,
    )
    model.eval()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle, torch.no_grad():
        for batch in loader:
            moved = move_batch(batch, device)
            class_logits, generated = model.classify_and_generate(moved)
            class_ids = class_logits.argmax(dim=-1).cpu().tolist()
            for account_id, class_id, text in zip(batch["account_ids"], class_ids, generated):
                call = id_to_call[int(class_id)]
                try:
                    parsed = parse_generated_output(text)
                    marks = parsed["marks"]
                    score = float(parsed["score"])
                except (TypeError, ValueError):
                    marks = []
                    score = default_score(call)
                row = {"account_id": account_id, "verdict": model_output(call, marks, score)}
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
