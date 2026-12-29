"""Phase 3 tests: Parallel Test Sharding Mode + Step Debugger & IDE Breakpoints."""

from __future__ import annotations

import os
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from autopilot.engine.executor import Executor, RunResult, StepResult
from autopilot.engine.interrupt import RunInterrupted
from autopilot.engine.run.config import RunConfig
from autopilot.engine.run.parallel import run_parallel_device
from autopilot.engine.suite import SuiteResult
from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.registry import REGISTRY
from autopilot.model.testcase import ParamValue, Step, TestCase
from autopilot.runtime.device_session import DeviceSession

_APP = None


def _app():
    global _APP
    from PyQt6.QtWidgets import QApplication

    _APP = QApplication.instance() or QApplication([])
    return _APP


def _pass_result(name: str, udid: str = "") -> RunResult:
    return RunResult(
        case_name=name,
        device_udid=udid,
        results=[StepResult(keyword_id="noop", comment="", status="PASS")],
    )


def _register_debug_test_keyword(monkeypatch: pytest.MonkeyPatch, executed: list[str]) -> str:
    kw_id = "_test_phase3_dbg_set"

    def _impl(ctx: ExecutionContext, name: str = "", value: str = "") -> str:
        executed.append(f"{name}={value}")
        ctx.set_var(name, value)
        return value

    from autopilot.keywords.registry import KeywordDef

    kwdef = KeywordDef(keyword_id=kw_id, func=_impl)
    monkeypatch.setitem(REGISTRY, kw_id, kwdef)
    return kw_id


def _make_4step_case(kw_id: str) -> TestCase:
    tc = TestCase(name="dbg_case")
    tc.case.steps = [
        Step(keyword_id=kw_id, comment="step0", params=[ParamValue("name", "v0"), ParamValue("value", "a")]),
        Step(keyword_id=kw_id, comment="step1", params=[ParamValue("name", "v1"), ParamValue("value", "b")]),
        Step(keyword_id=kw_id, comment="step2", params=[ParamValue("name", "v2"), ParamValue("value", "c")]),
        Step(keyword_id=kw_id, comment="step3", params=[ParamValue("name", "v3"), ParamValue("value", "d")]),
    ]
    return tc


# ---- 1. Test Sharding Mode ----

def test_parallel_shard_distributes_6_cases_across_2_devices() -> None:
    """mode='shard' splits 6 cases round-robin across 2 devices: each case runs once (total 6)."""
    by_device: dict[str, list[str]] = {}

    def fake_run_cases(batch, name="Suite", **kwargs):
        udid = (kwargs.get("base_vars") or {}).get("__device_udid__", "")
        by_device[udid] = [tc.name for tc in batch]
        return SuiteResult(
            name=name,
            results=[_pass_result(tc.name, udid) for tc in batch],
        )

    sessions = [
        DeviceSession.from_slot("android", "DEV0", slot=0),
        DeviceSession.from_slot("android", "DEV1", slot=1),
    ]
    cases = [TestCase(name=f"case_{i}") for i in range(6)]
    cfg = RunConfig(name="ShardSuite", mode="parallel_device", device_sessions=sessions)

    with patch("autopilot.engine.run.parallel.run_cases", fake_run_cases):
        shard_suite = run_parallel_device(cases, cfg, mode="shard")
        shard_by_device = dict(by_device)
        broadcast_suite = run_parallel_device(cases, cfg, mode="broadcast")

    assert len(shard_suite.results) == 6
    assert sorted(r.case_name for r in shard_suite.results) == [f"case_{i}" for i in range(6)]
    assert shard_by_device["DEV0"] == ["case_0", "case_2", "case_4"]
    assert shard_by_device["DEV1"] == ["case_1", "case_3", "case_5"]
    assert len(broadcast_suite.results) == 12


def test_parallel_shard_skips_empty_slots() -> None:
    """When cases < devices in shard mode, empty slots are not dispatched."""
    invoked: list[str] = []

    def fake_run_cases(batch, name="Suite", **kwargs):
        udid = (kwargs.get("base_vars") or {}).get("__device_udid__", "")
        invoked.append(udid)
        return SuiteResult(name=name, results=[_pass_result(tc.name, udid) for tc in batch])

    sessions = [DeviceSession.from_slot("android", f"D{i}", slot=i) for i in range(4)]
    cases = [TestCase(name="only_0"), TestCase(name="only_1")]
    cfg = RunConfig(name="SmallShard", mode="parallel_device", device_sessions=sessions)

    with patch("autopilot.engine.run.parallel.run_cases", fake_run_cases):
        suite = run_parallel_device(cases, cfg, mode="shard")

    assert len(suite.results) == 2
    assert set(invoked) == {"D0", "D1"}


def test_parallel_invalid_mode_raises() -> None:
    sessions = [DeviceSession.from_slot("android", "D0", slot=0)]
    cfg = RunConfig(name="BadMode", mode="parallel_device", device_sessions=sessions)
    with pytest.raises(ValueError, match="不支持的并行分发模式"):
        run_parallel_device([TestCase(name="c0")], cfg, mode="invalid_mode")


# ---- 2. Engine Step Debugger & Breakpoints ----

