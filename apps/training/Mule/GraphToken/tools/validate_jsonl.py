#!/usr/bin/env python3
"""Check account JSONL files without loading the language model."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from patternlab.mule.graphtoken.schema import SchemaError, parse_record


def validate(path: Path) -> dict[str, int]:
    counts: Counter[str] = Counter()
    rows = 0
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            text = line.strip()
            if not text:
                continue
            try:
                example = parse_record(json.loads(text))
            except (json.JSONDecodeError, SchemaError) as exc:
                raise SystemExit(f"{path}:{line_number}: {exc}") from exc
            counts[example.call or ""] += 1
            rows += 1
    print(f"{path}: rows={rows} calls={dict(counts)}")
    return {"rows": rows, **counts}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args()
    for raw in args.paths:
        validate(Path(raw))


if __name__ == "__main__":
    main()
