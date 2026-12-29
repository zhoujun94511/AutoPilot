"""设备插拔动态监测：后台轮询 Android(adb) + iOS(usbmux)，变化时发信号。

轻量、best-effort：工具缺失/出错只当「无设备」，不抛、不刷屏。仅在设备集合变化时发信号。
"""

from __future__ import annotations

import sys
from collections import Counter

from PyQt6.QtCore import QThread, pyqtSignal


def parse_adb_states(text: str) -> list:
    """解析 `adb devices` 输出为 [(serial, state), …]（纯函数、可测）。

    state 常见：device(就绪) / offline(掉线) / unauthorized(未授权) / no permissions 等。"""
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split(None, 1)
        if len(parts) >= 2:
            raw_state = parts[1].strip()
            state = "no permissions" if raw_state.startswith("no permissions") else raw_state.split()[0]
            out.append((parts[0], state))
    return out


def parse_adb_devices(text: str) -> list[str]:
    """取已授权(device 状态)的序列号——只有这些才能真正检视/镜像（纯函数、可测）。"""
    return [s for s, st in parse_adb_states(text) if st == "device"]


def parse_pmd3_usbmux(stdout: str) -> list[str]:
    """解析 `pymobiledevice3 usbmux list` 的 JSON，取设备 UDID（纯函数、可测）。"""
    from ..mobile.ios_devices import parse_usbmux_list

    return [d.udid for d in parse_usbmux_list(stdout or "")]


class DeviceMonitor(QThread):
    changed = pyqtSignal(list, list)   # (android 序列号列表, iOS UDID 列表)
    androidDiagnosticChanged = pyqtSignal(str)

    def __init__(self, interval: float = 3.0, parent=None) -> None:
        super().__init__(parent)
        self.interval = interval
        self._stop = False
        self._last = None
        self._android_hint = ""

    def run(self) -> None:
        while not self._stop:
            snap = (tuple(self._android()), tuple(self._ios()))
            if snap != self._last:
                self._last = snap
                # noinspection PyUnresolvedReferences
                self.changed.emit(list(snap[0]), list(snap[1]))
            for _ in range(max(1, int(self.interval * 10))):
                if self._stop:
                    return
                self.msleep(100)

    def stop(self) -> None:
        self._stop = True
        self.wait(2500)

    def _android(self) -> list[str]:
        # noinspection PyBroadException
        try:
            from ..mobile import adb
            exe = adb.ensure_adb()
            if not exe:
                self._set_android_hint("未找到 Android ADB。请恢复项目内 platform-tools，或将 adb 添加到 PATH")
                return []
            states = parse_adb_states(adb.run_adb(["devices"]))
            self._diagnose_android(states, adb)        # offline/unauthorized → 提示 + 自动重连
            return [s for s, st in states if st == "device"]
        except Exception:
            self._set_android_hint("ADB 设备检测失败。请运行 adb devices 检查连接。")
            return []

    @property
    def android_hint(self) -> str:
        """最近一次 ADB 探测得到的操作提示。"""
        return self._android_hint

    def _set_android_hint(self, hint: str) -> None:
        if self._android_hint != hint:
            self._android_hint = hint
            # noinspection PyUnresolvedReferences
            self.androidDiagnosticChanged.emit(hint)

    def _diagnose_android(self, states: list, adb) -> None:
        """已插上但非 device 态(offline/unauthorized)的设备：别静默当「无」，给可操作提示；
        offline 多为 USB/驱动抖动 → 自动 `adb reconnect offline` 尝试恢复。仅在异常集变化时动作。"""
        problems = sorted((s, st) for s, st in states if st != "device")
        counts = Counter(state for _, state in problems)
        messages = {
            "unauthorized": "设备未授权，请解锁手机并确认「允许 USB 调试」",
            "no permissions": "设备缺少 USB 访问权限，请检查主机 udev 规则并重新连接",
            "offline": "设备已离线，请重新连接 USB",
        }
        self._set_android_hint("\n".join(
            f"{counts[state]} 台 Android {message}" for state, message in messages.items() if counts[state]
        ))
        if problems == getattr(self, "_last_adb_problems", None):
            return                                     # 状态没变，不重复提示/重连（防刷屏）
        self._last_adb_problems = problems
        if not problems:
            return
        from ..runtime.log import get_logger
        log = get_logger("设备")
        if counts["offline"]:
            log.warning("%d 台 Android 设备已离线，正在尝试自动重连。若无效请重插 USB。", counts["offline"])
            # noinspection PyBroadException
            try:
                adb.run_adb(["reconnect", "offline"])
            except Exception:
                pass
        if counts["unauthorized"]:
            log.warning("%d 台 Android 设备未授权，请在手机上确认「允许 USB 调试」。", counts["unauthorized"])

    @staticmethod
    def list_ios() -> list[str]:
        """公开的 iOS UDID 列举(供工具/外部调用，避免触碰内部 _ios)。"""
        return DeviceMonitor._ios()

    @staticmethod
    def _ios() -> list[str]:
        """优先进程内 usbmux 列举（快、零 spawn）；不可用才回退子进程。

        原先每 3s spawn 一个 `python -m pymobiledevice3`，冷启动常 >8s 超时 → iOS 恒为空。
        进程内 list_devices 仅首次 import 有成本，之后毫秒级。"""
        devs = DeviceMonitor._ios_inproc()
        if devs is not None:
            return devs
        # noinspection PyBroadException
        try:
            from ..runtime.subproc import run as _run

            r = _run([sys.executable, "-m", "pymobiledevice3", "usbmux", "list"],
                     capture_output=True, timeout=15)
            return parse_pmd3_usbmux((r.stdout or b"").decode("utf-8", "replace"))
        except Exception:
            return []

    @staticmethod
    def _ios_inproc():
        """进程内 pymobiledevice3 列举 UDID；不可用返回 None（区别于「空列表=无设备」）。"""
        # noinspection PyBroadException
        try:
            import asyncio
            from pymobiledevice3.usbmux import list_devices
            res = list_devices()
            if asyncio.iscoroutine(res):
                res = asyncio.run(res)        # 该版本 list_devices 是协程
            out, seen = [], set()
            for d in res or []:
                uid = getattr(d, "serial", None) or getattr(d, "udid", None)
                if uid and uid not in seen:
                    seen.add(uid)
                    out.append(uid)
            return out
        except Exception:
            return None
