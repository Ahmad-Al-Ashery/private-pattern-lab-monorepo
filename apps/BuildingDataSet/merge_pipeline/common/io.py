"""Small file helpers: atomic writes and the four-table layout of a source."""

import shutil
from pathlib import Path

import polars as pl

import config


def tmp_path(path: Path) -> Path:
    return path.with_name(path.name + ".tmp")


def write(frame: pl.DataFrame | pl.LazyFrame, path: Path) -> Path:
    """Write (or stream) to path via a temp file, so a crash never leaves a half file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_path(path)
    if isinstance(frame, pl.LazyFrame):
        frame.sink_parquet(tmp)
    else:
        frame.write_parquet(tmp)
    tmp.replace(path)
    print(f"  wrote {path}")
    return path


def clear(path: Path) -> None:
    """Remove a table written earlier, whether a file or a folder of parts."""
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def scan(folder: Path, name: str) -> pl.LazyFrame:
    """Scan a table that is either one parquet file or a folder of parts."""
    path = folder / name
    if not path.exists():
        raise FileNotFoundError(f"{path} is missing; run the step that writes it")
    return pl.scan_parquet(path / "*.parquet" if path.is_dir() else path)


def sources() -> dict[str, Path]:
    """Staging folder of each source, in merge order."""
    return {
        config.AMLNET_PARTNER: config.AMLNET_STAGING,
        config.PL_PARTNER: config.PL_STAGING,
    }
