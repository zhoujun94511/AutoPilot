"""工程制品 ArtifactManifest 生成（写入 zip 根或 arcroot 下的 manifest.json）。"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .entries import list_runnable_entries
from .pack import (
    _EXCLUDED_FILENAMES,
    _INCLUDE_SUFFIXES,
    _MAX_FILE_BYTES,
    _SKIP_DIR_NAMES,
    _SKIP_SUFFIXES,
)


def _is_included_file(filename: str) -> bool:
    lower = filename.lower()
    if lower.startswith(".") or lower in _EXCLUDED_FILENAMES:
        return False
    if lower.endswith(".authoring.trace.json"):
        return False
    if any(lower.endswith(s) for s in _SKIP_SUFFIXES):
        return False
    return any(lower.endswith(s) for s in _INCLUDE_SUFFIXES)


def iter_project_files(project_dir: str) -> list[tuple[str, str]]:
    """返回 [(abs_path, rel_posix), ...]。"""
    root = os.path.abspath(project_dir)
    out: list[tuple[str, str]] = []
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
            full = os.path.join(dirpath, fn)
            if os.path.islink(full):
                continue
            try:
                if os.path.getsize(full) > _MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            rel = os.path.relpath(full, root).replace("\\", "/")
            out.append((full, rel))
    out.sort(key=lambda x: x[1])
    return out


# noinspection PyUnresolvedReferences
def content_sha256(project_dir: str) -> str:
    """对工程纳入文件按路径排序做内容哈希（稳定，不依赖最终 zip 包装）。"""
    h = hashlib.sha256()
    for full, rel in iter_project_files(project_dir):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        with open(full, "rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        h.update(b"\0")
    return h.hexdigest()


def _case_capabilities(data: dict[str, Any], capabilities: set[str]) -> None:
    from .binding_coverage import active_steps

    platform = str(data.get("platform") or "").lower()
    if platform in ("http", "android", "ios", "web"):
        capabilities.add(platform)
    for node in active_steps(data):
        keyword = str(node.get("step") or "")
        params = node.get("params")
        params = params if isinstance(params, dict) else {}
        if keyword.startswith(("http_", "json_")) or (keyword == "intent_act" and params.get("channel") == "http"):
            capabilities.add("http")
        elif keyword.startswith("web_") and not keyword.startswith("web_common_"):
            capabilities.add("web")
        elif keyword.startswith(("appium_", "mobile_", "native_")):
            mobile_platform = str(params.get("type") or platform).lower()
            if mobile_platform in ("ios", "android"):
                capabilities.add(mobile_platform)


def build_artifact_manifest(
    project_dir: str,
    *,
    project_id: str = "",
    artifact_version: str = "",
    required_runtime_version: str = "0.1.0",
    change_summary: str = "",
) -> dict[str, Any]:
    root = os.path.abspath(project_dir)
    entries = list_runnable_entries(root)
    case_index: list[dict[str, str]] = []
    from .binding_coverage import binding_coverage
    from .case_trace import load_tc_yaml
    from ..intent.bindings import binding_path

    capabilities: set[str] = set()
    incomplete = set()
    intent_total = bound_total = 0
    for e in entries:
        rel = e.get("path") or ""
        item: dict[str, str] = {"relative_path": rel}
        if (e.get("kind") or "") == "case":
            data = load_tc_yaml(str(Path(root) / rel)) or {}
            _case_capabilities(data, capabilities)
            for key in ("revision_id", "automation_case_id", "logical_case_id", "case_key"):
                if data.get(key):
                    item[key] = str(data[key])
            if lid := item.get("logical_case_id"):
                total, bound = binding_coverage(root, lid, data)
                intent_total += total
                bound_total += bound
                if bound < total:
                    incomplete.add(lid)
        case_index.append(item)

    version = (artifact_version or "").strip() or datetime.now(timezone.utc).strftime(
        "%Y.%m.%d.%H%M%S"
    )
    # Intent Binding 约定路径；有文件或目录时声明，便于 Runner 定位
    bindings_dir = Path(root) / "bindings"
    logical_ids = sorted({item["logical_case_id"] for item in case_index if item.get("logical_case_id")})
    binding_file_count = sum(1 for path in bindings_dir.glob("*.json") if path.is_file())
    missing_binding = [cid for cid in logical_ids if not binding_path(root, cid).is_file()]
    out: dict[str, Any] = {
        "schema_version": "1.0",
        "artifact_id": "",  # 上传后由 Platform 分配
        "artifact_version": version,
        "project_id": (project_id or "").strip(),
        "sha256": content_sha256(root),
        "created_from_revision": uuid.uuid4().hex,
        "git_commit": _try_git_commit(root),
        "required_runtime_version": required_runtime_version or "0.1.0",
        "required_capabilities": sorted(capabilities),
        "entry_paths": [e.get("path") or "" for e in entries if e.get("path")],
        "case_index": case_index,
        "change_summary": change_summary or "",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if bindings_dir.is_dir():
        out["bindings_glob"] = "bindings/*.json"
    if logical_ids:
        if incomplete:
            hint = f"当前版本有 {bound_total}/{intent_total} 个意图步骤具备已确认绑定，其余步骤需要验证。"
        elif intent_total:
            hint = f"当前版本的 {intent_total} 个意图步骤均有已确认绑定。"
        else:
            hint = "该制品的逻辑用例没有启用的意图步骤。"
        out["intent_readiness"] = {
            "logical_case_count": len(logical_ids),
            "binding_file_count": binding_file_count,
            "missing_binding_case_ids": missing_binding[:50],
            "incomplete_binding_case_ids": sorted(incomplete)[:50],
            "intent_step_count": intent_total,
            "bound_intent_step_count": bound_total,
            "hint": hint,
        }
    return out


def _try_git_commit(root: str) -> str:
    import subprocess

    from ..runtime.subproc import check_output

    try:
        out = check_output(
            ["git", "-C", root, "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return out.decode("utf-8", errors="ignore").strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def write_manifest_json(project_dir: str, manifest: dict[str, Any]) -> Path:
    path = Path(project_dir) / "manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
