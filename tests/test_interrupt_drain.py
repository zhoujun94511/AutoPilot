"""communicate_cancellable：大输出不死锁，取消能及时终止。"""

from __future__ import annotations

import subprocess
import sys
import threading
import time

import pytest

from autopilot.engine.interrupt import RunInterrupted, communicate_cancellable
from autopilot.keywords.context import ExecutionContext


def _popen(code: str):
    return subprocess.Popen([sys.executable, "-c", code],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def test_large_output_does_not_deadlock():
    proc = _popen("import sys; sys.stdout.write('x'*400000); sys.stderr.write('e'*300000)")
    out, err = [], []

    def run():
        o, e = communicate_cancellable(proc, ExecutionContext(), poll_sec=0.01)
        out.append(o)
        err.append(e)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(30)
    if t.is_alive():
        proc.kill()
        pytest.fail("deadlocked")
    assert len(out[0]) == 400000 and len(err[0]) == 300000


def test_cancel_terminates_promptly():
    ctx = ExecutionContext()
    ev = threading.Event()
    ctx.variables["__run_cancel_event__"] = ev
    proc = _popen("import time; print('hi', flush=True); time.sleep(60)")
    threading.Timer(0.5, ev.set).start()
    t0 = time.monotonic()
    with pytest.raises(RunInterrupted):
        communicate_cancellable(proc, ctx, poll_sec=0.01)
    assert time.monotonic() - t0 < 10
    assert proc.poll() is not None


def test_timeout_returns_captured():
    proc = _popen("import time; print('hi', flush=True); time.sleep(60)")
    with pytest.raises(subprocess.TimeoutExpired) as ei:
        communicate_cancellable(proc, ExecutionContext(), poll_sec=0.01, timeout=1.0)
    assert b"hi" in (ei.value.output or b"")
    assert proc.poll() is not None
