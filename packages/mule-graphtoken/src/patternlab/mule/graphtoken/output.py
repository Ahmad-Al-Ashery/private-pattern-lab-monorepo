"""Serialize and parse the generated account verdict."""

from __future__ import annotations

import ast
import json
import re
from typing import Any

from .constants import BENIGN_CALLS

_TOKEN = re.compile(r"^[a-z]+(?:_[a-z]+)*$")


def round_score(value: float) -> float:
    return round(float(value), 2)


def default_score(call: str) -> float:
    return 0.95 if call in BENIGN_CALLS else 0.9


def model_output(call: str, marks: list[str], score: float) -> dict[str, Any]:
    clean = [mark for mark in marks if isinstance(mark, str) and _TOKEN.fullmatch(mark)]
    return {
        "call": call,
        "marks": clean,
        "score": round_score(score),
    }


def target_text(call: str, marks: list[str], score: float) -> str:
    return json.dumps(
        model_output(call, marks, score),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _extract_object_text(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("generated text does not contain an object")
    return text[start : end + 1]


def parse_generated_output(text: str) -> dict[str, Any]:
    snippet = _extract_object_text(text)
    try:
        parsed = json.loads(snippet)
    except json.JSONDecodeError:
        parsed = ast.literal_eval(snippet)
    if not isinstance(parsed, dict):
        raise ValueError("generated object is not a dictionary")
    call = parsed.get("call")
    marks = parsed.get("marks")
    score = parsed.get("score")
    if not isinstance(call, str) or not call:
        raise ValueError("generated call is missing")
    if marks is None:
        marks = []
    if isinstance(marks, str):
        raise ValueError("generated marks must be a list")
    if not isinstance(marks, list):
        raise ValueError("generated marks must be a list")
    if not isinstance(score, (int, float)) or isinstance(score, bool):
        raise ValueError("generated score must be numeric")
    score = float(score)
    if not 0.0 <= score <= 1.0:
        raise ValueError("generated score is outside [0, 1]")
    return model_output(call, [str(item) for item in marks], score)
