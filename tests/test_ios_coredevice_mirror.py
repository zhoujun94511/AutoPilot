"""IDE 实时镜像 iOS 27+ CoreDevice HID 控制汇与共享隧道帧源单测。"""

from __future__ import annotations

import asyncio
from typing import Any

from autopilot.inspector.stream.control import (
    CAP_CLIPBOARD_GET,
    CAP_CLIPBOARD_SET,
    CAP_DOUBLE_TAP,
    CAP_LONG_PRESS,
    CoreDeviceControlSink,
)
from autopilot.inspector.stream.factory import make_source
from autopilot.inspector.stream.hevc_source import HevcScreenSource
from autopilot.mobile.ios_core_device import (
    CoreDeviceController,
    normalize_orientation,
    to_hid_point,
)
from autopilot.mobile.ios_hevc import SsrcPicker, extend_seq


def test_ide_hevc_ssrc_picker_and_extend_seq() -> None:
    assert extend_seq(65535, 0) == 65536
    picker = SsrcPicker(initial_need=2, switch_after=5)
    assert picker.push(0xABCD, (10, b"x", False)) is None
    assert picker.push(0xABCD, (11, b"y", True)) == (
        True,
        [(10, b"x", False), (11, b"y", True)],
    )
    assert picker.push(0xDEAD, (12, b"stray", True)) is None


def test_ide_coredevice_coords_and_control_sink() -> None:
    assert normalize_orientation("LANDSCAPE_RIGHT") == "LANDSCAPE_RIGHT"
    assert to_hid_point(500, 1000, 1000, 2000, "PORTRAIT") == (32768, 32768)

    recorded: list[tuple[str, Any]] = []

    class _StubCtrl:
        @staticmethod
        def get_window_size_tuple() -> tuple[int, int]:
            return (1179, 2556)

        @staticmethod
        def tap(x: float, y: float) -> None:
            recorded.append(("tap", (x, y)))

        @staticmethod
        def swipe(x1: float, y1: float, x2: float, y2: float, duration_ms: int = 200) -> None:
            recorded.append(("swipe", (x1, y1, x2, y2, duration_ms)))

        @staticmethod
        def long_press(x: float, y: float, duration_ms: int = 600) -> None:
            recorded.append(("long_press", (x, y, duration_ms)))

        @staticmethod
        def double_tap(x: float, y: float) -> None:
            recorded.append(("double_tap", (x, y)))

        @staticmethod
        def input_text(text: str) -> None:
            recorded.append(("text", text))

        @staticmethod
        def press_button(name: str) -> None:
            recorded.append(("btn", name))

        @staticmethod
        def get_pasteboard() -> str:
            return "clip-val"

        @staticmethod
        def set_pasteboard(text: str) -> None:
            recorded.append(("set_pb", text))

    sink = CoreDeviceControlSink(_StubCtrl())
    caps = sink.capabilities()
    assert {CAP_LONG_PRESS, CAP_DOUBLE_TAP, CAP_CLIPBOARD_GET, CAP_CLIPBOARD_SET, "home"} <= caps
    assert sink.resolution() == (1179, 2556)

    sink.tap(100, 200)
    sink.swipe(10, 20, 30, 40, 250)
    sink.long_press(50, 60, 700)
    sink.double_tap(70, 80)
    sink.text("hello")
    sink.key("home")
    sink.key("volume_up")
    sink.key("enter")
    assert sink.get_clipboard() == "clip-val"
    sink.set_clipboard("next")

    assert ("tap", (100.0, 200.0)) in recorded
    assert ("swipe", (10.0, 20.0, 30.0, 40.0, 250)) in recorded
    assert ("btn", "home") in recorded
    assert ("btn", "volumeup") in recorded
    assert ("text", "\n") in recorded
    assert ("set_pb", "next") in recorded


def test_ide_factory_wires_shared_hevc_session() -> None:
    sentinel_session = object()
    src = make_source(
        "ios",
        {
            "hevc_udid": "00008130-IDE-TEST",
            "hevc_max_width": 1080,
            "hevc_session": sentinel_session,
        },
    )
    assert isinstance(src, HevcScreenSource)
    assert src._shared_session is sentinel_session


def test_ide_controller_requires_media_stream() -> None:
    class _InactiveSess:
        udid = "00008130-IDE"
        media_stream_active = False
        hid_lock = asyncio.Lock()

        @staticmethod
        def run(coro: Any, timeout: float = 15.0) -> Any:
            _ = timeout
            return asyncio.run(coro)

    ctrl = CoreDeviceController(_InactiveSess())  # type: ignore[arg-type]
    try:
        ctrl.tap(10, 20)
    except RuntimeError as exc:
        assert "HEVC" in str(exc)
    else:
        raise AssertionError("expected RuntimeError when media_stream_active is False")