def test_executor_breakpoint_step_over_and_continue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Breakpoint at step 1 pauses, inspects ctx vars, step_over pauses at 2, continue finishes."""
    executed: list[str] = []
    kw_id = _register_debug_test_keyword(monkeypatch, executed)
    tc = _make_4step_case(kw_id)

    pauses: list[tuple[int, str, dict[str, Any]]] = []

    def on_pause(idx: int, step: Step, snapshot: dict[str, Any]) -> str:
        pauses.append((idx, step.comment, snapshot))
        # Mutating snapshot must not affect ExecutionContext
        snapshot["mutated"] = "nope"
        if idx == 1:
            return "step_over"
        if idx == 2:
            return "continue"
        return "continue"

    ctx = ExecutionContext()
    ctx.set_var("init", "ok")
    ex = Executor(context=ctx, breakpoints={1}, on_debug_pause=on_pause)
    res = ex.run_testcase(tc)

    assert res.passed
    assert [p[0] for p in pauses] == [1, 2]
    assert pauses[0][1] == "step1"
    assert pauses[0][2].get("init") == "ok"
    assert pauses[0][2].get("v0") == "a"
    assert "v1" not in pauses[0][2]
    assert pauses[1][1] == "step2"
    assert pauses[1][2].get("v1") == "b"
    assert "mutated" not in ctx.variables
    assert executed == ["v0=a", "v1=b", "v2=c", "v3=d"]


def test_executor_breakpoint_stop_cancels_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Returning 'stop' from on_debug_pause raises RunInterrupted and marks RunResult CANCEL."""
    executed: list[str] = []
    kw_id = _register_debug_test_keyword(monkeypatch, executed)
    tc = _make_4step_case(kw_id)

    ex = Executor(
        context=ExecutionContext(),
        breakpoints={1},
        on_debug_pause=lambda idx, _step, _snap: "stop" if idx == 1 else "continue",
    )
    res = ex.run_testcase(tc)

    assert res.status == "CANCEL"
    assert res.is_cancelled is True
    assert executed == ["v0=a"]
    assert any(sr.status == "CANCEL" and "调试器终止执行" in sr.message for sr in res.results)


def test_executor_maybe_debug_pause_raises_run_interrupted() -> None:
    """Direct _maybe_debug_pause raises RunInterrupted when callback returns 'stop'."""
    ex = Executor(
        context=ExecutionContext(),
        breakpoints={0},
        on_debug_pause=lambda _idx, _step, _snap: "stop",
    )
    with pytest.raises(RunInterrupted, match="调试器终止执行"):
        ex._maybe_debug_pause(Step(keyword_id="noop", comment="s0"))


# ---- 3. IDE Breakpoint Toggle & Debug Controls ----

def test_case_editor_breakpoint_toggle_render_and_clear() -> None:
    from autopilot.ui.widgets.case_editor import CaseEditor

    _app()
    ed = CaseEditor()
    tc = TestCase(name="ui_bp")
    tc.case.steps = [
        Step(keyword_id="kw_a", comment="first"),
        Step(keyword_id="kw_b", comment="second"),
    ]
    ed.show_case(tc)

    assert ed.breakpoints() == set()
    assert ed.toggle_breakpoint(1) is True
    assert ed.breakpoints() == {1}
    item1 = ed.item(1, 0)
    assert item1 is not None
    assert item1.text().startswith("● ")
    assert "断点" in item1.toolTip()

    assert ed.toggle_breakpoint(1) is False
    assert ed.breakpoints() == set()
    item1_after = ed.item(1, 0)
    assert item1_after is not None
    assert not item1_after.text().startswith("● ")

    ed.toggle_breakpoint(0)
    assert ed.breakpoints() == {0}
    ed.clear_breakpoints()
    assert ed.breakpoints() == set()


def test_main_window_debug_controls_and_breakpoint_forwarding(tmp_path) -> None:
    from autopilot.ui.main_window import MainWindow

    _app()
    win = MainWindow(project_dir=str(tmp_path), config_dir="")
    try:
        tc = TestCase(name="dbg_ui")
        tc.case.steps = [Step(keyword_id="kw_a"), Step(keyword_id="kw_b")]
        win.case_editor.show_case(tc)
        win.case_editor.toggle_breakpoint(1)

        captured: dict[str, Any] = {}

        def _spy_start(_cases, _name, _maps, report=False, keyword_store=None, **kwargs):
            captured.update(kwargs)
            return True

        win._platform_guard = lambda _cases, **kw: True  # type: ignore[method-assign]
        win._start_worker = _spy_start  # type: ignore[method-assign]
        win.run_current_case()
        assert captured.get("breakpoints") == {1}

        # Verify thread-safe debug_continue / debug_step_over / debug_stop coordination
        from autopilot.ui.main_window.run import _DebugController

        ctrl = _DebugController()
        win._debug_controller = ctrl
        results: list[str] = []

        def _worker_pause(idx: int) -> None:
            results.append(ctrl.on_pause(idx, Step(keyword_id="kw"), {"k": idx}))

        for method in (win.debug_step_over, win.debug_continue, win.debug_stop):
            t = threading.Thread(target=_worker_pause, args=(len(results),))
            t.start()
            deadline = time.monotonic() + 2.0
            while not ctrl.paused and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ctrl.paused is True
            method()
            t.join(timeout=2.0)
            assert not t.is_alive()

        assert results == ["step_over", "continue", "stop"]
    finally:
        win.close()
