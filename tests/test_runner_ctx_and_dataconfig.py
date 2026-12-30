"""ExecutionWorker._active_contexts 清理 + _merge_dataconfig_vars 告警/containment。"""
from __future__ import annotations

import logging
import threading

import pytest

from autopilot.engine.suite import _merge_dataconfig_vars


def _worker():
    pytest.importorskip("PyQt6")
    from autopilot.ui.runner import ExecutionWorker
    w = ExecutionWorker.__new__(ExecutionWorker)
    w._context_lock = threading.Lock()
    w._active_contexts = set()
    w._ctx_by_thread = {}
    return w


def test_active_contexts_removed_when_case_finishes():
    w = _worker()
    w.caseDone = type("S", (), {"emit": lambda self, rr: None})()
    c1, c2 = object(), object()
    w._track_context(c1)
    assert w._active_contexts == {c1}
    w._track_context(c2)  # 重试：上一 attempt 已结束
    assert w._active_contexts == {c2}
    w._emit_case(object())
    assert w._active_contexts == set()


def test_active_contexts_kept_across_threads_until_own_case_done():
    w = _worker()
    w.caseDone = type("S", (), {"emit": lambda self, rr: None})()
    ctxs = {}

    def t(n):
        ctxs[n] = object()
        w._track_context(ctxs[n])
    th = [threading.Thread(target=t, args=(i,)) for i in range(2)]
    for x in th:
        x.start()
        x.join()
    assert w._active_contexts == set(ctxs.values())
    w._emit_case(object())  # 主线程没有 ctx：不影响他人
    assert len(w._active_contexts) == 2


def test_dataconfig_traversal_rejected_with_warning_in_runner_sandbox(tmp_path, caplog):
    from autopilot.runtime.paths import runner_sandbox_scope

    proj = tmp_path / "p"
    proj.mkdir()
    (tmp_path / "evil.properties").write_text("a=1", encoding="utf-8")
    with runner_sandbox_scope(), caplog.at_level(logging.WARNING, logger="autopilot.engine.suite"):
        out = _merge_dataconfig_vars(str(proj), "../evil.properties", {"k": "v"})
    assert out == {"k": "v"}
    assert "../evil.properties" in caplog.text


def test_dataconfig_absolute_rejected_in_runner_sandbox(tmp_path, caplog):
    from autopilot.runtime.paths import runner_sandbox_scope

    proj = tmp_path / "p"
    proj.mkdir()
    outside = tmp_path / "o.properties"
    outside.write_text("a=1", encoding="utf-8")
    with runner_sandbox_scope(), caplog.at_level(logging.WARNING, logger="autopilot.engine.suite"):
        out = _merge_dataconfig_vars(str(proj), str(outside), {})
    assert out == {}
    assert caplog.records


def test_dataconfig_absolute_outside_project_allowed_for_local_ide(tmp_path):
    # 本机 IDE 允许显式指定工程外的 DataConfig（与 test_runner_sandbox 的既有语义一致）
    proj = tmp_path / "p"
    proj.mkdir()
    outside = tmp_path / "o.properties"
    outside.write_text("a=1\n", encoding="utf-8")
    out = _merge_dataconfig_vars(str(proj), str(outside), {})
    assert out.get("a") == "1"


def test_dataconfig_parse_error_warns_and_returns_base(tmp_path, caplog, monkeypatch):
    proj = tmp_path / "p"
    (proj / "config").mkdir(parents=True)
    (proj / "config" / "d.properties").write_text("a=1", encoding="utf-8")
    from autopilot.model import dataconfig as dc

    def boom(_p):
        raise ValueError("bad")
    monkeypatch.setattr(dc, "load", boom)
    with caplog.at_level(logging.WARNING, logger="autopilot.engine.suite"):
        out = _merge_dataconfig_vars(str(proj), "d.properties", {"k": "v"})
    assert out == {"k": "v"}
    assert "d.properties" in caplog.text and "bad" in caplog.text


def test_dataconfig_inside_project_ok(tmp_path):
    proj = tmp_path / "p"
    (proj / "config").mkdir(parents=True)
    (proj / "config" / "d.properties").write_text("a=1\n", encoding="utf-8")
    out = _merge_dataconfig_vars(str(proj), "d.properties", {"k": "v"})
    assert out.get("a") == "1" and out["k"] == "v"
