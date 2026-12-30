"""本机 TestRunner 子进程：把 USB 设备心跳上报到 Platform TR 池。

通过 ``python -m <module>`` 拉起 Agent（HTTP 客户端），
不 import Platform 服务端鉴权实现。

模块名默认 ``autopilot.runner``，可用环境变量 ``MC_RUNNER_MODULE`` 覆盖。
分发给用户的 IDE 只带本模块，不查找、不加载 Autopilot-Platform。
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from ..runtime import subproc

DEFAULT_RUNNER_MODULE = "autopilot.runner"
_SAFE_RUNNER_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _sanitize_runner_filename(runner_id: str) -> str:
    """净化用于日志/状态文件名的 runner_id，拒绝 '..' 及非法路径字符。"""
    raw = (runner_id or "").strip()
    if ".." in raw:
        raise ValueError(f"非法的 runner_id（不允许包含 '..'）：{runner_id!r}")
    sanitized = _SAFE_RUNNER_ID_RE.sub("_", raw).strip("._")
    if not sanitized or ".." in sanitized:
        raise ValueError(f"非法的 runner_id：{runner_id!r}")
    return sanitized


def runner_module_name() -> str:
    """Runner 可执行模块（``python -m`` 目标）。"""
    return (os.environ.get("MC_RUNNER_MODULE") or DEFAULT_RUNNER_MODULE).strip() or DEFAULT_RUNNER_MODULE


def default_local_runner_id() -> str:
    """IDE 本机 Runner ID：加 ``-ide-`` 前缀，避免与 CLI 默认 ID 同构抢注册。"""
    host = socket.gethostname() or "host"
    return f"{host}-ide-{uuid.getnode():x}"


class LocalRunnerProcess:
    """IDE 托管的本机 Runner 生命周期。"""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self.runner_id: str = ""
        self.server: str = ""
        self._log_path: Optional[Path] = None
        self._stop_path: Optional[Path] = None
        self._atexit_registered: bool = False

    @property
    def running(self) -> bool:
        proc = self._proc
        if proc is None:
            return False
        if proc.poll() is not None:
            # 进程已退出：清句柄，避免 Start 一直灰掉
            self._clear_finished_process()
            return False
        return True

    @property
    def last_log_path(self) -> Optional[Path]:
        return self._log_path

    def start(
        self,
        server: str,
        token: str,
        *,
        runner_id: str | None = None,
        poll_interval: float = 3.0,
    ) -> str:
        if self.running:
            raise RuntimeError("本机 Runner 已在运行")
        url = (server or "").strip().rstrip("/")
        if not url:
            raise ValueError("未配置管理台服务器 URL")
        tok = (token or "").strip()
        if not tok:
            raise ValueError(
                "未配置 API Token（连接设置中的 API Token；禁止空值回落默认弱令牌）"
            )

        mod = runner_module_name()
        try:
            __import__(mod)
        except ImportError as exc:
            raise RuntimeError(
                f"未找到 Runner 模块 {mod!r}。默认入口为 autopilot.runner（本仓）。"
                f"若使用 Platform Agent：先 pip install -e \".[runner]\"（Autopilot-Platform），"
                f"再设 MC_RUNNER_MODULE=autopilot_platform.runner。"
                f"原始错误: {exc}"
            ) from exc

        rid = (runner_id or "").strip() or default_local_runner_id()
        safe_rid = _sanitize_runner_filename(rid)
        cmd = [
            sys.executable,
            "-m",
            mod,
            "--server",
            url,
            "--token-env",
            "MC_API_TOKEN",
            "--runner-id",
            rid,
            "--poll-interval",
            str(poll_interval),
        ]
        log_dir = Path(tempfile.gettempdir()) / "autopilot_local_runner"
        log_dir.mkdir(parents=True, exist_ok=True)
        self._log_path = log_dir / f"{safe_rid}.log"
        # 启动前若单个本地 Runner 日志超过 5MB 则轮转，并清理 14 天前旧日志
        try:
            if self._log_path.is_file() and self._log_path.stat().st_size > 5_000_000:
                bak = self._log_path.with_suffix(".log.1")
                os.replace(self._log_path, bak)
            import time as _time

            cutoff = _time.time() - 14 * 86400
            for old_f in log_dir.glob("*.log*"):
                if old_f.is_file() and old_f != self._log_path and old_f.stat().st_mtime < cutoff:
                    old_f.unlink(missing_ok=True)
        except OSError:
            pass
        log_f = open(self._log_path, "ab", buffering=0)
        kwargs: dict = {
            # Keep the Python module importable from a source checkout without holding the
            # currently opened project's directory as the long-running child's working dir.
            "cwd": Path(__file__).resolve().parents[2],
            "stdout": log_f,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True

        env = os.environ.copy()
        env["MC_SERVER"] = url
        env["MC_API_TOKEN"] = tok
        env["MC_RUNNER_ID"] = rid
        stop_path = log_dir / f"stop-{uuid.uuid4().hex}"
        env["MC_RUNNER_STOP_FILE"] = str(stop_path)
        try:
            self._proc = subprocess.Popen(cmd, env=env, **kwargs)
        finally:
            # 子进程已继承 fd；父进程可关闭写入端句柄引用计数
            try:
                log_f.close()
            except OSError:
                pass
        self.runner_id = rid
        self.server = url
        self._stop_path = stop_path
        import atexit

        if not getattr(self, "_atexit_registered", False):
            self._atexit_registered = True
            atexit.register(self.stop)
        return rid

    def _clear_finished_process(self) -> None:
        self._proc = None
        if self._stop_path is not None:
            try:
                self._stop_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._stop_path = None

    def stop(self, *, timeout: float = 10.0) -> bool:
        """请求停止领取和执行；等待超时后升级为 terminate/kill，防止关窗残留孤儿进程。"""
        proc = self._proc
        if proc is None:
            return False
        if proc.poll() is not None:
            self._clear_finished_process()
            return True
        if self._stop_path is not None:
            try:
                self._stop_path.touch()
            except OSError:
                pass
        try:
            proc.wait(timeout=timeout)
            self._clear_finished_process()
            return True
        except subprocess.TimeoutExpired:
            if timeout <= 0:
                return False
        # 协作停止超时且仍在运行：升级强制终止整个进程树（防止父进程退出后子进程泄漏）
        pid = getattr(proc, "pid", None)
        children = []
        if isinstance(pid, int) and pid > 0:
            # noinspection PyBroadException
            try:
                import psutil

                children = psutil.Process(pid).children(recursive=True)
            except Exception:
                children = []
        if proc.poll() is None and sys.platform == "win32" and isinstance(pid, int) and pid > 0:
            # Windows 下先按进程树终止，避免父进程先退导致子进程成为孤儿
            # noinspection PyBroadException
            try:
                subproc.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )
            except Exception:
                pass
        for child in children:
            # noinspection PyBroadException
            try:
                child.terminate()
            except Exception:
                pass
        if proc.poll() is None:
            # noinspection PyBroadException
            try:
                proc.terminate()
            except Exception:
                pass
            grace = min(1.5, max(0.2, float(timeout)))
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        for child in children:
            # noinspection PyBroadException
            try:
                if child.is_running():
                    child.kill()
            except Exception:
                pass
        if proc.poll() is None:
            # noinspection PyBroadException
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        self._clear_finished_process()
        return True
