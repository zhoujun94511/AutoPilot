"""IDE 实时镜像专用的 iOS 27+ 免 WDA CoreDevice 共享会话与 HID 控制器。

只供 AutoPilot IDE 实时镜像（``autopilot.inspector.stream`` / ``device_mirror``）使用，
不属于双仓同构执行核，不进入 ``ap/``。当设备 < iOS 27、显式指定 ``IOS_CONTROL_MODE=wda``
或用户点击检视器 UI 树快照时，自动回退原有 WDA / Appium 控制链路。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import struct
import threading
from collections.abc import Coroutine
from contextlib import suppress
from typing import Any, Callable, TypeVar

from .ios_hevc import await_until_stopped

_log = logging.getLogger(__name__)
_T = TypeVar("_T")

_BUTTON_MAP: dict[str, tuple[int, int, float]] = {
    "home": (0x0C, 0x40, 0.05),
    "lock": (0x0C, 0x30, 0.08),
    "volumeup": (0x0C, 0xE9, 0.05),
    "volumedown": (0x0C, 0xEA, 0.05),
    "brightnessdown": (0x0C, 0x70, 0.025),
    "brightnessup": (0x0C, 0x6F, 0.025),
}

_KEY_CMD = 0xE3
_KEY_V = 0x19
_SPECIAL_KEY_USAGE: dict[str, int] = {
    "\b": 0x2A,
    "\n": 0x28,
    "\t": 0x2B,
    " ": 0x2C,
}


def coredevice_hid_api_available() -> bool:
    try:
        from pymobiledevice3.remote.core_device.hid_service import (  # noqa: F401
            IndigoHIDService,
            UniversalHIDServiceService,
        )
        from pymobiledevice3.remote.core_device.screen_stream import (  # noqa: F401
            open_media_receiver,
        )
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel  # noqa: F401
    except ImportError:
        return False
    return True


def coredevice_control_enabled() -> bool:
    mode = os.getenv("IOS_CONTROL_MODE", "auto").strip().lower()
    return mode != "wda" and coredevice_hid_api_available()


def normalize_orientation(val: Any) -> str:
    name = str(getattr(val, "name", val) or "").upper()
    if "UPSIDE" in name:
        return "PORTRAIT_UPSIDEDOWN"
    if "LANDSCAPE_RIGHT" in name or name.endswith("RIGHT"):
        return "LANDSCAPE_RIGHT"
    if "LANDSCAPE_LEFT" in name or name.endswith("LEFT") or "LANDSCAPE" in name:
        return "LANDSCAPE_LEFT"
    return "PORTRAIT"


def to_hid_point(
    x: float,
    y: float,
    width: int,
    height: int,
    orientation: str = "PORTRAIT",
) -> tuple[int, int]:
    w = max(1, int(width))
    h = max(1, int(height))
    orient = (orientation or "PORTRAIT").upper()
    if orient in ("LANDSCAPE", "LANDSCAPE_LEFT", "LANDSCAPE_RIGHT"):
        nx = max(0.0, min(1.0, float(x) / float(max(w, h))))
        ny = max(0.0, min(1.0, float(y) / float(min(w, h))))
        if orient == "LANDSCAPE_RIGHT":
            px, py = 1.0 - ny, nx
        else:
            px, py = ny, 1.0 - nx
    elif orient in ("UIA_DEVICE_ORIENTATION_PORTRAIT_UPSIDEDOWN", "PORTRAIT_UPSIDEDOWN"):
        px = 1.0 - max(0.0, min(1.0, float(x) / float(w)))
        py = 1.0 - max(0.0, min(1.0, float(y) / float(h)))
    else:
        px = max(0.0, min(1.0, float(x) / float(w)))
        py = max(0.0, min(1.0, float(y) / float(h)))
    return int(round(px * 65535)), int(round(py * 65535))


class CoreDeviceSession:
    """IDE 实时镜像共享的单设备 UserspaceRsdTunnel 会话。"""

    def __init__(
        self,
        udid: str,
        *,
        connect_timeout: float = 20.0,
        on_orientation: Callable[[str], None] | None = None,
    ) -> None:
        self.udid = udid
        self.connect_timeout = float(connect_timeout)
        self._on_orientation = on_orientation
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._stop_event: asyncio.Event | None = None
        self._closing = threading.Event()
        self._error: BaseException | None = None
        self._tunnel: Any = None
        self._rsd: Any = None
        self._alive = False
        self._starting = False
        self._media_stream_active = False
        self._uni_hid: Any = None
        self._indigo_hid: Any = None
        self._keyboard_id: int | None = None
        self._hid_lock: asyncio.Lock | None = None

    @property
    def hid_lock(self) -> asyncio.Lock:
        if self._hid_lock is None:
            self._hid_lock = asyncio.Lock()
        return self._hid_lock

    @property
    def alive(self) -> bool:
        return bool(
            self._alive
            and not self._closing.is_set()
            and self._thread is not None
            and self._thread.is_alive()
            and self._loop is not None
            and self._loop.is_running()
            and self._rsd is not None
        )

    @property
    def rsd(self) -> Any:
        return self._rsd

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    @property
    def media_stream_active(self) -> bool:
        return bool(self._media_stream_active and self.alive)

    def set_media_stream_active(self, active: bool) -> None:
        self._media_stream_active = bool(active)

    def start(self) -> None:
        is_initiator = False
        with self._lock:
            if self.alive:
                return
            if not self._starting:
                self._starting = True
                is_initiator = True
                self._closing.clear()
                self._ready.clear()
                self._error = None
                self._alive = False
                self._thread = threading.Thread(
                    target=self._thread_main,
                    name=f"ide-coredevice-{self.udid[:8]}",
                    daemon=True,
                )
                self._thread.start()
        if not self._ready.wait(self.connect_timeout + 5.0):
            if is_initiator:
                self.close()
            raise RuntimeError("CoreDevice 隧道建立超时")
        with self._lock:
            err = self._error
            alive = self.alive
        if isinstance(err, BaseException):
            if is_initiator:
                self.close()
            raise RuntimeError(f"CoreDevice 隧道连接失败: {err}") from err
        if not alive:
            raise RuntimeError("CoreDevice 隧道未能保持就绪")

    def close(self) -> None:
        self._closing.set()
        with self._lock:
            loop = self._loop
            stop_ev = self._stop_event
            thread = self._thread
            self._alive = False
            self._starting = False
            self._media_stream_active = False
        tunnel = self._tunnel
        tun = getattr(tunnel, "tun", None) if tunnel is not None else None
        for sock in (getattr(tun, "_peer", None), getattr(tun, "_pend", None)):
            if sock is not None and callable(getattr(sock, "close", None)):
                with suppress(Exception):
                    sock.close()
        if loop is not None and loop.is_running() and stop_ev is not None:
            with suppress(Exception):
                loop.call_soon_threadsafe(stop_ev.set)
        self._ready.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        with self._lock:
            if thread is None or not thread.is_alive():
                self._thread = None
                self._loop = None
                self._stop_event = None
                self._rsd = None
                self._tunnel = None
                self._uni_hid = None
                self._indigo_hid = None
                self._keyboard_id = None

    def run(self, coro: Coroutine[Any, Any, _T], timeout: float = 15.0) -> _T:
        try:
            if not self.alive:
                if self._closing.is_set():
                    raise RuntimeError("CoreDevice 会话已关闭")
                self.start()
            loop = self._loop
            if loop is None or not loop.is_running():
                raise RuntimeError("CoreDevice 会话未连接")
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except BaseException:
            coro.close()
            raise
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            fut.cancel()
            raise RuntimeError("CoreDevice 操作超时") from exc

    async def get_universal_hid(self) -> Any:
        from pymobiledevice3.remote.core_device.hid_service import (
            UniversalHIDServiceService,
        )

        if self._uni_hid is None:
            svc = UniversalHIDServiceService(self._rsd)
            await svc.connect()
            self._uni_hid = svc
        return self._uni_hid

    async def get_keyboard_service_id(self) -> int:
        if self._keyboard_id is None:
            uni = await self.get_universal_hid()
            self._keyboard_id = int(await uni.create_keyboard_service())
        return self._keyboard_id

    async def get_indigo_hid(self) -> Any:
        from pymobiledevice3.remote.core_device.hid_service import IndigoHIDService

        if self._indigo_hid is None:
            svc = IndigoHIDService(self._rsd)
            await svc.connect()
            self._indigo_hid = svc
        return self._indigo_hid

    async def reset_hid(self) -> None:
        for attr in ("_uni_hid", "_indigo_hid"):
            svc = getattr(self, attr, None)
            setattr(self, attr, None)
            if svc is not None:
                with suppress(Exception):
                    await svc.close()
        self._keyboard_id = None

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._lifecycle())
        except Exception as exc:  # noqa: BLE001
            self._error = exc
        finally:
            with self._lock:
                self._alive = False
                self._starting = False
            self._ready.set()

    async def _lifecycle(self) -> None:
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

        self._loop = asyncio.get_running_loop()
        stop_ev = asyncio.Event()
        self._stop_event = stop_ev
        if self._closing.is_set():
            stop_ev.set()
            self._ready.set()
            return
        self._hid_lock = asyncio.Lock()
        tunnel: Any = UserspaceRsdTunnel(
            serial=self.udid, remotepairing_fallback=False
        )
        self._tunnel = tunnel
        try:
            rsd = await await_until_stopped(
                asyncio.wait_for(tunnel.aopen(), timeout=self.connect_timeout),
                stop_ev,
            )
            if rsd is None or self._closing.is_set():
                with self._lock:
                    self._error = RuntimeError("CoreDevice 隧道已取消")
                    self._starting = False
                self._ready.set()
                with suppress(Exception):
                    await tunnel.aclose()
                return
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._error = exc
                self._starting = False
            self._ready.set()
            with suppress(Exception):
                await tunnel.aclose()
            return

        with self._lock:
            self._rsd = rsd
            self._alive = True
            self._starting = False
        self._ready.set()
        watch_task: asyncio.Task[Any] | None = None
        if self._on_orientation is not None:
            watch_task = asyncio.create_task(self._watch_orientation(rsd, stop_ev))
        try:
            await stop_ev.wait()
        finally:
            if watch_task is not None:
                watch_task.cancel()
                with suppress(asyncio.CancelledError):
                    await watch_task
            await self.reset_hid()
            with suppress(Exception):
                from pymobiledevice3.remote.core_device.display_service import (
                    DisplayService,
                )

                await asyncio.wait_for(DisplayService.stop_all_streams(rsd), timeout=3.0)
            with suppress(Exception):
                await tunnel.aclose()
            self._rsd = None
            self._tunnel = None
            self._alive = False

    async def _watch_orientation(self, rsd: Any, stop_ev: asyncio.Event) -> None:
        from pymobiledevice3.services.springboard import SpringBoardServicesService

        last: str | None = None
        while not stop_ev.is_set():
            # noinspection PyBroadException
            try:
                async with SpringBoardServicesService(rsd) as sb:
                    while not stop_ev.is_set():
                        val = await sb.get_interface_orientation()
                        orient = normalize_orientation(val)
                        if orient != last:
                            last = orient
                            if self._on_orientation is not None:
                                with suppress(Exception):
                                    self._on_orientation(orient)
                        await asyncio.sleep(2.5)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(2.5)


def _png_or_jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """纯标准库解析 PNG / JPEG 头部像素宽高。"""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return int(w), int(h)
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        idx = 2
        n = len(data)
        while idx + 9 < n:
            if data[idx] != 0xFF:
                idx += 1
                continue
            marker = data[idx + 1]
            while marker == 0xFF and idx + 2 < n:
                idx += 1
                marker = data[idx + 1]
            if marker in (0xC0, 0xC1, 0xC2) and idx + 9 <= n:
                h, w = struct.unpack(">HH", data[idx + 5 : idx + 9])
                return int(w), int(h)
            if marker in (0xD8, 0xD9) or idx + 4 > n:
                break
            seg_len = struct.unpack(">H", data[idx + 2 : idx + 4])[0]
            if seg_len < 2:
                break
            idx += 2 + seg_len
    return 0, 0


class CoreDeviceController:
    """IDE 实时镜像用的免 WDA CoreDevice HID 控制器。"""

    def __init__(
        self,
        session: CoreDeviceSession,
        *,
        raw_portrait_coords: bool = True,
    ) -> None:
        self.session = session
        self.udid = session.udid
        self._screen_size: tuple[int, int] | None = None
        self._orientation = "PORTRAIT"
        self._raw_portrait_coords = bool(raw_portrait_coords)

    @property
    def raw_portrait_coords(self) -> bool:
        return self._raw_portrait_coords

    def set_frame_rotated(self, rotated: bool) -> None:
        self._raw_portrait_coords = not bool(rotated)

    def set_orientation(self, orient: str) -> None:
        self._orientation = normalize_orientation(orient)

    def set_portrait_size(self, width: int, height: int) -> None:
        if width > 0 and height > 0:
            self._screen_size = (
                min(int(width), int(height)),
                max(int(width), int(height)),
            )

    def _portrait_size(self) -> tuple[int, int]:
        if self._screen_size:
            return self._screen_size

        async def _read_lockdown_size() -> tuple[int, int]:
            from pymobiledevice3.lockdown import create_using_usbmux

            lockdown: Any = await create_using_usbmux(
                serial=self.udid, autopair=False
            )
            try:
                sw = await lockdown.get_value(
                    domain="com.apple.mobile.iTunes", key="ScreenWidth"
                )
                sh = await lockdown.get_value(
                    domain="com.apple.mobile.iTunes", key="ScreenHeight"
                )
                if sw and sh:
                    return min(int(sw), int(sh)), max(int(sw), int(sh))
            finally:
                with suppress(Exception):
                    await lockdown.close()
            return 0, 0

        coro = _read_lockdown_size()
        # noinspection PyBroadException
        try:
            w, h = asyncio.run(asyncio.wait_for(coro, timeout=3.0))
            if w > 0 and h > 0:
                self._screen_size = (w, h)
                return w, h
        except Exception:
            coro.close()

        async def _read_capture_size() -> tuple[int, int]:
            from pymobiledevice3.remote.core_device.screen_capture_service import (
                ScreenCaptureService,
            )

            if self.session.rsd is None:
                return 0, 0
            async with ScreenCaptureService(self.session.rsd) as cap:
                res = await cap.capture_screenshot()
                data = res.get("image") if isinstance(res, dict) else res
                if data:
                    dw, dh = _png_or_jpeg_dimensions(bytes(data))
                    if dw > 0 and dh > 0:
                        return min(dw, dh), max(dw, dh)
            return 0, 0

        with suppress(Exception):
            w, h = self.session.run(_read_capture_size(), timeout=6.0)
            if w > 0 and h > 0:
                self._screen_size = (w, h)
                return w, h
        return 0, 0

    def get_window_size_tuple(self) -> tuple[int, int]:
        pw, ph = self._portrait_size()
        if not pw or not ph:
            return 0, 0
        if not self._raw_portrait_coords and self._orientation in (
            "LANDSCAPE",
            "LANDSCAPE_LEFT",
            "LANDSCAPE_RIGHT",
        ):
            return max(pw, ph), min(pw, ph)
        return min(pw, ph), max(pw, ph)

    def _require_media_stream(self) -> None:
        if not self.session.media_stream_active:
            raise RuntimeError("CoreDevice HID 触控需要 HEVC 画面流处于开启状态")

    def _to_hid(self, x: float, y: float) -> tuple[int, int]:
        pw, ph = self._portrait_size()
        if not pw or not ph:
            pw, ph = 1179, 2556
        if self._raw_portrait_coords:
            return to_hid_point(x, y, pw, ph, "PORTRAIT")
        return to_hid_point(x, y, pw, ph, self._orientation)

    def tap(self, x: float, y: float) -> None:
        self._require_media_stream()
        hx, hy = self._to_hid(x, y)

        async def _tap() -> None:
            from pymobiledevice3.remote.core_device.hid_service import (
                TOUCHSCREEN_STATE_CONTACT,
                TOUCHSCREEN_STATE_RELEASE,
            )

            async with self.session.hid_lock:
                # noinspection PyBroadException
                try:
                    uni = await self.session.get_universal_hid()
                    await uni.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx, hy)
                    await asyncio.sleep(0.035)
                    await uni.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx, hy)
                except Exception:
                    await self.session.reset_hid()
                    raise

        self.session.run(_tap())

    def double_tap(self, x: float, y: float) -> None:
        self.tap(x, y)
        self.session.run(asyncio.sleep(0.08))
        self.tap(x, y)

    def long_press(self, x: float, y: float, duration_ms: int = 600) -> None:
        self._require_media_stream()
        hx, hy = self._to_hid(x, y)
        hold = max(0.1, min(10.0, float(duration_ms) / 1000.0))

        async def _hold() -> None:
            from pymobiledevice3.remote.core_device.hid_service import (
                TOUCHSCREEN_STATE_CONTACT,
                TOUCHSCREEN_STATE_RELEASE,
            )

            async with self.session.hid_lock:
                # noinspection PyBroadException
                try:
                    uni = await self.session.get_universal_hid()
                    await uni.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx, hy)
                    await asyncio.sleep(hold)
                    await uni.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx, hy)
                except Exception:
                    await self.session.reset_hid()
                    raise

        self.session.run(_hold(), timeout=hold + 10.0)

    def swipe(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration_ms: int = 200,
    ) -> None:
        self._require_media_stream()
        hx1, hy1 = self._to_hid(x1, y1)
        hx2, hy2 = self._to_hid(x2, y2)
        dur = max(0.05, min(5.0, float(duration_ms) / 1000.0))
        steps = max(4, min(30, int(dur / 0.016)))

        async def _swipe() -> None:
            from pymobiledevice3.remote.core_device.hid_service import (
                TOUCHSCREEN_STATE_CONTACT,
                TOUCHSCREEN_STATE_RELEASE,
            )

            async with self.session.hid_lock:
                # noinspection PyBroadException
                try:
                    uni = await self.session.get_universal_hid()
                    dt = dur / steps
                    for i in range(steps + 1):
                        t = i / steps
                        cx = int(round(hx1 + (hx2 - hx1) * t))
                        cy = int(round(hy1 + (hy2 - hy1) * t))
                        await uni.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, cx, cy)
                        if i < steps:
                            await asyncio.sleep(dt)
                    await uni.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx2, hy2)
                except Exception:
                    await self.session.reset_hid()
                    raise

        self.session.run(_swipe(), timeout=dur + 10.0)

    def input_text(self, text: str) -> None:
        if not text:
            return
        self._require_media_stream()
        if len(text) == 1 and text in _SPECIAL_KEY_USAGE:
            usage = _SPECIAL_KEY_USAGE[text]

            async def _key() -> None:
                async with self.session.hid_lock:
                    # noinspection PyBroadException
                    try:
                        uni = await self.session.get_universal_hid()
                        kb_id = await self.session.get_keyboard_service_id()
                        await uni.send_keyboard(kb_id, [usage])
                        await asyncio.sleep(0.03)
                        await uni.send_keyboard(kb_id, [])
                    except Exception:
                        await self.session.reset_hid()
                        raise

            self.session.run(_key())
            return

        async def _paste_text() -> None:
            from pymobiledevice3.remote.core_device.pasteboard_service import (
                PasteboardService,
            )

            async with self.session.hid_lock:
                async with PasteboardService(self.session.rsd) as pb:
                    await pb.set_text(text)
                # noinspection PyBroadException
                try:
                    uni = await self.session.get_universal_hid()
                    kb_id = await self.session.get_keyboard_service_id()
                    await uni.send_keyboard(kb_id, [])
                    await uni.send_keyboard(kb_id, [_KEY_CMD])
                    await asyncio.sleep(0.03)
                    await uni.send_keyboard(kb_id, [_KEY_CMD, _KEY_V])
                    await asyncio.sleep(0.05)
                    await uni.send_keyboard(kb_id, [_KEY_CMD])
                    await uni.send_keyboard(kb_id, [])
                except Exception:
                    await self.session.reset_hid()
                    raise

        self.session.run(_paste_text())

    def press_button(self, name: str) -> None:
        raw_key = (name or "").strip().lower().replace("_", "").replace("-", "")
        if raw_key == "snapshot":
            _ = self.screenshot_png()
            return
        spec = _BUTTON_MAP.get(raw_key)
        if spec is None:
            return
        page, usage, hold = spec

        async def _press() -> None:
            from pymobiledevice3.remote.core_device.hid_service import (
                HID_BUTTON_STATE_DOWN,
                HID_BUTTON_STATE_UP,
            )

            async with self.session.hid_lock:
                # noinspection PyBroadException
                try:
                    indigo = await self.session.get_indigo_hid()
                    await indigo.send_button(page, usage, HID_BUTTON_STATE_DOWN)
                    await asyncio.sleep(hold)
                    await indigo.send_button(page, usage, HID_BUTTON_STATE_UP)
                except Exception:
                    await self.session.reset_hid()
                    raise

        self.session.run(_press())

    def get_pasteboard(self) -> str:
        async def _get() -> str:
            from pymobiledevice3.remote.core_device.pasteboard_service import (
                PasteboardService,
            )

            async with PasteboardService(self.session.rsd) as pb:
                return str(await pb.get_text() or "")

        return self.session.run(_get())

    def set_pasteboard(self, text: str) -> None:
        async def _set() -> None:
            from pymobiledevice3.remote.core_device.pasteboard_service import (
                PasteboardService,
            )

            async with PasteboardService(self.session.rsd) as pb:
                await pb.set_text(str(text or ""))

        self.session.run(_set())

    def screenshot_png(self) -> bytes:
        async def _snap() -> bytes:
            from pymobiledevice3.remote.core_device.screen_capture_service import (
                ScreenCaptureService,
            )

            async with ScreenCaptureService(self.session.rsd) as cap:
                res = await cap.capture_screenshot()
                data = res.get("image") if isinstance(res, dict) else res
                if not data:
                    raise RuntimeError("CoreDevice 截图返回为空")
                return bytes(data)

        return self.session.run(_snap(), timeout=15.0)
