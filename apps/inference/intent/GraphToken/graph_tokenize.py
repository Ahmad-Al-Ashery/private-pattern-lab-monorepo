#!/usr/bin/env python3
"""CPU graph tokenization for llama.cpp. No training, no HF, no CUDA."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from patternlab.aml.graphtoken.constants import FEATURE_NAMES, FEATURE_WINDOWS, feature_window
from patternlab.aml.graphtoken.features import FeatureStats, transform_feature
from patternlab.aml.graphtoken.schema import LogicalEdge, ParsedExample, SchemaError, parse_record


def _load_stats(path: Path | None) -> FeatureStats | None:
    if path is None:
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if "feature_stats" in data:
        data = data["feature_stats"]
    return FeatureStats(**data)


def _synthesize_chain(record: dict[str, Any]) -> None:
    inp = record.get("input")
    if not isinstance(inp, dict):
        return
    tx = inp.get("tx")
    if not isinstance(tx, dict):
        return
    chain = tx.get("inflow_chain")
    if isinstance(chain, list) and chain:
        return
    payer = str(record.get("payer_account_number") or record.get("entity_id") or "")
    payee = str(record.get("payee_account_number") or "")
    amount = tx.get("amount", 0.0)
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        amount = 0.0
    if not payer:
        return
    child = payee or payer
    tx["inflow_chain"] = [[payer, [[child, 0, amount, 0.0, []]]]]
    if payee and payer:
        inp["target_edge"] = {"source": payer, "destination": payee}


def _edge_payload(edge: LogicalEdge) -> dict[str, Any]:
    return {
        "source": edge.source,
        "destination": edge.destination,
        "seconds_from_target": edge.seconds_from_target,
        "source_to_destination_amount": edge.source_to_destination_amount,
        "destination_to_source_amount": edge.destination_to_source_amount,
        "depth": edge.depth,
        "is_target": edge.is_target,
    }


def _node_payload(example: ParsedExample, node: str) -> dict[str, Any]:
    return {
        "id": node,
        "is_customer": node.startswith("C"),
        "is_merchant": node.startswith("M"),
        "is_target_sender": node == example.target_source,
        "is_target_receiver": node == example.target_destination,
    }


def graph_tokens(
    example: ParsedExample, stats: FeatureStats | None = None
) -> dict[str, Any]:
    windows: dict[str, dict[str, float]] = {window: {} for window in FEATURE_WINDOWS}
    for name in FEATURE_NAMES:
        raw = example.tx_features.get(name)
        has = raw is not None and math.isfinite(float(raw))
        transformed = transform_feature(name, float(raw) if has else 0.0)
        windows[feature_window(name)][name] = round(transformed, 6)
    if stats is not None:
        normalized, _mask = stats.encode(example.tx_features)
        for name, value in zip(FEATURE_NAMES, normalized.tolist()):
            windows[feature_window(name)][name] = round(float(value), 6)
    return {
        "nodes": [_node_payload(example, node) for node in example.nodes],
        "edges": [_edge_payload(edge) for edge in example.edges],
        "feature_windows": windows,
        "trigger": {
            "type": example.trigger_type,
            "category": example.trigger_category,
        },
        "target": {
            "source": example.target_source,
            "destination": example.target_destination,
        },
    }


def tokenize_record(
    record: dict[str, Any], stats: FeatureStats | None = None
) -> dict[str, Any]:
    _synthesize_chain(record)
    example = parse_record(record, require_label=False)
    out = dict(record)
    out["graph_tokens"] = graph_tokens(example, stats)
    return out


def tokenize_jsonl(
    input_path: Path,
    output_path: Path,
    *,
    metadata: Path | None = None,
) -> int:
    stats = _load_stats(metadata)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    skipped = 0
    with input_path.open(encoding="utf-8") as src, output_path.open(
        "w", encoding="utf-8"
    ) as dest:
        for line_number, line in enumerate(src, 1):
            if not line.strip():
                continue
            record = json.loads(line)
            try:
                tokenized = tokenize_record(record, stats)
            except (SchemaError, TypeError, ValueError) as exc:
                skipped += 1
                sys.stderr.write(f"{input_path}:{line_number}: skip: {exc}\n")
                continue
            dest.write(
                json.dumps(tokenized, ensure_ascii=False, separators=(",", ":"))
                + "\n"
            )
            written += 1
    if written == 0:
        raise SystemExit(f"{input_path} produced no graph-token records")
    print(f"wrote {written} graph-token records to {output_path} (skipped {skipped})")
    return written


def main() -> None:
    parser = argparse.ArgumentParser(
        description="CPU graph tokenization for llama.cpp prompts."
    )
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--metadata",
        type=Path,
        default=None,
        help="Optional models/best/metadata.json for feature z-scores.",
    )
    args = parser.parse_args()
    tokenize_jsonl(args.input, args.output, metadata=args.metadata)


if __name__ == "__main__":
    main()
