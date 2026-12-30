"""把工程目录打成 zip：仅纳入远程批跑所需资源。

必要：用例/套件/计划/对象库/自定义关键字/数据配置，以及 picture:: 等可能引用的图片与常用数据文件。
排除：VCS/虚拟环境/缓存、本机报告与日志、安装包（应走应用资源）、大体积媒体与备份等。
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path

try:
    from ..authoring.gate import ReleaseApproval, pending_case_digest
except ImportError:  # headless autopilot-core wheel omits autopilot.authoring
    from dataclasses import dataclass, field

    @dataclass
    class ReleaseApproval:  # type: ignore[no-redef]
        actor: str = ""
        approved_at: str = ""
        digests: dict[str, str] = field(default_factory=dict)

    def pending_case_digest(_root: Path, _rel: str, _content: bytes) -> str:
        return ""

# 目录名整段跳过（任意层级）
_SKIP_DIR_NAMES = {
    ".git",
    ".svn",
    ".hg",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "node_modules",
    ".idea",
    ".vscode",
    ".cursor",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
    "reports",
    "logs",
    "log",
    "dist",
    "build",
    "__macosx",
}

# 远程执行不需要的后缀（安装包走 app-builds）
_SKIP_SUFFIXES = (
    ".pyc",
    ".pyo",
    ".apk",
    ".aab",
    ".apks",
    ".xapk",
    ".ipa",
    ".app",
    ".exe",
    ".msi",
    ".dmg",
    ".deb",
    ".rpm",
    ".zip",
    ".7z",
    ".rar",
    ".tar",
    ".gz",
    ".tgz",
    ".log",
    ".tmp",
    ".bak",
    ".swp",
    ".html",
    ".htm",
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".ppt",
    ".pptx",
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".webm",
    ".mp3",
    ".wav",
    ".flac",
    ".ds_store",
)

# 白名单：工程模型资源 + 图像定位 + 常见数据驱动附件
_INCLUDE_SUFFIXES = (
    ".tc.yaml",
    ".ts.yaml",
    ".tp.yaml",
    ".map.yaml",
    ".ks.yaml",
    ".tc",
    ".ts",
    ".tp",
    ".map",
    ".ks",
    ".yaml",
    ".yml",
    ".properties",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".gif",
    ".csv",
    ".tsv",
    ".json",
    ".xml",
    ".txt",
    ".xlsx",
    ".xlsm",
)

# 单文件上限，防止误放巨大媒体/安装包漏网
_MAX_FILE_BYTES = 25 * 1024 * 1024


def skipped_large_file_warnings(skipped: list[str]) -> list[str]:
    """超过单文件上限、未打入制品的路径。整包仍成功，调用方负责提示。"""
    if not skipped:
        return []
    shown = skipped[:5]
    lines = [f"已跳过超过 25MB 的文件：{path}" for path in shown]
    extra = len(skipped) - len(shown)
    if extra:
        lines.append(f"另有 {extra} 个文件超过 25MB，未打入制品")
    return lines


_EXCLUDED_FILENAMES = frozenset({
    "thumbs.db",
    "desktop.ini",
    "manifest.json",
    "_authoring_release.json",
    "_authoring_trace.json",
})


def _is_included_file(filename: str) -> bool:
    lower = filename.lower()
    if lower.startswith(".") or lower in _EXCLUDED_FILENAMES:
        return False
    if lower.endswith(".authoring.trace.json"):
        return False
    if any(lower.endswith(s) for s in _SKIP_SUFFIXES):
        return False
    return any(lower.endswith(s) for s in _INCLUDE_SUFFIXES)


def zip_project_dir(
    project_dir: str,
    *,
    arcroot: str = "",
    project_id: str = "",
    artifact_version: str = "",
    required_runtime_version: str = "",
    write_manifest: bool = True,
    skipped: list[str] | None = None,
    authoring_approval: ReleaseApproval | None = None,
) -> bytes:
    """打包工程中远程批跑必要文件；默认写入 ArtifactManifest（manifest.json）。"""
    root = os.path.abspath(project_dir)
    if not os.path.isdir(root):
        raise FileNotFoundError(f"not a directory: {project_dir}")
    default_root = os.path.basename(root).lstrip(".") or "project"
    name = (arcroot or default_root).strip().lstrip(".") or "project"

    manifest_bytes: bytes | None = None
    if write_manifest:
        from .manifest import build_artifact_manifest

        try:
            from autopilot import __version__ as ap_ver
        except ImportError:
            ap_ver = "0.1.0"
        man = build_artifact_manifest(
            root,
            project_id=project_id,
            artifact_version=artifact_version,
            required_runtime_version=required_runtime_version or str(ap_ver),
        )
        manifest_bytes = (json.dumps(man, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    from .entries import entry_kind

    overrides: dict[str, str] = {}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if manifest_bytes is not None:
            zf.writestr(f"{name}/manifest.json", manifest_bytes)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d
                for d in dirnames
                if d not in _SKIP_DIR_NAMES
                and not d.startswith(".")
                and not os.path.islink(os.path.join(dirpath, d))
            ]
            for fn in filenames:
                if not _is_included_file(fn):
                    continue
                # 避免把旧的/半成品 manifest 覆盖我们刚写入的规范版本
                if fn.lower() == "manifest.json":
                    continue
                full = os.path.join(dirpath, fn)
                if os.path.islink(full):
                    continue
                rel = os.path.relpath(full, root).replace("\\", "/")
                try:
                    if os.path.getsize(full) > _MAX_FILE_BYTES:
                        if skipped is not None:
                            skipped.append(rel)
                        continue
                except OSError:
                    continue
                if entry_kind(rel) == "case":
                    content = Path(full).read_bytes()
                    digest = pending_case_digest(Path(root), rel, content)
                    if digest:
                        if (authoring_approval is None or not authoring_approval.actor
                                or authoring_approval.digests.get(rel) != digest):
                            raise ValueError(f"AI 草稿尚未验证或已修改，请重新确认：{rel}")
                        overrides[rel] = digest
                    zf.writestr(f"{name}/{rel}", content)
                elif rel != "_authoring_release.json":
                    zf.write(full, f"{name}/{rel}")
        if overrides and authoring_approval:
            zf.writestr(f"{name}/_authoring_release.json", json.dumps({
                "approved_by": authoring_approval.actor,
                "approved_at": authoring_approval.approved_at,
                "cases": overrides,
            }, ensure_ascii=False))
    return buf.getvalue()
