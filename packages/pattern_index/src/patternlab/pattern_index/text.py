"""Small text helpers shared by the loaders: cleaning cells and building ``text``."""

from __future__ import annotations

import html
import math
import re
from collections.abc import Iterable, Mapping
from typing import Any

_WS_RE = re.compile(r"\s+")
_BLOCK_TAG_RE = re.compile(r"<\s*(br|/?p|/?li|/?div|/?h\d|/?tr|/?ul|/?ol)\b[^>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_EMPHASIS_RE = re.compile(r"(\*\*|__|`)")

# Cell values that mean "nothing here".
_EMPTY = {"", "nan", "none", "null", "n/a", "<na>", "nat", "-", "—", "–"}


def clean(value: Any) -> str:
    """Turn any cell value into a single-line string; empty-ish values become ''."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return ""
        if value.is_integer():
            value = int(value)
    if isinstance(value, Mapping):
        return "; ".join(
            f"{clean(k)}: {clean(v)}" for k, v in value.items() if clean(v)
        )
    if isinstance(value, (list, tuple, set)):
        return "; ".join(part for part in (clean(v) for v in value) if part)
    text = _WS_RE.sub(" ", str(value)).strip()
    return "" if text.lower() in _EMPTY else text


def strip_html(value: Any) -> str:
    """Remove HTML tags and entities, keeping block boundaries as spaces."""
    text = clean(value) if not isinstance(value, str) else value
    text = _BLOCK_TAG_RE.sub(" ", text)
    text = _TAG_RE.sub("", text)
    return clean(html.unescape(text))


def strip_markdown(value: Any) -> str:
    """``[text](url)`` -> ``text``, drop bold/code markers and inline HTML."""
    text = clean(value) if not isinstance(value, str) else value
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_EMPHASIS_RE.sub("", text)
    return strip_html(text)


def build_text(parts: Iterable[tuple[str, Any]]) -> str:
    """``Name: … | Definition: … | Signals: …`` with empty parts dropped."""
    out = []
    for label, value in parts:
        cleaned = clean(value)
        if cleaned:
            out.append(f"{label}: {cleaned}")
    return " | ".join(out)
