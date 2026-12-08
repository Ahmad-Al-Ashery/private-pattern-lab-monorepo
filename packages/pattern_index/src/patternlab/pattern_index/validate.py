"""Step 2 checks on the merged frame. All problems are collected and reported together."""

from __future__ import annotations

import logging

import pandas as pd

log = logging.getLogger(__name__)


class CatalogValidationError(AssertionError):
    """Raised when the merged catalog fails one or more Step 2 checks."""


def validate_merged(df: pd.DataFrame) -> pd.DataFrame:
    """Check that ``uid`` is unique and no ``text`` is empty.

    Returns a per-source row-count table (source, rows) for information.
    Raises ``CatalogValidationError`` listing every failure.
    """
    table = (
        df["source"].value_counts(sort=False).rename_axis("source").reset_index(name="rows")
    )

    problems: list[str] = []
    dup_uids = df.loc[df["uid"].duplicated(keep=False), "uid"]
    if not dup_uids.empty:
        sample = sorted(dup_uids.unique())[:20]
        problems.append(f"{dup_uids.nunique()} duplicated uid(s), e.g. {sample}")

    empty_text = df.loc[df["text"].fillna("").str.strip() == "", "uid"]
    if not empty_text.empty:
        problems.append(f"{len(empty_text)} row(s) with empty text, e.g. {empty_text.head(20).tolist()}")

    if problems:
        raise CatalogValidationError(
            "merged catalog failed validation:\n  - "
            + "\n  - ".join(problems)
            + f"\n\nper-source counts:\n{table.to_string(index=False)}"
        )
    log.info("Validation passed: %d rows, %d sources", len(df), len(table))
    return table
