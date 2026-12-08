"""Where the pattern-catalog source files come from, and how to fetch them.

Two Google Sheets and ten files from three GitHub repos are downloaded into one
input directory. A file that is already there and non-empty is left alone
unless ``force=True``. Google credentials are only needed when a sheet still
has to be downloaded, so they are passed in lazily as a callable.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# File names as they land in the input directory. The loaders read these.
V3_FILE = "RaptorX Fraud Pattern Catalogue v3 (20 Nov 2026).xlsx"
EXTENSIVE_FILE = "RaptorX_Extensive_Fraud_Pattern_Catalogue.xlsx"
FRM_FILE = "FRM_Pattern_Catalogue.xlsx"
SEEDS_FILE = "initial_patterns.json"
SCENARIOS_FILE = "FRAUD_SCENARIOS.md"
GRAPH_SCHEMA_SUFFIX = "_schema.json"

_GRAPH_SCHEMA_DIR = "pattern_engine/gnn_patterns/graph_builders/graph_schemas"
GRAPH_SCHEMA_NAMES = (
    "circular_fund_loops",
    "dormant_bursts",
    "dormant_sudden_bursts",
    "fan_in_fan_out",
    "layered_transaction_chains",
    "rapid_movement",
    "structuring",
    "swarm_bursts",
)


@dataclass(frozen=True)
class SheetSource:
    spreadsheet: str
    filename: str


@dataclass(frozen=True)
class GithubSource:
    repo: str
    branch: str
    file_paths: tuple[str, ...]


SHEETS: tuple[SheetSource, ...] = (
    SheetSource(
        spreadsheet="https://docs.google.com/spreadsheets/d/1Ua3ekPX7DaNFy8_41q-4qG29ucuh_iy2D0rNX60R2aA/edit?gid=1174101283#gid=1174101283",
        filename=V3_FILE,
    ),
    SheetSource(
        spreadsheet="https://docs.google.com/spreadsheets/d/1Do25KnuMYmdpXNAVMXfRrvsWe4xh7Si0aRaiM4mUYhk/edit?gid=1756434149#gid=1756434149",
        filename=EXTENSIVE_FILE,
    ),
)

GITHUB_SOURCES: tuple[GithubSource, ...] = (
    GithubSource(
        repo="git@github.com-raptorx:raptorX-ai/inference_pipeline.git",
        branch="main",
        file_paths=(
            f"docs/{FRM_FILE}",
            *(
                f"{_GRAPH_SCHEMA_DIR}/{name}{GRAPH_SCHEMA_SUFFIX}"
                for name in GRAPH_SCHEMA_NAMES
            ),
        ),
    ),
    GithubSource(
        repo="git@github.com-raptorx:raptorX-ai/raptorx-backend.git",
        branch="dev",
        file_paths=(f"sample-files/{SEEDS_FILE}",),
    ),
    GithubSource(
        repo="git@github.com-raptorx:raptorX-ai/data_engineering.git",
        branch="main",
        file_paths=(f"synthetic_data/docs/{SCENARIOS_FILE}",),
    ),
)

CredentialsProvider = Callable[[], Mapping[str, Any]]


def expected_input_files(all_sources: bool = False) -> list[str]:
    """Input files the loaders need: only the v3 catalogue, or all 12 with ``all_sources``."""
    if not all_sources:
        return [V3_FILE]
    names = [sheet.filename for sheet in SHEETS]
    for source in GITHUB_SOURCES:
        names.extend(Path(path).name for path in source.file_paths)
    return names


def missing_inputs(input_dir: str | os.PathLike, all_sources: bool = False) -> list[str]:
    """Expected input files that are absent or empty in ``input_dir``."""
    input_dir = Path(input_dir)
    return [
        name for name in expected_input_files(all_sources) if not _present(input_dir / name)
    ]


def service_account_from_env(var: str = "GOOGLE_SERVICE_ACCOUNT_B64") -> dict[str, Any]:
    """Decode a base64-encoded service-account JSON held in an environment variable."""
    raw = os.environ.get(var)
    if not raw:
        raise RuntimeError(f"{var} is not set (expected in env/pattern_catalog.env)")
    try:
        creds = json.loads(base64.b64decode(raw))
    except (ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{var} is not valid base64-encoded JSON") from exc
    if not isinstance(creds, dict):
        raise TypeError(f"{var} did not decode to a JSON object")
    return creds


def fetch_sources(
    input_dir: str | os.PathLike,
    credentials: CredentialsProvider = service_account_from_env,
    force: bool = False,
    all_sources: bool = False,
) -> list[Path]:
    """Download missing catalog inputs into ``input_dir`` and return the expected paths.

    Args:
        input_dir: Folder the source files are written to.
        credentials: Called only if a Google Sheet must be downloaded; returns
            the service-account JSON as a dict.
        force: Download every file again, even if it is already present.
        all_sources: Fetch all 12 files; by default only the v3 catalogue.
    """
    input_dir = Path(input_dir)
    input_dir.mkdir(parents=True, exist_ok=True)
    wanted = set(expected_input_files(all_sources))
    _fetch_sheets(input_dir, credentials, force, [s for s in SHEETS if s.filename in wanted])
    if all_sources:
        _fetch_github(input_dir, force)
    return [input_dir / name for name in expected_input_files(all_sources)]


def _present(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _fetch_sheets(
    input_dir: Path,
    credentials: CredentialsProvider,
    force: bool,
    sheets: list[SheetSource],
) -> None:
    pending = [s for s in sheets if force or not _present(input_dir / s.filename)]
    if not pending:
        return
    # Imported here so the rest of the package works without the [fetch] extra.
    from patternlab.pattern_index.gsheet_downloader import download_sheet_as_xlsx

    creds = credentials()
    for sheet in pending:
        log.info("Downloading sheet -> %s", sheet.filename)
        download_sheet_as_xlsx(
            spreadsheet=sheet.spreadsheet,
            credentials=creds,
            output_path=input_dir / sheet.filename,
        )


def _fetch_github(input_dir: Path, force: bool) -> None:
    from patternlab.pattern_index.github_file_downloader import (
        download_file_from_github,
    )

    for source in GITHUB_SOURCES:
        needed = [
            p
            for p in source.file_paths
            if force or not _present(input_dir / Path(p).name)
        ]
        if not needed:
            continue
        log.info(
            "Downloading %d file(s) from %s@%s", len(needed), source.repo, source.branch
        )
        download_file_from_github(
            repo=source.repo,
            file_path=needed,
            output_dir=input_dir,
            branch=source.branch,
        )
