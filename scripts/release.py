"""Release one package: set its version in pyproject.toml, commit, tag <package>-v<version>.

python scripts/release.py aml-etl 1.2.0           -> commit + tag locally
python scripts/release.py aml-etl 1.2.0 --push    -> also push the commit and the tag

Apps keep their old pins until you change the tag in apps/<app>/pyproject.toml and run uv lock there.
The tag has to be on the remote before an app can lock it.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("package", help="folder name under packages/, e.g. aml-etl")
    p.add_argument("version", help="X.Y.Z")
    p.add_argument("--push", action="store_true")
    args = p.parse_args()

    if not re.fullmatch(r"\d+\.\d+\.\d+", args.version):
        sys.exit("version must be X.Y.Z")
    pyproject = ROOT / "packages" / args.package / "pyproject.toml"
    if not pyproject.is_file():
        sys.exit(f"no package at {pyproject.parent}")
    tag = f"{args.package}-v{args.version}"
    if git("tag", "--list", tag):
        sys.exit(f"tag {tag} already exists")

    text = pyproject.read_text()
    new, n = re.subn(r'(?m)^version = "[^"]+"', f'version = "{args.version}"', text, count=1)
    if n != 1:
        sys.exit(f"no version line in {pyproject}")
    pyproject.write_text(new)

    git("add", "--", str(pyproject.parent))
    git("commit", "-m", f"Release {args.package} {args.version}", "--", str(pyproject.parent))
    git("tag", "-a", tag, "-m", f"patternlab-{args.package} {args.version}")
    print(f"tagged {tag}")
    if args.push:
        git("push", "origin", "HEAD")
        git("push", "origin", tag)
        print(f"pushed {tag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
