"""多机并行下 appium_stop 只停本设备端口，不再跳过。"""

from __future__ import annotations

import pytest

import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import autopilot.keywords  # noqa: F401
from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.mobile.session import appium_stop


def test_appium_stop_runs_in_parallel() -> None:
    ctx = ExecutionContext()
    ctx.set_var("__parallel_device_udids__", ["U1", "U2"])
    mgr = MagicMock()
    with patch("autopilot.keywords.mobile.session.get_manager", return_value=mgr):
        appium_stop(ctx)
    ok = mgr.stop_server.call_count == 1
    print("并行仍执行 appium_stop（本设备端口）:", "✅" if ok else "❌")
    assert ok


def test_appium_stop_runs_when_serial() -> None:
    ctx = ExecutionContext()
    ctx.set_var("__parallel_device_udids__", ["U1"])
    mgr = MagicMock()
    with patch("autopilot.keywords.mobile.session.get_manager", return_value=mgr):
        appium_stop(ctx)
    ok = mgr.stop_server.call_count == 1
    print("串行执行 appium_stop:", "✅" if ok else "❌")
    assert ok


def main() -> int:
    return int(pytest.main([__file__]))


if __name__ == "__main__":
    raise SystemExit(main())
