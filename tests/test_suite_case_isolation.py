"""run_cases：单用例意外异常不丢失已完成结果；JSONArray 数据池校验。"""

from __future__ import annotations

import json
import threading

import pytest

from autopilot.engine import suite as suite_mod
from autopilot.engine.executor import Executor, RunResult
from autopilot.engine.interrupt import RunInterrupted
from autopilot.model.testcase import TestCase


def _tc(name: str) -> TestCase:
    tc = TestCase()
    tc.name = name
    tc.source_path = f"/x/{name}.tc"
    return tc


def test_case_exception_becomes_fail_and_suite_continues(monkeypatch):
    ran: list[str] = []

    def fake_run(self, tc):
        ran.append(tc.name)
        if tc.name == "boom":
            raise RuntimeError("kaboom")
        return RunResult(case_name=tc.name)

    monkeypatch.setattr(Executor, "run_testcase", fake_run)
    seen: list[str] = []
    res = suite_mod.run_cases([_tc("a"), _tc("boom"), _tc("c")], on_case=lambda r: seen.append(r.case_name))
    assert ran == ["a", "boom", "c"]
    assert [r.case_name for r in res.results] == ["a", "boom", "c"]
    assert [r.status for r in res.results] == ["PASS", "FAIL", "PASS"]
    msg = res.results[1].results[0].message
    assert "kaboom" in msg and "boom" in msg and "boom.tc" in msg
    assert seen == ["a", "boom", "c"]
    assert not res.cancelled


def test_run_interrupted_is_cancel_not_fail(monkeypatch):
    def fake_run(self, tc):
        raise RunInterrupted("stop")

    monkeypatch.setattr(Executor, "run_testcase", fake_run)
    res = suite_mod.run_cases([_tc("a"), _tc("b")])
    assert len(res.results) == 1
    assert res.results[0].status == "CANCEL"
    assert res.cancelled


def test_cancel_event_still_stops(monkeypatch):
    ev = threading.Event()
    ev.set()
    res = suite_mod.run_cases([_tc("a")], cancel_event=ev)
    assert res.cancelled and not res.results


@pytest.mark.parametrize("payload", [{"a": 1}, [1, 2], [{"a": 1}, "x"]])
def test_jsonarray_rows_validation(tmp_path, payload):
    from autopilot.engine.executor import _json_rows

    p = tmp_path / "d.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        _json_rows(json.loads(p.read_text(encoding="utf-8")), str(p))


def test_json_rows_ok():
    from autopilot.engine.executor import _json_rows

    assert _json_rows([{"a": 1}], "p") == [{"a": 1}]


def test_datatable_rows_non_object_raises(tmp_path):
    from autopilot.keywords.context import ExecutionContext

    p = tmp_path / "d.json"
    p.write_text(json.dumps([1, 2]), encoding="utf-8")
    ex = Executor(ExecutionContext())
    with pytest.raises(ValueError):
        ex._datatable_rows(f"DATATABLE({p},x)")
