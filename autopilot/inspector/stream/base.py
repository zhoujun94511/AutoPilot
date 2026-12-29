"""屏幕帧源抽象基类：统一 start/stop + frame(QImage)/failed(str) 信号。

各具体源(MJPEG / scrcpy / 轮询)继承并实现 run()，在后台线程产帧；
Inspector 只依赖此抽象，不关心底层取流方式 —— 帧源与渲染/检视完全解耦。
"""

from __future__ import annotations

import threading

from PyQt6.QtCore import QThread, pyqtSignal


class ScreenSource(QThread):
    frame = pyqtSignal(object)     # 一帧 QImage
    frameReady = pyqtSignal()      # 最新帧就绪（供 UI 合并消费，避免 60fps 跨线程堆积）
    failed = pyqtSignal(str)       # 取流失败原因
    mode_changed = pyqtSignal(str) # 实际帧源切换（如 mjpeg → 截图轮询）

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._stop = False
        self.setup_failed = False
        self._frame_lock = threading.Lock()
        self._pending_frame = None
        self._coalesce_enabled = False

    def enable_frame_coalescing(self, enabled: bool = True) -> None:
        with self._frame_lock:
            self._coalesce_enabled = bool(enabled)
            if not enabled:
                self._pending_frame = None

    def publish_frame(self, img) -> None:
        """向 UI 发布帧：开启合并时只保留最新一帧并在空→非空时发轻量信号。"""
        with self._frame_lock:
            coalesce = self._coalesce_enabled
            if coalesce:
                should_notify = self._pending_frame is None
                self._pending_frame = img
        if coalesce:
            if should_notify:
                # noinspection PyUnresolvedReferences
                self.frameReady.emit()
            return
        # noinspection PyUnresolvedReferences
        self.frame.emit(img)

    def take_latest_frame(self):
        """取出并清空最新待消费帧（UI 线程调用）。"""
        with self._frame_lock:
            img = self._pending_frame
            self._pending_frame = None
            return img

    def stop(self) -> None:
        self._stop = True
        with self._frame_lock:
            self._pending_frame = None
        self.wait(3000)

    # 子类实现 run()：循环产帧，期间检查 self._stop
    def run(self) -> None:  # pragma: no cover - 抽象
        raise NotImplementedError
