#!/usr/bin/env python3
"""Predict an account call.

The copied checkpoint is a 4-bit Qwen adapter, so it loads only when CUDA is
available. Without CUDA this writes the programmatic verdict already stored on
each input record and sets model_scored false. The source tree still requires CUDA.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _paths(args: argparse.Namespace) -> tuple[Path, Path, Path]:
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
    return checkpoint, input_path, output_path


def _cuda_available() -> bool:
    try:
        import torch
    except ImportError:
        return False
    return bool(torch.cuda.is_available())


def _write_programmatic(input_path: Path, output_path: Path) -> None:
    """CPU path: keep the rule verdict. No beneficiary table and no GPU model."""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with input_path.open(encoding="utf-8") as source, output_path.open("w", encoding="utf-8") as handle:
        for line in source:
            if not line.strip():
                continue
            record = json.loads(line)
            verdict = record.get("verdict") or {
                "call": "unknown",
                "marks": [],
                "score": None,
            }
            row = {
                "account_id": record.get("account_id"),
                "verdict": verdict,
                "model_scored": False,
            }
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def _predict_cuda(checkpoint: Path, input_path: Path, output_path: Path, batch_size: int) -> None:
    import torch

    from patternlab.mule.graphtoken.checkpoint import load_checkpoint
    from patternlab.mule.graphtoken.output import default_score, model_output, parse_generated_output
    from patternlab.mule.graphtoken.schema import load_jsonl
    from patternlab.mule.graphtoken.training import make_loader, move_batch, require_cuda

    device = require_cuda()
    model, call_to_id, stats, _metadata = load_checkpoint(checkpoint)
    id_to_call = {value: key for key, value in call_to_id.items()}
    examples = load_jsonl(input_path, require_call=False)
    loader = make_loader(
        examples,
        stats,
        call_to_id,
        batch_size,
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
                row = {
                    "account_id": account_id,
                    "verdict": model_output(call, marks, score),
                    "model_scored": True,
                }
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", default="models/best")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", default="predictions.jsonl")
    parser.add_argument("--batch-size", type=int, default=2)
    args = parser.parse_args()
    checkpoint, input_path, output_path = _paths(args)
    if not _cuda_available():
        _write_programmatic(input_path, output_path)
        return
    _predict_cuda(checkpoint, input_path, output_path, args.batch_size)


if __name__ == "__main__":
    main()
