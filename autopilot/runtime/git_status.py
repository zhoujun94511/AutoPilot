"""Git 工作区状态与 HEAD 文件读取辅助模块（无头运行安全，禁止 shell=True）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import subproc


def _normalize_git_path(raw: str) -> str:
    path = raw.strip()
    if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
        path = path[1:-1]
    return path.replace("\\", "/")


def parse_porcelain_status(output: str) -> dict[str, str]:
    """解析 ``git status --porcelain`` 输出为 ``{相对路径: 状态码}`` 字典。

    状态码示例：``"M"``、``"A"``、``"D"``、``"R"``、``"MM"``、``"??"``。
    重命名记录 ``R  old -> new`` 以目标路径 ``new`` 为键。
    """
    result: dict[str, str] = {}
    if not output:
        return result

    for line in output.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        raw_path = line[3:]
        if not raw_path.strip():
            continue
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        norm_path = _normalize_git_path(raw_path)
        if not norm_path:
            continue
        code = "??" if xy == "??" else xy.strip()
        if code:
            result[norm_path] = code
    return result


def get_repo_status(repo_dir: Path, *, timeout_s: float = 5.0) -> dict[str, str]:
    """返回指定目录所属 Git 仓库的文件状态映射；非仓库或 git 不可用时返回空字典。"""
    repo_path = Path(repo_dir)
    if not repo_path.exists():
        return {}
    try:
        proc = subproc.run(
            ["git", "-c", "core.quotepath=false", "-C", str(repo_path), "status", "--porcelain"],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    return parse_porcelain_status(proc.stdout)


def get_file_head_content(
    repo_dir: Path,
    rel_path: str,
    *,
    timeout_s: float = 5.0,
) -> str | None:
    """读取仓库 ``HEAD:<rel_path>`` 内容；不可用或文件不在 HEAD 时返回 ``None``。"""
    repo_path = Path(repo_dir)
    norm_rel = _normalize_git_path(rel_path).lstrip("/")
    if not repo_path.exists() or not norm_rel:
        return None
    try:
        proc = subproc.run(
            ["git", "-C", str(repo_path), "show", f"HEAD:{norm_rel}"],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout
