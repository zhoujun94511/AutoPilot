"""Build, audit, and headless-smoke-test the `autopilot-core` wheel.

Usage:
    python tools/build_core_wheel.py --smoke
    python tools/build_core_wheel.py --offline --smoke --outdir dist-core
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import shutil
import subprocess
import sys
import tempfile
try:
    import tomllib
except ImportError:  # Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_WHEEL_PREFIXES = (
    "autopilot/ui/",
    "autopilot/inspector/",
    "autopilot/app/",
    "autopilot/authoring/",
    "autopilot/diagnostics/",
    "autopilot/runner/",
)

REQUIRED_WHEEL_PREFIXES = (
    "autopilot/__init__.py",
    "autopilot/engine/",
    "autopilot/keywords/",
    "autopilot/intent/",
    "autopilot/model/",
    "autopilot/report/",
    "autopilot/runtime/",
    "autopilot/metadata/",
    "autopilot/contracts/VERSION",
)


def load_core_pyproject(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    path = repo_root / "pyproject.core.toml"
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _record_line(arcname: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"{arcname},sha256={digest},{len(data)}"


def _build_metadata_text(meta: dict[str, Any]) -> str:
    proj = meta["project"]
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {proj['name']}",
        f"Version: {proj['version']}",
        f"Summary: {proj.get('description', '')}",
        f"Requires-Python: {proj.get('requires-python', '>=3.10')}",
    ]
    for dep in proj.get("dependencies") or ():
        lines.append(f"Requires-Dist: {dep}")
    for extra, deps in (proj.get("optional-dependencies") or {}).items():
        lines.append(f"Provides-Extra: {extra}")
        for dep in deps:
            if ";" in dep:
                req_part, marker_part = dep.split(";", 1)
                lines.append(
                    f'Requires-Dist: {req_part.strip()}; ({marker_part.strip()}) and extra == "{extra}"'
                )
            else:
                lines.append(f'Requires-Dist: {dep}; extra == "{extra}"')
    return "\n".join(lines) + "\n"


def _build_wheel_offline(repo_root: Path, outdir: Path, meta: dict[str, Any]) -> Path:
    """Deterministic PEP 427 wheel builder using stdlib zipfile (no network/hatchling needed)."""
    proj = meta["project"]
    pkg_name = str(proj["name"]).replace("-", "_")
    version = str(proj["version"])
    dist_info = f"{pkg_name}-{version}.dist-info"
    outdir.mkdir(parents=True, exist_ok=True)
    whl_path = outdir / f"{pkg_name}-{version}-py3-none-any.whl"

    wheel_cfg = meta["tool"]["hatch"]["build"]["targets"]["wheel"]
    only_include: list[str] = list(wheel_cfg.get("only-include") or [])
    force_include: dict[str, str] = dict(wheel_cfg.get("force-include") or {})

    records: list[str] = []
    added: set[str] = set()

    def _write_entry(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
        norm = arcname.replace("\\", "/")
        if norm in added:
            return
        if any(norm.startswith(p) for p in FORBIDDEN_WHEEL_PREFIXES):
            return
        if "/__pycache__/" in norm or norm.endswith(".pyc"):
            return
        added.add(norm)
        zf.writestr(norm, data)
        records.append(_record_line(norm, data))

    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in only_include:
            src = repo_root / rel
            if src.is_file():
                _write_entry(zf, rel, src.read_bytes())
            elif src.is_dir():
                for child in sorted(src.rglob("*")):
                    if child.is_file():
                        child_rel = child.relative_to(repo_root).as_posix()
                        _write_entry(zf, child_rel, child.read_bytes())

        for src_rel, dst_rel in force_include.items():
            src = repo_root / src_rel
            if src.is_file():
                _write_entry(zf, dst_rel, src.read_bytes())
            elif src.is_dir():
                for child in sorted(src.rglob("*")):
                    if child.is_file():
                        sub = child.relative_to(src).as_posix()
                        _write_entry(zf, f"{dst_rel.rstrip('/')}/{sub}", child.read_bytes())

        metadata_bytes = _build_metadata_text(meta).encode("utf-8")
        wheel_bytes = (
            "Wheel-Version: 1.0\n"
            "Generator: autopilot-build-core-wheel\n"
            "Root-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        ).encode("utf-8")
        _write_entry(zf, f"{dist_info}/METADATA", metadata_bytes)
        _write_entry(zf, f"{dist_info}/WHEEL", wheel_bytes)
        lic = repo_root / "LICENSE.txt"
        if lic.is_file():
            _write_entry(zf, f"{dist_info}/licenses/LICENSE.txt", lic.read_bytes())

        record_name = f"{dist_info}/RECORD"
        records.append(f"{record_name},,")
        zf.writestr(record_name, ("\n".join(records) + "\n").encode("utf-8"))

    return whl_path


def _build_wheel_pep517(repo_root: Path, outdir: Path) -> Path:
    outdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="autopilot-core-stage-") as tmp:
        stage = Path(tmp)
        shutil.copy2(repo_root / "pyproject.core.toml", stage / "pyproject.toml")
        if (repo_root / "LICENSE.txt").is_file():
            shutil.copy2(repo_root / "LICENSE.txt", stage / "LICENSE.txt")
        shutil.copytree(repo_root / "autopilot", stage / "autopilot")
        shutil.copytree(repo_root / "contracts", stage / "contracts")
        docs_dir = stage / "docs" / "architecture"
        docs_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            repo_root / "docs" / "architecture" / "CORE_PACKAGE_MIGRATION.md",
            docs_dir / "CORE_PACKAGE_MIGRATION.md",
        )
        cmd = [sys.executable, "-m", "build", "--wheel", "--outdir", str(outdir), str(stage)]
        if importlib.util.find_spec("hatchling") is not None:
            cmd.insert(3, "--no-isolation")
        subprocess.run(cmd, check=True)
    wheels = sorted(outdir.glob("autopilot_core-*.whl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not wheels:
        raise RuntimeError(f"未在 {outdir} 找到构建产物 autopilot_core-*.whl")
    return wheels[0]


def build_wheel(
    *,
    repo_root: Path = REPO_ROOT,
    outdir: Path | None = None,
    offline: bool = False,
) -> Path:
    target_dir = outdir or (repo_root / "dist-core")
    meta = load_core_pyproject(repo_root)
    use_offline = offline or (importlib.util.find_spec("hatchling") is None)
    if use_offline:
        return _build_wheel_offline(repo_root, target_dir, meta)
    return _build_wheel_pep517(repo_root, target_dir)


def audit_wheel(whl_path: Path) -> dict[str, Any]:
    """Verify wheel contains core modules/contracts and zero GUI/Inspector/PyQt6 contamination."""
    with zipfile.ZipFile(whl_path, "r") as zf:
        names = zf.namelist()
        forbidden = [n for n in names if any(n.startswith(p) for p in FORBIDDEN_WHEEL_PREFIXES)]
        missing = [
            req for req in REQUIRED_WHEEL_PREFIXES if not any(n == req or n.startswith(req) for n in names)
        ]
        meta_files = [n for n in names if n.endswith(".dist-info/METADATA")]
        if not meta_files:
            raise RuntimeError("Wheel 缺少 .dist-info/METADATA")
        metadata_text = zf.read(meta_files[0]).decode("utf-8", errors="replace")
        has_pyqt = "PyQt6" in metadata_text
        bad_reqs: list[str] = []
        for line in metadata_text.splitlines():
            if not line.startswith("Requires-Dist:"):
                continue
            req_val = line.split(":", 1)[1].strip()
            if req_val.count(";") > 1:
                bad_reqs.append(req_val)
            else:
                try:
                    from packaging.requirements import Requirement

                    Requirement(req_val)
                except ImportError:
                    pass
                except Exception:  # noqa: BLE001
                    bad_reqs.append(req_val)

    errors: list[str] = []
    if forbidden:
        errors.append(f"包含禁止的 GUI/Inspector 文件: {forbidden[:5]}")
    if missing:
        errors.append(f"缺少核心模块/契约文件: {missing}")
    if has_pyqt:
        errors.append("METADATA 中包含 PyQt6 依赖")
    if bad_reqs:
        errors.append(f"METADATA 中存在非法 Requires-Dist: {bad_reqs[:3]}")
    if errors:
        raise RuntimeError("autopilot-core wheel 审计失败: " + "; ".join(errors))
    return {"wheel": str(whl_path), "file_count": len(names), "forbidden": 0, "missing": 0}


def smoke_test_wheel(whl_path: Path) -> None:
    """Extract wheel to a clean temp dir and import core modules with PyQt6/UI/Inspector blocked."""
    with tempfile.TemporaryDirectory(prefix="autopilot-core-smoke-") as tmp:
        extract_dir = Path(tmp) / "site"
        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(whl_path, "r") as zf:
            for member in zf.infolist():
                target = (extract_dir / member.filename).resolve()
                if not str(target).startswith(str(extract_dir.resolve())):
                    raise RuntimeError(f"Unsafe zip member: {member.filename}")
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member.filename))

        smoke_code = (
            "import importlib, sys\n"
            f"sys.path.insert(0, {str(extract_dir)!r})\n"
            "for blocked in (\n"
            "    'PyQt6', 'PyQt6.QtCore', 'PyQt6.QtWidgets',\n"
            "    'autopilot.ui', 'autopilot.inspector',\n"
            "    'autopilot.authoring', 'autopilot.authoring.gate',\n"
            "    'pymobiledevice3', 'pymobiledevice3.exceptions',\n"
            "    'appium', 'cv2', 'adbutils',\n"
            "):\n"
            "    sys.modules[blocked] = None\n"
            "for mod in ('autopilot.engine', 'autopilot.keywords', 'autopilot.intent', "
            "'autopilot.model', 'autopilot.report', 'autopilot.runtime', 'autopilot.metadata', "
            "'autopilot.mgmt', 'autopilot.mgmt.logical_import'):\n"
            "    importlib.import_module(mod)\n"
            "from autopilot.runtime import settings\n"
            "assert settings.ui_theme() in ('system', 'light', 'dark')\n"
            "print('HEADLESS_SMOKE_OK')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", smoke_code],
            cwd=str(extract_dir),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0 or "HEADLESS_SMOKE_OK" not in proc.stdout:
            raise RuntimeError(
                f"无头冒烟失败 (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build & verify autopilot-core headless wheel")
    parser.add_argument("--outdir", type=Path, default=REPO_ROOT / "dist-core")
    parser.add_argument("--offline", action="store_true", help="Force stdlib PEP 427 offline wheel build")
    parser.add_argument("--smoke", action="store_true", help="Run isolated headless import smoke test")
    args = parser.parse_args(argv)

    whl = build_wheel(repo_root=REPO_ROOT, outdir=args.outdir, offline=args.offline)
    summary = audit_wheel(whl)
    print(f"Built & audited: {summary['wheel']} ({summary['file_count']} files, 0 forbidden)")
    if args.smoke:
        smoke_test_wheel(whl)
        print("Headless smoke test: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
