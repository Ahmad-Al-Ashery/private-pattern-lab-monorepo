"""Run each project in its OWN environment with its OWN pinned package versions.

python run.py versions                      -> pinned patternlab-* versions per project
python run.py sync [project ...]            -> uv sync (default: every project)
python run.py test [project ...]            -> pytest in each project's environment
python run.py <project> <command ...>       -> run a command in that project (cwd = project folder)

Projects: dev (live source of packages/*), training/AML, training/Mule, training/ATO,
inference, benchmark, BuildingDataSet, discovery. env/<app>.env is exported first when it exists.

Examples:
    python run.py training/Mule ./run.sh
    python run.py training/AML python -m patternlab.aml.etl --nrows 20000
    python run.py inference ./cron/run.sh
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECTS = {
    "dev": ROOT,
    "training/AML": ROOT / "apps/training/AML",
    "training/Mule": ROOT / "apps/training/Mule",
    "training/ATO": ROOT / "apps/training/ATO",
    "inference": ROOT / "apps/inference",
    "benchmark": ROOT / "apps/benchmark",
    "BuildingDataSet": ROOT / "apps/BuildingDataSet",
    "discovery": ROOT / "apps/discovery",
}
# Test folders per project, relative to the project folder.
TESTS = {
    "dev": ["packages"],
    "training/AML": ["GraphToken/tests"],
    "training/Mule": ["GraphToken/tests"],
    "training/ATO": ["tests"],
    "inference": ["tests", "contract", "motif", "ato/tests"],
    "discovery": ["tests"],
}


def project(name: str) -> Path:
    if name not in PROJECTS:
        sys.exit(f"unknown project {name!r}; choose from: {' '.join(PROJECTS)}")
    return PROJECTS[name]


def env_for(name: str) -> dict[str, str]:
    """os.environ plus env/<app>.env (the app is the first path part: training/AML -> training)."""
    env = os.environ.copy()
    env_file = ROOT / "env" / f"{name.split('/')[0]}.env"
    if name != "dev" and env_file.is_file():
        env["PATTERNLAB_ENV_FILE"] = str(env_file)
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    return env


def uv(name: str, *args: str, check: bool = True) -> int:
    cmd = ["uv", *args, "--project", str(project(name))]
    return subprocess.run(cmd, cwd=project(name), env=env_for(name), check=check).returncode


def run_in(name: str, command: list[str]) -> int:
    cmd = ["uv", "run", "-q", "--project", str(project(name)), *command]
    return subprocess.run(cmd, cwd=project(name), env=env_for(name)).returncode


def versions(names: list[str]) -> None:
    code = (
        "from importlib.metadata import distributions as d\n"
        "rows = sorted((x.metadata['Name'], x.version) for x in d() if x.metadata['Name'].startswith('patternlab-'))\n"
        "print('  ' + (' | '.join(f'{n[11:]} {v}' for n, v in rows) or '(no patternlab packages)'))"
    )
    for name in names:
        print(f"== {name}", flush=True)
        run_in(name, ["python", "-c", code])


def main(argv: list[str]) -> int:
    if not argv or argv[0] in {"-h", "--help"}:
        print(__doc__)
        return 0
    verb, rest = argv[0], argv[1:]
    names = rest or list(PROJECTS)
    if verb == "sync":
        for name in names:
            print(f"== sync {name}", flush=True)
            uv(name, "sync")
        return 0
    if verb == "versions":
        versions(names)
        return 0
    if verb == "test":
        failed = []
        for name in rest or list(TESTS):
            print(f"\n== test {name}", flush=True)
            if run_in(name, ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", *TESTS.get(name, [])]):
                failed.append(name)
        print("\nfailed: " + (", ".join(failed) if failed else "none"))
        return 1 if failed else 0
    if verb in PROJECTS:
        if not rest:
            sys.exit(f"usage: python run.py {verb} <command ...>")
        return run_in(verb, rest)
    sys.exit(f"unknown command {verb!r}; see python run.py --help")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
