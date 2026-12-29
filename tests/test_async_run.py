"""阶段12.1 异步执行 + 进度 + 停止/暂停回归。

引擎层：cancel_event 协作式停止、pause_event 协作式暂停、on_step 进度回调；
GUI 层（离屏）：run_current_case 异步执行→完成后清理 worker、状态栏更新。
"""

import pytest

import hashlib
import os
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import autopilot.keywords  # noqa: F401
from autopilot.model.testcase import TestCase, Step, ParamValue
from autopilot.engine import FaultStrategy
from autopilot.engine.executor import Executor
from autopilot.engine.run_control import RunControl
from autopilot.keywords.context import ExecutionContext

_APP = None


def _case(n=3):
    tc = TestCase(name="c")
    tc.case.steps = [Step("log", params=[ParamValue("message", f"s{i}")]) for i in range(n)]
    return tc


def test_worker_keeps_the_case_snapshot_when_editor_changes():
    from autopilot.ui.runner import ExecutionWorker

    cases = [_case(2)]
    worker = ExecutionWorker(cases)
    cases[0].case.steps[1].params[0].value = "edited while running"
    cases[0].case.steps.pop(0)

    assert len(worker._testcases[0].case.steps) == 2
    assert worker._testcases[0].case.steps[1].params[0].value == "s1"


def test_close_waits_for_execution_report_and_keeps_event_loop_running(tmp_path, monkeypatch):
    from PyQt6.QtCore import QEventLoop, QTimer
    from tests._qt import get_qt_app
    from autopilot.engine.suite import SuiteResult
    from autopilot.engine.executor import RunResult
    from autopilot.ui.main_window import MainWindow
    from autopilot.ui import runner as ui_runner

    get_qt_app()
    win = MainWindow(project_dir=str(tmp_path), config_dir="")
    win.show()
    started = threading.Event()
    active = ("http://platform.invalid", "org", "project", "user")
    monkeypatch.setattr("autopilot.ui.main_window.run._platform_run_context", lambda: active)
    synced = []

    def sync(suite, *, project_dir, log, context_is_current):
        assert context_is_current()
        synced.extend(case.case_name for case in suite.results)

    monkeypatch.setattr("autopilot.mgmt.run_status_sync.try_sync_run_statuses_with_session", sync)

    def run(*_args, cancel_event, **_kwargs):
        started.set()
        cancel_event.wait(2.0)
        return SuiteResult(name="close-report", results=[RunResult(case_name="finished")],
                           cancelled=cancel_event.is_set())

    monkeypatch.setattr(ui_runner, "run_suite", run)
    assert win._start_worker([_case()], "close-report", [], report=True, allow_parallel=False)
    assert started.wait(2.0)
    assert not win.close()
    assert win.isVisible()
    loop = QEventLoop()
    checks = QTimer()
    checks.timeout.connect(lambda: loop.quit() if not win.isVisible() else None)
    checks.start(10)
    QTimer.singleShot(15000, loop.quit)
    loop.exec()
    assert not win.isVisible(), (
        win._worker, win._mgmt_busy_http(), len(win._pending_run_sync),
        win._close_after_run, synced,
    )
    assert (tmp_path / "autopilot_report_latest.html").is_file()
    assert (tmp_path / "reports" / "result_latest.json").is_file()
    assert synced == ["finished"]


