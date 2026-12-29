"""Guided cutover helper for switching Autopilot-Platform from vendored `ap/` to `autopilot-core` wheel.

Defaults to `--dry-run` (read-only preflight + wheel build/smoke check).
Pass `--apply` on a dedicated cutover branch AFTER tagging `pre-core-wheel-*` baselines.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

from build_core_wheel import REPO_ROOT, audit_wheel, build_wheel, smoke_test_wheel

_AP_SHIM_SOURCE = '''"""Compatibility shim redirecting autopilot_platform.ap.* to installed autopilot-core."""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys

_PREFIX = f"{__name__}."
_TARGET_PREFIX = "autopilot."
__version__ = importlib.import_module("autopilot").__version__


class _ApAliasLoader(importlib.abc.Loader):
    def __init__(self, target_name: str) -> None:
        self._target_name = target_name

    def create_module(self, spec):
        loaded_mod = importlib.import_module(self._target_name)
        sys.modules[spec.name] = loaded_mod
        return loaded_mod

    def exec_module(self, module) -> None:
        return None


class _ApAliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path=None, target=None):
        if not fullname.startswith(_PREFIX):
            return None
        target_name = _TARGET_PREFIX + fullname[len(_PREFIX) :]
        real_spec = importlib.util.find_spec(target_name)
        if real_spec is None:
            return None
        is_pkg = real_spec.submodule_search_locations is not None
        spec = importlib.machinery.ModuleSpec(
            fullname,
            _ApAliasLoader(target_name),
            is_package=is_pkg,
        )
        if is_pkg:
            spec.submodule_search_locations = list(real_spec.submodule_search_locations or ())
        return spec


if not any(isinstance(f, _ApAliasFinder) for f in sys.meta_path):
    sys.meta_path.insert(0, _ApAliasFinder())
'''


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Preflight or apply autopilot-core wheel cutover")
    parser.add_argument(
        "--platform-root",
        type=Path,
        default=REPO_ROOT.parent / "Autopilot-Platform",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Replace autopilot_platform/ap/ with sys.meta_path shim (use only on a cutover branch!)",
    )
    args = parser.parse_args(argv)

    plat_root = args.platform_root.resolve()
    ap_dir = plat_root / "autopilot_platform" / "ap"
    if not ap_dir.is_dir():
        print(f"ERROR: ap/ directory not found: {ap_dir}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="autopilot-core-cutover-") as tmp:
        whl = build_wheel(repo_root=REPO_ROOT, outdir=Path(tmp), offline=True)
        summary = audit_wheel(whl)
        smoke_test_wheel(whl)
        print(f"[OK] Wheel verified: {whl.name} ({summary['file_count']} files, 0 forbidden, smoke OK)")

    py_count = sum(1 for _ in ap_dir.rglob("*.py"))
    print(f"[INFO] Current vendored ap/ python files: {py_count}")
    if not args.apply:
        print("[DRY-RUN] No files modified. Recommended release sequence:")
        print("  1. git tag pre-core-wheel-ide      (in AutoPilot)")
        print("  2. git tag pre-core-wheel-platform (in Autopilot-Platform)")
        print("  3. python tools/build_core_wheel.py --smoke --outdir dist-core")
        print("  4. On a Platform cutover branch: python tools/cutover_to_core_wheel.py --apply")
        return 0

    for child in list(ap_dir.iterdir()):
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    (ap_dir / "__init__.py").write_text(_AP_SHIM_SOURCE, encoding="utf-8")
    print(f"[APPLIED] Replaced {ap_dir} with sys.meta_path compatibility shim.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
