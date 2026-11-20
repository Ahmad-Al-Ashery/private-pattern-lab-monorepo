#!/usr/bin/env python3
"""Evaluate label metrics only for a saved checkpoint."""

import argparse
import json
from pathlib import Path

from patternlab.aml.graphtoken.checkpoint import load_checkpoint
from patternlab.aml.graphtoken.training import evaluate_loader, make_loader, require_cuda
from patternlab.aml.graphtoken.schema import load_jsonl


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint", default="models/best")
    parser.add_argument("--data", default="data/test.jsonl")
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--num-workers", type=int, default=2)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    checkpoint = Path(args.checkpoint)
    data_path = Path(args.data)
    if not checkpoint.is_absolute():
        checkpoint = root / checkpoint
    if not data_path.is_absolute():
        data_path = root / data_path

    device = require_cuda()
    model, label_to_id, stats, vocabs, _ = load_checkpoint(checkpoint)
    examples = load_jsonl(data_path)
    loader = make_loader(
        examples, stats, vocabs, label_to_id, args.batch_size, args.num_workers, False
    )
    metrics = evaluate_loader(model, loader, device)
    print(json.dumps(metrics, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()

