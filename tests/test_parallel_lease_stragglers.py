"""drain 超时后 straggler 未结束前，设备租约不得释放；run_suite 不挂起。"""
from __future__ import annotations

import threading
import time
from unittest.mock import patch

from autopilot.engine.run.config import RunConfig
from autopilot.engine.run.parallel import run_parallel_device
from autopilot.engine.suite import SuiteResult
from autopilot.model.testcase import TestCase
from autopilot.runtime import device_runtime as dr
from autopilot.runtime.device_runtime import DeviceRuntimeLease
from autopilot.runtime.device_session import DeviceSession


def test_lease_held_until_straggler_finishes(monkeypatch):
    released: list[str] = []
    monkeypatch.setattr(dr, "release_device_runtime", lambda u: released.append(u))
    gate = threading.Event()
    started = threading.Event()
    cancel = threading.Event()

    def fake_run_cases(batch, **kw):
        if kw["base_vars"].get("__device_udid__") == "SLOW":
            started.set()
            gate.wait(10)
        else:
            started.wait(5)
            cancel.set()
        return SuiteResult(name=kw["name"])

    sessions = [DeviceSession.from_slot("android", "FAST", slot=0),
                DeviceSession.from_slot("android", "SLOW", slot=1)]
    cfg = RunConfig(name="S", device_sessions=sessions, cancel_event=cancel,
                    base_vars={}, parallel_stop_drain_sec=0.2)

    t0 = time.monotonic()
    with patch("autopilot.engine.run.parallel.run_cases", fake_run_cases):
        with DeviceRuntimeLease() as lease:
            lease.hold(["FAST", "SLOW"])
            suite = run_parallel_device([TestCase(name="c")], cfg)
    assert time.monotonic() - t0 < 5
    assert suite.cancelled
    # straggler 仍在跑：租约不得释放
    time.sleep(0.2)
    assert released == []
    gate.set()
    for _ in range(100):
        if released:
            break
        time.sleep(0.05)
    assert sorted(released) == ["FAST", "SLOW"]


def test_lease_released_immediately_without_stragglers(monkeypatch):
    released: list[str] = []
    monkeypatch.setattr(dr, "release_device_runtime", lambda u: released.append(u))
    with DeviceRuntimeLease() as lease:
        lease.hold(["A"])
        lease.defer_release_until([])
    assert released == ["A"]