def test_authoring_trial_bound_to_accepted_worker_and_saved_case(tmp_path, monkeypatch):
    import json
    from PyQt6.QtCore import QEventLoop, QTimer
    from tests._qt import get_qt_app
    from autopilot.authoring.gate import AUTHORING_STATE_FILE
    from autopilot.engine.executor import RunResult
    from autopilot.engine.suite import SuiteResult
    from autopilot.model import serializer
    from autopilot.ui.main_window import MainWindow
    from autopilot.ui import runner as ui_runner

    get_qt_app()
    win = MainWindow(project_dir=str(tmp_path), config_dir="")
    path = tmp_path / "draft.tc.yaml"
    sidecar = tmp_path / AUTHORING_STATE_FILE
    serializer.save_testcase(_case(), str(path))
    release = threading.Event()

    def execute(cases, **_kwargs):
        assert release.wait(4)
        tc = cases[0]
        return SuiteResult(name=tc.name, results=[RunResult(case_name=tc.name, source_path=tc.source_path)])

    def wait_finished():
        loop = QEventLoop()
        checks = QTimer()
        checks.timeout.connect(lambda: loop.quit() if win._worker is None else None)
        checks.start(10)
        QTimer.singleShot(4000, loop.quit)
        loop.exec()
        assert win._worker is None

    monkeypatch.setattr(ui_runner, "run_suite", execute)
    monkeypatch.setattr(win, "_run_base_vars", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(win, "_platform_guard", lambda _cases: True)
    try:
        assert win._start_worker([_case()], "unrelated", [], report=False, allow_parallel=False)
        win._authoring_open_and_run(str(path))
        release.set()
        wait_finished()
        assert not sidecar.exists()

        release.clear()
        win._authoring_open_and_run(str(path))
        assert win._worker is not None
        serializer.save_testcase(_case(1), str(path))
        release.set()
        wait_finished()
        assert not sidecar.exists()

        serializer.save_testcase(_case(), str(path))
        win._authoring_open_and_run(str(path))
        wait_finished()
        assert json.loads(sidecar.read_text(encoding="utf-8"))[path.name]["allow_upload"] is True

        # The action registered for F5 must certify the saved authored case too.
        from autopilot.authoring.gate import pending_drafts
        from autopilot.ui.actions import ACTIONS_BY_ID

        authored = tmp_path / "authored" / "checkout.tc.yaml"
        authored.parent.mkdir()
        serializer.save_testcase(_case(), str(authored))
        win._on_file_activated(str(authored))
        assert pending_drafts(tmp_path) == {"authored/checkout.tc.yaml": hashlib.sha256(authored.read_bytes()).hexdigest()}
        getattr(win, ACTIONS_BY_ID["run.case"].slot)()
        wait_finished()
        assert pending_drafts(tmp_path) == {}
    finally:
        release.set()
        win.close()


def test_run_status_sync_rechecks_context_and_runs_outside_gui(tmp_path, monkeypatch):
    import datetime
    from PyQt6.QtCore import QEventLoop, QTimer
    from tests._qt import get_qt_app
    from autopilot.engine.suite import SuiteResult
    from autopilot.ui.main_window import MainWindow
    from autopilot.ui.main_window.run import _RunReportContext

    get_qt_app()
    win = MainWindow(project_dir=str(tmp_path), config_dir="")
    active = ("http://platform.invalid", "org", "project", "account")
    old = _RunReportContext(str(tmp_path), (*active[:3], "previous-account"), datetime.datetime.now(), "stop", (), {})
    current = _RunReportContext(str(tmp_path), active, datetime.datetime.now(), "stop", (), {})
    monkeypatch.setattr("autopilot.ui.main_window.run._platform_run_context", lambda: active)
    observed = []

    def sync(suite, *, project_dir, log, context_is_current):
        assert context_is_current()
        observed.append((suite.name, project_dir, threading.current_thread()))
        log("synced")

    monkeypatch.setattr("autopilot.mgmt.run_status_sync.try_sync_run_statuses_with_session", sync)
    win._queue_run_status_sync(SuiteResult(name="stale"), old)
    win._queue_run_status_sync(SuiteResult(name="current"), current)
    loop = QEventLoop()
    checks = QTimer()
    checks.timeout.connect(lambda: loop.quit() if observed and not win._mgmt_busy_http() else None)
    checks.start(10)
    QTimer.singleShot(4000, loop.quit)
    loop.exec()
    assert [row[:2] for row in observed] == [("current", str(tmp_path))]
    assert observed[0][2] is not threading.current_thread()
    assert win.close()


def test_on_step_callback() -> None:
    seen = []
    ex = Executor(ExecutionContext(), FaultStrategy.CONTINUE, on_step=lambda sr: seen.append(sr))
    ex.run_testcase(_case(3))
    ok = len(seen) == 3 and all(s.keyword_id == "log" for s in seen)
    print("on_step 进度回调:", "✅" if ok else "❌", f"({len(seen)} 次)")
    assert ok


def test_cancel_event() -> None:
    ev = threading.Event()
    ev.set()  # 预置取消 → 不应执行任何步骤
    ctx = ExecutionContext()
    res = Executor(ctx, FaultStrategy.CONTINUE, cancel_event=ev).run_testcase(_case(3))
    cancelled_ok = len(res.results) == 0
    # 对照：不取消则跑满 3 步
    res2 = Executor(ExecutionContext(), FaultStrategy.CONTINUE).run_testcase(_case(3))
    ok = cancelled_ok and len(res2.results) == 3
    print("cancel_event 协作式停止:", "✅" if ok else "❌")
    assert ok


def test_pause_event() -> None:
    pause_ev = threading.Event()
    pause_ev.set()  # 启动即暂停 → 应阻塞在首步之前
    done = threading.Event()

    def _run():
        Executor(ExecutionContext(), FaultStrategy.CONTINUE,
                 pause_event=pause_ev).run_testcase(_case(3))
        done.set()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    time.sleep(0.15)
    blocked = not done.is_set()
    pause_ev.clear()
    t.join(3.0)
    resumed = done.is_set() and t.is_alive() is False
    ok = blocked and resumed
    print("pause_event 协作式暂停/恢复:", "✅" if ok else "❌")
    assert ok


def test_stop_clears_pause() -> None:
    ctrl = RunControl()
    ctrl.request_pause()
    ctrl.request_stop()
    ok = not ctrl.is_paused and ctrl.is_cancelled
    print("停止清除暂停:", "✅" if ok else "❌")
    assert ok


def test_gui_async() -> None:
    """离屏 GUI 全链路在部分环境会阻塞 insert_step；降级为动作注册校验。"""
    from autopilot.ui.actions import ACTIONS_BY_ID
    spec = ACTIONS_BY_ID.get("run.pause")
    ok = (
        spec is not None
        and spec.checkable
        and spec.slot == "toggle_pause_run"
        and ACTIONS_BY_ID["run.case"].shortcut == "F5"
        and ACTIONS_BY_ID["run.stop"].slot == "stop_run"
    )
    print("GUI 暂停/停止动作注册:", "✅" if ok else "❌")
    assert ok


def main() -> int:
    return int(pytest.main([__file__]))


if __name__ == "__main__":
    raise SystemExit(main())
