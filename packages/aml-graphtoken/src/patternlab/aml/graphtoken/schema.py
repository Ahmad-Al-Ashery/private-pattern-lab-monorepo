"""JSONL parsing, mirrored-edge deduplication, and target-edge resolution."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .output import normalize_reason_tags


@dataclass(frozen=True)
class LogicalEdge:
    source: str
    destination: str
    seconds_from_target: float
    source_to_destination_amount: float
    destination_to_source_amount: float
    depth: int
    external_id: str | None = None
    is_target: bool = False


@dataclass(frozen=True)
class ParsedExample:
    source_name: str
    entity_id: str
    trigger_id: str
    tx_features: dict[str, float]
    trigger_type: str
    trigger_category: str
    label: str | None
    reason: tuple[str, ...] | None
    confidence: float | None
    updates: dict[str, float] | None
    target_source: str
    target_destination: str
    nodes: tuple[str, ...]
    edges: tuple[LogicalEdge, ...]


class SchemaError(ValueError):
    pass


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaError(f"{field} must be numeric, got {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise SchemaError(f"{field} must be finite")
    return value


def _canonical_edge(
    parent: str,
    child: str,
    seconds: float,
    forward: float,
    reverse: float,
    depth: int,
    external_id: str | None,
) -> LogicalEdge:
    if parent <= child:
        return LogicalEdge(parent, child, seconds, forward, reverse, depth, external_id)
    return LogicalEdge(child, parent, seconds, reverse, forward, depth, external_id)


def _decode_child(
    raw: Any, location: str
) -> tuple[str, float, float, float, list, str | None]:
    if isinstance(raw, dict):
        child = str(raw.get("node", raw.get("entity_id", "")))
        seconds = _number(
            raw.get("seconds_from_target"), f"{location}.seconds_from_target"
        )
        forward = _number(
            raw.get("parent_to_child_amount"), f"{location}.parent_to_child_amount"
        )
        reverse = _number(
            raw.get("child_to_parent_amount"), f"{location}.child_to_parent_amount"
        )
        children = raw.get("children", [])
        external_id = raw.get("edge_id")
    elif isinstance(raw, list) and len(raw) in (5, 6):
        child = str(raw[0])
        seconds = _number(raw[1], f"{location}[1]")
        forward = _number(raw[2], f"{location}[2]")
        reverse = _number(raw[3], f"{location}[3]")
        children = raw[4]
        external_id = raw[5] if len(raw) == 6 else None
    else:
        raise SchemaError(
            f"{location} must be a five/six-item legacy list or an extended edge object"
        )
    if not child:
        raise SchemaError(f"{location} has an empty child node")
    if not isinstance(children, list):
        raise SchemaError(f"{location}.children must be a list")
    return (
        child,
        seconds,
        forward,
        reverse,
        children,
        str(external_id) if external_id else None,
    )


def _walk_tree(
    parent: str,
    children: list,
    depth: int,
    edges: dict[tuple, LogicalEdge],
    nodes: set[str],
    ancestry: frozenset[str],
) -> None:
    for index, raw in enumerate(children):
        child, seconds, forward, reverse, grandchildren, external_id = _decode_child(
            raw, f"inflow_chain[{parent}][{index}]"
        )
        nodes.add(child)
        edge = _canonical_edge(
            parent, child, seconds, forward, reverse, depth, external_id
        )
        signature = (
            edge.source,
            edge.destination,
            round(edge.seconds_from_target, 6),
            round(edge.source_to_destination_amount, 6),
            round(edge.destination_to_source_amount, 6),
        )
        previous = edges.get(signature)
        if previous is None or edge.depth < previous.depth:
            edges[signature] = edge
        if child in ancestry:
            continue
        _walk_tree(child, grandchildren, depth + 1, edges, nodes, ancestry | {child})


def _resolve_target(
    record_input: dict,
    entity_id: str,
    target_amount: float,
    edges: list[LogicalEdge],
) -> tuple[int, str, str]:
    explicit = record_input.get("target_edge")
    if explicit is not None:
        if not isinstance(explicit, dict):
            raise SchemaError("input.target_edge must be an object")
        wanted_id = explicit.get("edge_id")
        wanted_source = explicit.get("source")
        wanted_destination = explicit.get("destination")
        matches = []
        for index, edge in enumerate(edges):
            id_match = wanted_id is not None and edge.external_id == str(wanted_id)
            pair_match = (
                wanted_source is not None
                and wanted_destination is not None
                and {edge.source, edge.destination}
                == {str(wanted_source), str(wanted_destination)}
            )
            if id_match or pair_match:
                matches.append(index)
        if len(matches) != 1:
            raise SchemaError(
                f"input.target_edge resolved to {len(matches)} logical edges; expected one"
            )
        if wanted_source is None or wanted_destination is None:
            edge = edges[matches[0]]
            if math.isclose(
                edge.source_to_destination_amount,
                target_amount,
                rel_tol=1e-4,
                abs_tol=0.01,
            ):
                wanted_source, wanted_destination = edge.source, edge.destination
            elif math.isclose(
                edge.destination_to_source_amount,
                target_amount,
                rel_tol=1e-4,
                abs_tol=0.01,
            ):
                wanted_source, wanted_destination = edge.destination, edge.source
            else:
                raise SchemaError(
                    "target_edge with only edge_id also needs source/destination when direction is ambiguous"
                )
        return matches[0], str(wanted_source), str(wanted_destination)

    candidates: list[tuple[int, str, str]] = []
    for index, edge in enumerate(edges):
        if not math.isclose(edge.seconds_from_target, 0.0, abs_tol=1e-6):
            continue
        if math.isclose(
            edge.source_to_destination_amount, target_amount, rel_tol=1e-4, abs_tol=0.01
        ):
            candidates.append((index, edge.source, edge.destination))
        if math.isclose(
            edge.destination_to_source_amount, target_amount, rel_tol=1e-4, abs_tol=0.01
        ):
            candidates.append((index, edge.destination, edge.source))
    entity_candidates = [
        candidate for candidate in candidates if entity_id in candidate[1:]
    ]
    if len(entity_candidates) == 1:
        return entity_candidates[0]
    if len(candidates) == 1:
        return candidates[0]
    # Rounded graph amounts can put both directions within the tolerance.
    # Prefer the closest amount, preserving the preference for this entity.
    ranked = []
    for candidate in entity_candidates or candidates:
        index, source, destination = candidate
        edge = edges[index]
        amount = (
            edge.source_to_destination_amount
            if (source, destination) == (edge.source, edge.destination)
            else edge.destination_to_source_amount
        )
        ranked.append((abs(amount - target_amount), candidate))
    ranked.sort(key=lambda item: item[0])
    if not ranked:
        raise SchemaError(
            "Could not infer exactly one target edge. Add input.target_edge with source and destination."
        )
    remaining = [
        item[1]
        for item in ranked
        if math.isclose(item[0], ranked[0][0], rel_tol=1e-9, abs_tol=1e-12)
    ]
    if len(remaining) == 1:
        return remaining[0]
    if len({candidate[0] for candidate in remaining}) == 1:
        index = remaining[0][0]
        edge = edges[index]
        if math.isclose(
            edge.source_to_destination_amount,
            edge.destination_to_source_amount,
            rel_tol=0.0,
            abs_tol=1e-9,
        ):
            if entity_id == edge.source:
                return index, edge.source, edge.destination
            if entity_id == edge.destination:
                return index, edge.destination, edge.source
    raise SchemaError(
        "Could not infer exactly one target edge. Add input.target_edge with source and destination."
    )


def parse_record(record: dict[str, Any], require_label: bool = True) -> ParsedExample:
    if not isinstance(record, dict):
        raise SchemaError("Each JSONL line must be a complete JSON object")
    record_input = record.get("input")
    output = record.get("output")
    if not isinstance(record_input, dict):
        raise SchemaError("Record requires an input object")
    if output is None and not require_label:
        output = {}
    if not isinstance(output, dict):
        raise SchemaError("output must be an object when present")
    tx = record_input.get("tx")
    trigger = record_input.get("trigger")
    if not isinstance(tx, dict) or not isinstance(trigger, dict):
        raise SchemaError("input requires tx and trigger objects")
    chain = tx.get("inflow_chain")
    if not isinstance(chain, list) or not chain:
        raise SchemaError("input.tx.inflow_chain must be a non-empty list")

    nodes: set[str] = set()
    edge_map: dict[tuple, LogicalEdge] = {}
    for root_index, root in enumerate(chain):
        if (
            not isinstance(root, list)
            or len(root) != 2
            or not isinstance(root[1], list)
        ):
            raise SchemaError(
                f"inflow_chain[{root_index}] must be [root_node, children]"
            )
        parent = str(root[0])
        nodes.add(parent)
        _walk_tree(parent, root[1], 0, edge_map, nodes, frozenset({parent}))

    edges = list(edge_map.values())
    if not edges:
        raise SchemaError("The supplied graph has no logical relationships")
    entity_id = str(record.get("entity_id", ""))
    target_amount = _number(tx.get("amount"), "input.tx.amount")
    target_index, target_source, target_destination = _resolve_target(
        record_input, entity_id, target_amount, edges
    )
    edges[target_index] = LogicalEdge(
        **{**edges[target_index].__dict__, "is_target": True}
    )

    tx_features = {
        key: float(value)
        for key, value in tx.items()
        if key not in {"inflow_chain", "high_risk_category"}
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    }
    label = output.get("label")
    if require_label and (not isinstance(label, str) or not label):
        raise SchemaError("output.label must be a non-empty string")
    if label is not None and (not isinstance(label, str) or not label):
        raise SchemaError("output.label must be a non-empty string when present")

    raw_reason = output.get("reason")
    reason: tuple[str, ...] | None = None
    if raw_reason is not None:
        try:
            reason = normalize_reason_tags(raw_reason)
        except ValueError as exc:
            raise SchemaError(f"output.{exc}") from exc

    raw_confidence = output.get("confidence")
    confidence: float | None = None
    if raw_confidence is not None:
        if isinstance(raw_confidence, bool) or not isinstance(
            raw_confidence, (int, float)
        ):
            raise SchemaError("output.confidence must be numeric when present")
        confidence = float(raw_confidence)
        if not 0.0 <= confidence <= 1.0:
            raise SchemaError("output.confidence must be between 0 and 1")

    raw_updates = output.get("updates")
    updates: dict[str, float] | None = None
    if raw_updates is not None:
        if not isinstance(raw_updates, dict):
            raise SchemaError("output.updates must be an object when present")
        updates = {}
        for key, value in raw_updates.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SchemaError("output.updates values must be numeric")
            score = float(value)
            if not 0.0 <= score <= 1.0:
                raise SchemaError("output.updates values must be between 0 and 1")
            updates[str(key)] = score
    return ParsedExample(
        source_name=str(record.get("source", "unknown")),
        entity_id=entity_id,
        trigger_id=str(record.get("trigger_id", "")),
        tx_features=tx_features,
        trigger_type=str(trigger.get("type", "<unknown>")),
        trigger_category=str(trigger.get("category", "<unknown>")),
        label=label,
        reason=reason,
        confidence=confidence,
        updates=updates,
        target_source=target_source,
        target_destination=target_destination,
        nodes=tuple(sorted(nodes)),
        edges=tuple(edges),
    )


def load_jsonl(path: str | Path, require_label: bool = True) -> list[ParsedExample]:
    path = Path(path)
    examples = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                examples.append(parse_record(record, require_label=require_label))
            except (json.JSONDecodeError, SchemaError, TypeError, ValueError) as exc:
                raise SchemaError(f"{path}:{line_number}: {exc}") from exc
    if not examples:
        raise SchemaError(f"{path} contains no examples")
    return examples
