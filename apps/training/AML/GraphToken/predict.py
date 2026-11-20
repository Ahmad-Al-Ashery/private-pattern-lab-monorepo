#!/usr/bin/env python3
"""Predict label, reason, confidence, and optional updates for JSONL records."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

import torch

from patternlab.aml.graphtoken.checkpoint import load_checkpoint
from patternlab.aml.graphtoken.constants import BENIGN_LABELS
from patternlab.aml.graphtoken.output import build_updates, default_confidence, model_output, parse_generated_output
from patternlab.aml.graphtoken.schema import load_jsonl
from patternlab.aml.graphtoken.training import make_loader, move_batch, require_cuda


def _prediction_row(
    trigger_id: str,
    label: str,
    generated_text: str,
    prior_aml_ids: list[str],
) -> dict:
    try:
        parsed = parse_generated_output(generated_text)
        reason = parsed["reason"]
        confidence = float(parsed["confidence"])
    except (TypeError, ValueError):
        reason = []
        confidence = default_confidence(label)
    updates = build_updates(prior_aml_ids, label, confidence)
    row = {"trigger_id": trigger_id, **model_output(label, reason, confidence, updates)}
    return row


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
    model, label_to_id, stats, vocabs, _ = load_checkpoint(checkpoint)
    id_to_label = {value: key for key, value in label_to_id.items()}
    examples = load_jsonl(input_path, require_label=False)
    loader = make_loader(
        examples,
        stats,
        vocabs,
        label_to_id,
        args.batch_size,
        0,
        False,
        allow_unlabeled=True,
    )
    model.eval()
    history: dict[str, list[str]] = defaultdict(list)
    rows = []
    with torch.no_grad():
        for batch in loader:
            trigger_ids = batch["trigger_ids"]
            entity_ids = batch["entity_ids"]
            moved = move_batch(batch, device)
            class_logits, generated = model.classify_and_generate(moved)
            class_ids = class_logits.argmax(dim=-1).cpu().tolist()
            for trigger_id, entity_id, class_id, text in zip(
                trigger_ids, entity_ids, class_ids, generated
            ):
                label = id_to_label[class_id]
                row = _prediction_row(trigger_id, label, text, history[entity_id])
                rows.append(row)
                if label not in BENIGN_LABELS:
                    history[entity_id].append(trigger_id)
    with output_path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(f"wrote {len(rows)} predictions to {output_path}")


if __name__ == "__main__":
    main()
