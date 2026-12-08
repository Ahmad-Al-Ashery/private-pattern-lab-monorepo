"""Download files from a GitHub repo (without cloning the whole repo).

Usage from another file:

    from github_file_downloader import download_file_from_github

    # One file -> returns a str
    path = download_file_from_github(
        repo="OWNER/REPO",               # or git@github.com:OWNER/REPO.git / https URL
        file_path="path/to/file.py",     # path inside the repo
        output_dir="downloads",          # optional, defaults to the current working dir
        branch="main",                   # optional, defaults to the repo's default branch
    )

    # Several files in one clone -> returns a list[str]
    paths = download_file_from_github(
        repo="OWNER/REPO",
        file_path=["path/to/file.py", "other/config.yaml"],
    )

Saved files keep their original names (e.g. downloads/file.py).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from typing import overload

_SHORTHAND_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


def _normalize_repo(repo: str) -> str:
    """Turn 'OWNER/REPO' into an SSH URL; leave full URLs untouched."""
    repo = repo.strip()
    if _SHORTHAND_RE.match(repo):
        return f"git@github.com:{repo.removesuffix('.git')}.git"
    return repo


def _git(*args: str, cwd: str | None = None, timeout: float = 300) -> None:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (exit {result.returncode}):\n{result.stderr.strip()}"
        )


@overload
def download_file_from_github(
    repo: str,
    file_path: str,
    output_dir: str | os.PathLike | None = ...,
    branch: str | None = ...,
    timeout: float = ...,
) -> str: ...
@overload
def download_file_from_github(
    repo: str,
    file_path: Sequence[str],
    output_dir: str | os.PathLike | None = ...,
    branch: str | None = ...,
    timeout: float = ...,
) -> list[str]: ...
def download_file_from_github(
    repo: str,
    file_path: str | Sequence[str],
    output_dir: str | os.PathLike | None = None,
    branch: str | None = None,
    timeout: float = 300,
) -> str | list[str]:
    """Download one or more files from a GitHub repo using a single sparse, blobless clone.

    Args:
        repo: 'OWNER/REPO' (uses SSH), or a full SSH/HTTPS clone URL.
        file_path: Path of a file inside the repo, e.g. 'src/utils/helpers.py',
            or a list of such paths (all fetched in one clone).
        output_dir: Directory to save into. Defaults to the current working directory.
        branch: Branch or tag to download from. Defaults to the repo's default branch.
        timeout: Timeout in seconds for each git command.

    Returns:
        The absolute path of the saved file if `file_path` is a str,
        or a list of saved paths (same order) if it is a list.
        Original filenames are kept.

    Raises:
        ValueError: If no paths are given, or two paths share the same filename
            (they would overwrite each other in `output_dir`).
        FileNotFoundError: If any file doesn't exist in the repo/branch
            (nothing is written in that case).
        RuntimeError: If a git command fails (bad repo, no access, unknown branch...).
    """
    single = isinstance(file_path, str)
    paths = [p.strip().lstrip("/") for p in ([file_path] if single else file_path)]
    if not paths:
        raise ValueError("file_path must contain at least one path")

    names = [os.path.basename(p) for p in paths]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ValueError(f"Multiple paths share the same filename: {dupes}")

    repo_url = _normalize_repo(repo)
    output_dir = os.path.abspath(output_dir or os.getcwd())

    with tempfile.TemporaryDirectory(prefix="gh-file-") as tmp:
        clone_args = ["clone", "--depth", "1", "--filter=blob:none", "--no-checkout"]
        if branch:
            clone_args += ["--branch", branch]
        _git(*clone_args, repo_url, tmp, timeout=timeout)

        _git("sparse-checkout", "init", "--no-cone", cwd=tmp, timeout=timeout)
        _git(
            "sparse-checkout",
            "set",
            "--no-cone",
            *(f"/{p}" for p in paths),
            cwd=tmp,
            timeout=timeout,
        )
        _git("checkout", cwd=tmp, timeout=timeout)

        missing = [p for p in paths if not os.path.isfile(os.path.join(tmp, p))]
        if missing:
            raise FileNotFoundError(
                f"Not found in {repo_url}"
                + (f" (branch {branch!r})" if branch else "")
                + f": {missing}"
            )

        os.makedirs(output_dir, exist_ok=True)
        saved = []
        for p, name in zip(paths, names):
            dest = os.path.join(output_dir, name)
            shutil.copy2(os.path.join(tmp, p), dest)
            saved.append(dest)

    return saved[0] if single else saved
