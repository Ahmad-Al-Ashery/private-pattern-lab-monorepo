#!/usr/bin/env python3
"""Validate JSONL schema without loading PyTorch or downloading a model."""

import argparse
from collections import Counter
from pathlib import Path

from patternlab.aml.graphtoken.schema import load_jsonl


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+", help="JSONL files to validate")
    args = parser.parse_args()
    for raw_path in args.paths:
        path = Path(raw_path)
        examples = load_jsonl(path)
        edge_counts = [len(example.edges) for example in examples]
        labels = Counter(example.label for example in examples)
        tags = Counter(
            tag for example in examples if example.reason for tag in example.reason
        )
        updates = sum(1 for example in examples if example.updates)
        print(
            f"{path}: examples={len(examples)} labels={dict(labels)} "
            f"reason_tags={dict(tags)} updates={updates} "
            f"logical_edges=min:{min(edge_counts)} max:{max(edge_counts)}"
        )


if __name__ == "__main__":
    main()

