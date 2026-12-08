"""Run config: config/default.yaml plus the few env overrides run.sh passes in."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config" / "default.yaml"


def _split(value: str) -> list[str]:
    return [v.strip() for v in value.replace(",", " ").split() if v.strip()]


def load(path: str | Path | None = None) -> dict[str, Any]:
    cfg = yaml.safe_load(Path(path or DEFAULT_CONFIG).read_text())
    if os.environ.get("HASH_COLUMNS"):
        cfg["hash_columns"] = _split(os.environ["HASH_COLUMNS"])
    cfg["keep_columns"] = _split(os.environ.get("KEEP_COLUMNS", ""))
    if os.environ.get("CH_TABLE"):
        cfg["extract"]["table"] = os.environ["CH_TABLE"]
    if os.environ.get("CH_MAX_THREADS"):
        cfg["extract"]["settings"]["max_threads"] = int(os.environ["CH_MAX_THREADS"])
    if os.environ.get("DISCOVERY_TZ"):
        cfg["window"]["timezone"] = os.environ["DISCOVERY_TZ"]
    if not cfg["window"].get("year"):
        cfg["window"]["year"] = datetime.now().year
    return cfg


def window(cfg: dict[str, Any]) -> tuple[str, str]:
    """[start, end) of the configured quarter as 'YYYY-MM-DD 00:00:00' strings."""

    year, q = int(cfg["window"]["year"]), int(cfg["window"]["quarter"])
    if q not in (1, 2, 3, 4):
        raise ValueError(f"quarter must be 1-4, got {q}")
    m0 = 3 * (q - 1) + 1
    start = f"{year:04d}-{m0:02d}-01 00:00:00"
    end = f"{year + 1:04d}-01-01 00:00:00" if q == 4 else f"{year:04d}-{m0 + 3:02d}-01 00:00:00"
    return start, end


def fingerprint(cfg: dict[str, Any]) -> str:
    """Short hash of everything that changes the result (not secrets: none are in cfg)."""

    c = copy.deepcopy(cfg)
    return hashlib.sha256(json.dumps(c, sort_keys=True, default=str).encode()).hexdigest()[:12]


def dump(cfg: dict[str, Any], path: str | Path) -> None:
    Path(path).write_text(yaml.safe_dump(cfg, sort_keys=False))
