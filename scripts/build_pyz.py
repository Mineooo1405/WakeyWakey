"""Build the standalone lab artifact: ``dist/wakey.pyz`` (stdlib zipapp).

Used because the lab has no pip/uv and we may not install into the system
Python: one file, executable by any ``python3 >= 3.10`` with no dependencies.

    python scripts/build_pyz.py
    scp dist/wakey.pyz lab:/data/michael/wakeywakey/
"""
from __future__ import annotations

import shutil
import sys
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "wakey"
BUILD = ROOT / "build" / "pyz"
TARGET = ROOT / "dist" / "wakey.pyz"


def _inside_repo(path: Path) -> Path:
    """Resolve *path* and refuse it unless it is strictly inside the repo.

    Recursive deletes are only allowed for a fixed, resolved path inside
    D:\\WakeyWakey (AGENTS.md). The path is printed before it is touched.
    """
    resolved = path.resolve()
    root = ROOT.resolve()
    if root not in resolved.parents:
        raise SystemExit(f"refusing to touch {resolved}: not inside {root}")
    return resolved


def main() -> int:
    if not (PACKAGE / "__main__.py").is_file():
        print(f"missing {PACKAGE / '__main__.py'}", file=sys.stderr)
        return 1
    if BUILD.exists():
        build = _inside_repo(BUILD)
        print(f"removing {build}")
        shutil.rmtree(build)
    shutil.copytree(PACKAGE, BUILD / "wakey",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    target = _inside_repo(TARGET)
    if target.exists():
        print(f"removing {target}")
        target.unlink()
    zipapp.create_archive(BUILD, target=target, interpreter="/usr/bin/env python3",
                          main="wakey.cli:main", compressed=True)
    print(target)
    print(f"  {TARGET.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
