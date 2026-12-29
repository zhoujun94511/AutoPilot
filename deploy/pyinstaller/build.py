#!/usr/bin/env python3
"""Cross-platform helper for building the AutoPilot desktop bundle via PyInstaller.

Usage:
    python deploy/pyinstaller/build.py
    python deploy/pyinstaller/build.py --clean --onefile
    python deploy/pyinstaller/build.py --dry-run
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
SPEC_PATH = SCRIPT_DIR / "autopilot.spec"


def build_command(
    *,
    clean: bool = False,
    distpath: Path | None = None,
    workpath: Path | None = None,
) -> list[str]:
    """Assemble the PyInstaller CLI invocation."""
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
    ]
    if clean:
        cmd.append("--clean")
    if distpath is not None:
        cmd.extend(["--distpath", str(distpath)])
    if workpath is not None:
        cmd.extend(["--workpath", str(workpath)])
    cmd.append(str(SPEC_PATH))
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build AutoPilot desktop IDE with PyInstaller.")
    parser.add_argument("--clean", action="store_true", help="Clean PyInstaller cache before building.")
    parser.add_argument("--onefile", action="store_true", help="Build a single-file executable.")
    parser.add_argument("--distpath", type=Path, default=None, help="Output directory for built artifacts.")
    parser.add_argument("--workpath", type=Path, default=None, help="Temporary PyInstaller build directory.")
    parser.add_argument("--dry-run", action="store_true", help="Print the PyInstaller command and exit.")
    args = parser.parse_args(argv)

    if not SPEC_PATH.is_file():
        print(f"error: spec file not found: {SPEC_PATH}", file=sys.stderr)
        return 2

    cmd = build_command(
        clean=args.clean,
        distpath=args.distpath,
        workpath=args.workpath,
    )
    env = os.environ.copy()
    if args.onefile:
        env["AUTOPILOT_ONEFILE"] = "1"

    if args.dry_run:
        print(" ".join(cmd))
        return 0

    if importlib.util.find_spec("PyInstaller") is None:
        print(
            "error: PyInstaller is not installed in this environment. "
            "Install it with: pip install pyinstaller",
            file=sys.stderr,
        )
        return 1

    completed = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, check=False)
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
