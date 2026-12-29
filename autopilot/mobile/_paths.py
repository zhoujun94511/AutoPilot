"""移动端设备层共享路径（支持 ``AUTOPILOT_RESOURCES_DIR`` 与仓库根 ``resources/``）。"""

from __future__ import annotations

import os
from pathlib import Path

# autopilot/mobile/_paths.py → 上溯三级到仓库根
REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def resources_dir() -> Path:
    """解析移动端内置二进制资源目录（优先 ``AUTOPILOT_RESOURCES_DIR``，兼容 wheel 安装态）。"""
    env = (os.environ.get("AUTOPILOT_RESOURCES_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    return REPO_ROOT / "resources"
