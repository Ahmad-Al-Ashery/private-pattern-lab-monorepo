"""Step 6: LanceDB table ``patterns`` and the ``patterns.parquet`` export."""

from __future__ import annotations

import logging
import math
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from patternlab.pattern_index.embeddings import vectors_to_arrow

log = logging.getLogger(__name__)

TABLE_NAME = "patterns"

# patterns.parquet columns, in order (no vector).
EXPORT_COLUMNS = [
    "uid",
    "source",
    "source_id",
    "parent_id",
    "name",
    "text",
    "orig_category",
    "category_label",
    "category",
    "category_confidence",
    "suggested_category",
    "placed_by",
    "agrees",
    "review_reason",
    "duplicate_of",
    "dup_group",
    "library_version",
]
# Unlabeled cluster columns (``cluster_<name>``) are appended when present.
CLUSTER_PREFIX = "cluster_"

# Columns stored as null instead of '' when empty.
_NULLABLE = {"parent_id", "duplicate_of", "dup_group"}
_FLOAT_COLUMNS = {"category_confidence"}
_BOOL_COLUMNS = {"agrees"}


def with_cluster_columns(df: pd.DataFrame, columns: list[str]) -> list[str]:
    """``columns`` plus every ``cluster_*`` column of ``df`` not already listed."""
    extra = [c for c in df.columns if c.startswith(CLUSTER_PREFIX) and c not in columns]
    return [*columns, *extra]


def _is_missing(value: object) -> bool:
    return value is None or (isinstance(value, float) and math.isnan(value)) or value is pd.NA


def _string_array(values: list[object], nullable: bool) -> pa.Array:
    out = []
    for v in values:
        if _is_missing(v) or (nullable and v == ""):
            out.append(None if nullable else "")
        else:
            out.append(str(v))
    return pa.array(out, type=pa.string())


def to_arrow(df: pd.DataFrame, columns: list[str], vectors: np.ndarray | None = None) -> pa.Table:
    """Explicitly typed Arrow table (all-null columns stay ``string``, not ``null``)."""
    arrays = {}
    for col in columns:
        values = df[col].tolist()
        if col in _FLOAT_COLUMNS:
            arrays[col] = pa.array([None if _is_missing(v) else float(v) for v in values], pa.float64())
        elif col in _BOOL_COLUMNS:
            arrays[col] = pa.array([None if _is_missing(v) else bool(v) for v in values], pa.bool_())
        elif col.startswith(CLUSTER_PREFIX):
            arrays[col] = pa.array([None if _is_missing(v) else int(v) for v in values], pa.int64())
        else:
            arrays[col] = _string_array(values, nullable=col in _NULLABLE)
    if vectors is not None:
        arrays["vector"] = vectors_to_arrow(vectors)
    return pa.table(arrays)


def write_lancedb(
    df: pd.DataFrame,
    vectors: np.ndarray,
    db_dir: str | Path,
    columns: list[str],
    table_name: str = TABLE_NAME,
) -> int:
    """Overwrite table ``table_name`` (a new Lance version) and return ``table.version``."""
    import lancedb

    db = lancedb.connect(str(db_dir))
    columns = with_cluster_columns(df, columns)
    table = db.create_table(table_name, data=to_arrow(df, columns, vectors), mode="overwrite")
    version = int(table.version)
    log.info("LanceDB %s/%s written, version %d (%d rows)", db_dir, table_name, version, len(df))
    return version


def library_version(tag: str, lance_version: int, on: date | None = None) -> str:
    """e.g. ``v0.1-2026-12-02 (lance v3)``."""
    return f"{tag}-{(on or date.today()).isoformat()} (lance v{lance_version})"


def export_parquet(df: pd.DataFrame, path: str | Path, version: str) -> Path:
    """Write ``patterns.parquet`` with ``EXPORT_COLUMNS`` and no vector."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    table = to_arrow(df.assign(library_version=version), with_cluster_columns(df, EXPORT_COLUMNS))
    pq.write_table(table, path)
    log.info("Wrote %s (%d rows)", path, table.num_rows)
    return path
