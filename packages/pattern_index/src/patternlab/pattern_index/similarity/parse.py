"""Parse circuit strings like ``"cosine(t=0.85) & mutual_knn(k=10) & (cross_encoder | nli)"``.

The string is parsed with ``ast`` (never evaluated). Allowed:

    name                      a registered gate with its defaults, or a preset
    name(arg, key=value)      literal arguments only (numbers, strings, True/False/None)
    a & b,  a and b           series
    a | b,  a or b            parallel
    ( ... )                   grouping

Anything else (attribute access, arbitrary calls, arithmetic, ...) is rejected.
"""

from __future__ import annotations

import ast
import dataclasses
from typing import Any

from patternlab.pattern_index.similarity.base import (
    PRESETS,
    REGISTRY,
    And,
    CircuitError,
    Node,
    Or,
)


def literal_call(node: ast.expr, where: str) -> tuple[str, list[Any], dict[str, Any]]:
    """``name`` or ``name(literal, key=literal)`` -> (name, args, kwargs)."""
    if isinstance(node, ast.Name):
        return node.id, [], {}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        try:
            args = [ast.literal_eval(a) for a in node.args]
            kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords}
        except ValueError as exc:
            raise CircuitError(
                f"{where}: arguments of {node.func.id}(...) must be literals"
            ) from exc
        if None in kwargs:
            raise CircuitError(f"{where}: **kwargs are not allowed")
        return node.func.id, args, kwargs  # type: ignore[return-value]
    raise CircuitError(f"{where}: unsupported syntax {ast.unparse(node)!r}")


def _build_gate(node: ast.expr, text: str, depth: int) -> Node:
    name, args, kwargs = literal_call(node, f"circuit {text!r}")
    if name in PRESETS:
        if args or kwargs:
            raise CircuitError(f"preset {name!r} takes no arguments")
        if depth > 5:
            raise CircuitError(f"preset {name!r} nests too deep")
        return _parse(PRESETS[name], depth + 1)
    cls = REGISTRY.get(name)
    if cls is None:
        known = sorted(REGISTRY) + sorted(PRESETS)
        raise CircuitError(f"unknown gate {name!r} in {text!r}; known: {known}")
    fields = [f.name for f in dataclasses.fields(cls)]  # type: ignore[arg-type]
    if len(args) > len(fields):
        raise CircuitError(f"{name} takes at most {len(fields)} positional arguments")
    params = dict(zip(fields, args))
    for key, value in kwargs.items():
        if key not in fields:
            raise CircuitError(f"{name} has no parameter {key!r}; parameters: {fields}")
        if key in params:
            raise CircuitError(f"{name}: {key!r} given twice")
        params[key] = value
    return cls(**params)


def _node(node: ast.expr, text: str, depth: int) -> Node:
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.BitAnd, ast.BitOr)):
        left, right = _node(node.left, text, depth), _node(node.right, text, depth)
        return left & right if isinstance(node.op, ast.BitAnd) else left | right
    if isinstance(node, ast.BoolOp):
        parts = [_node(v, text, depth) for v in node.values]
        return And(*parts) if isinstance(node.op, ast.And) else Or(*parts)
    return _build_gate(node, text, depth)


def _parse(text: str, depth: int) -> Node:
    text = text.strip()
    if not text:
        raise CircuitError("empty circuit")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise CircuitError(f"cannot parse circuit {text!r}: {exc.msg}") from exc
    return _node(tree.body, text, depth)


def parse_circuit(text: str | Node) -> Node:
    """Circuit string (or an already-built circuit) -> circuit."""
    if isinstance(text, Node):
        return text
    return _parse(text, 0)


def parse_list(text: str, where: str) -> list[tuple[str, list[Any], dict[str, Any]]]:
    """``"a, b(x=1)"`` -> [(a, [], {}), (b, [], {x: 1})]; used for clusterer lists."""
    text = text.strip()
    if not text:
        return []
    try:
        tree = ast.parse(f"[{text}]", mode="eval")
    except SyntaxError as exc:
        raise CircuitError(f"cannot parse {where} {text!r}: {exc.msg}") from exc
    assert isinstance(tree.body, ast.List)
    return [literal_call(el, f"{where} {text!r}") for el in tree.body.elts]
