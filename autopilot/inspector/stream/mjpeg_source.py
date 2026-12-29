"""MJPEG 帧源：读 HTTP multipart MJPEG 流，按 JPEG 边界切帧 → QImage。

适用：iOS WDA 9100 端口的屏幕 MJPEG、Android Appium uiautomator2 的 mjpegServer。
零额外依赖（httpx 已有，JPEG 由 Qt 原生解码）。
"""

from __future__ import annotations

import threading
from typing import Any

from .base import ScreenSource

# JPEG 起止标记与缓冲上限（8 MiB，防止畸形流无 EOI 导致内存无界增长）
_SOI = b"\xff\xd8"
_EOI = b"\xff\xd9"
_MAX_JPEG_BUF = 8 * 1024 * 1024


def _drain_jpegs(buf: bytearray) -> list[bytes]:
    """从可变 bytearray 缓冲里原地切出完整 JPEG 帧（避免 O(N^2) bytes 拼接拷贝）。"""
    frames: list[bytes] = []
    pos = 0
    while True:
        s = buf.find(_SOI, pos)
        if s < 0:
            if len(buf) > pos and buf[-1] == 0xFF:
                del buf[:-1]
            else:
                buf.clear()
            return frames
        e = buf.find(_EOI, s + 2)
        if e < 0:
            if s > 0:
                del buf[:s]
            if len(buf) > _MAX_JPEG_BUF:
                # 半帧超 8 MiB：尝试跳到最近 8 MiB 内的新 SOI，否则丢弃异常缓冲
                next_s = buf.rfind(_SOI, max(2, len(buf) - _MAX_JPEG_BUF))
                if next_s > 0:
                    del buf[:next_s]
                    pos = 0
                    continue
                if buf and buf[-1] == 0xFF:
                    del buf[:-1]
                else:
                    buf.clear()
            return frames
        if e + 2 - s > _MAX_JPEG_BUF:
            inner_s = buf.rfind(_SOI, s + 2, e)
            if inner_s > s and (e + 2 - inner_s) <= _MAX_JPEG_BUF:
                frames.append(bytes(buf[inner_s:e + 2]))
            pos = e + 2
            continue
        frames.append(bytes(buf[s:e + 2]))
        pos = e + 2


def split_jpegs(buf: bytes | bytearray) -> tuple:
    """从字节缓冲里切出完整 JPEG 帧。返回 (帧列表, 剩余缓冲)。纯函数、可测。"""
    ba = bytearray(buf)
    frames = _drain_jpegs(ba)
    return frames, bytes(ba)


class MjpegScreenSource(ScreenSource):
    def __init__(self, url: str, fallback_grab=None, fps: float = 3.0, parent=None) -> None:
        super().__init__(parent)
        self.url = url
        self._fallback_grab = fallback_grab
        self._interval_ms = int(1000 / max(0.5, fps))
        self._lock = threading.Lock()
        self._client: Any = None
        self._resp: Any = None

    def stop(self) -> None:
        with self._lock:
            self._stop = True
            resp = self._resp
            client = self._client
            self._resp = None
            self._client = None
        for handle in (resp, client):
            if handle is not None and hasattr(handle, "close"):
                # noinspection PyBroadException
                try:
                    handle.close()
                except Exception:
                    pass
        self.wait(3000)

    def _consume_stream(self, resp: Any, QImage: Any) -> None:
        with self._lock:
            if self._stop:
                if hasattr(resp, "close"):
                    # noinspection PyBroadException
                    try:
                        resp.close()
                    except Exception:
                        pass
                return
            self._resp = resp
        if hasattr(resp, "raise_for_status"):
            resp.raise_for_status()
        buf = bytearray()
        for chunk in resp.iter_bytes():
            if self._stop:
                break
            if not chunk:
                continue
            buf.extend(chunk)
            frames = _drain_jpegs(buf)
            if frames:
                jpg = frames[-1]          # 只渲染最新帧，避免滑动时积压延迟
                if self._stop:
                    break
                img = QImage.fromData(jpg)
                if not img.isNull():
                    self.publish_frame(img)

    def run(self) -> None:
        # noinspection PyUnresolvedReferences
        import httpx
        from PyQt6.QtGui import QImage
        # read 超时：WDA MJPEG 长时间无字节时 iter_bytes 会永久阻塞；超时抛错走 failed/回退
        timeout = httpx.Timeout(connect=15.0, read=10.0, write=10.0, pool=10.0)
        eof_unexpected = False
        stream_err: BaseException | None = None
        # noinspection PyBroadException
        try:
            stream_mod = getattr(httpx.stream, "__module__", "") or ""
            if stream_mod.startswith("httpx"):
                client = httpx.Client(timeout=timeout)
                with self._lock:
                    if self._stop:
                        client.close()
                        return
                    self._client = client
                with client, client.stream("GET", self.url, timeout=timeout) as resp:
                    self._consume_stream(resp, QImage)
            else:
                with httpx.stream("GET", self.url, timeout=timeout) as resp:
                    self._consume_stream(resp, QImage)
            if not self._stop:
                eof_unexpected = True
        except Exception as e:  # noqa: BLE001
            if self._stop:
                return
            stream_err = e
        finally:
            with self._lock:
                self._resp = None
                self._client = None

        if self._stop:
            return
        if stream_err is not None or eof_unexpected:
            if self._fallback_grab is not None:
                # noinspection PyUnresolvedReferences
                self.mode_changed.emit("polling-fallback")
                self._run_polling_fallback()
                return
            if stream_err is not None:
                # noinspection PyUnresolvedReferences
                self.failed.emit(f"MJPEG 流中断: {stream_err}")
            else:
                # noinspection PyUnresolvedReferences
                self.failed.emit("MJPEG 流已结束（EOF）")

    def _run_polling_fallback(self) -> None:
        """MJPEG 断流后回退截屏轮询（低帧率但可继续镜像）。"""
        from PyQt6.QtGui import QImage
        grab = self._fallback_grab
        if grab is None:
            return
        while not self._stop:
            # noinspection PyBroadException
            try:
                png = grab()
            except Exception as e:  # noqa: BLE001
                if not self._stop:
                    # noinspection PyUnresolvedReferences
                    self.failed.emit(f"MJPEG 断流且截图回退失败: {e}")
                return
            if png:
                img = QImage.fromData(png)
                if not img.isNull():
                    self.publish_frame(img)
            self.msleep(self._interval_ms)
