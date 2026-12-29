"""UI 错误文案清洗（离线单测）。"""

from __future__ import annotations

import pytest

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autopilot.ui.errors import clean_driver_err


def test_session_terminated_ios_wda() -> None:
    e = RuntimeError("A session is either terminated or not started")
    msg = clean_driver_err(e, "iOS", "wda")
    ok = "WDA" in msg and "会话" in msg
    print("iOS WDA 会话断开:", "✅" if ok else "❌", msg)
    assert ok


def test_session_terminated_ios_appium() -> None:
    e = RuntimeError("NoSuchDriverError: session is either terminated or not started")
    msg = clean_driver_err(e, "iOS", "appium")
    ok = "Appium" in msg and "XCUITest" in msg
    print("iOS Appium 会话断开:", "✅" if ok else "❌", msg)
    assert ok


def test_econnrefused_android() -> None:
    e = ConnectionError("Failed to establish a new connection: ECONNREFUSED")
    msg = clean_driver_err(e, "Android", "appium")
    ok = "Appium" in msg
    print("Android ECONNREFUSED:", "✅" if ok else "❌", msg)
    assert ok


@pytest.mark.parametrize(("reason", "summary"), [
    ("HTTPConnectionPool(host='device.invalid', port=5555): Read timed out", "超时"),
    ("connection aborted at [2001:db8::1]:5555", "中止"),
    ("driver returned 192.0.2.1:5555 Bearer private-value", "驱动操作失败"),
    ("C:\\private-user\\project\\local session/private-device", "驱动操作失败"),
])
def test_inspector_errors_only_display_the_failure_category(reason, summary) -> None:
    msg = clean_driver_err(RuntimeError(reason), "Android", "appium")
    assert summary in msg
    for private in ("device.invalid", "5555", "2001:db8", "192.0.2", "private"):
        assert private not in msg


def test_android_sdk_and_selenium_dependency_messages():
    from autopilot.ui.errors import mobile_dependency_error, web_snapshot_error

    android = mobile_dependency_error(RuntimeError("Neither ANDROID_HOME nor ANDROID_SDK_ROOT environment variable was exported"),
                                      "Android")
    assert android and "ANDROID_HOME" in android.detail
    web = web_snapshot_error(ModuleNotFoundError("No module named selenium", name="selenium"),
                             "selenium", "chrome")
    assert "缺少 Selenium" in web.title


def main() -> int:
    return int(pytest.main([__file__]))


if __name__ == "__main__":
    raise SystemExit(main())
