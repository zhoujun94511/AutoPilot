"""Flaky-Test Retry History: executor / suite / result_json / html_report 回归测试。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import autopilot.keywords  # noqa: F401
from autopilot.engine.executor import Executor, RunResult, StepResult
from autopilot.engine.suite import run_cases
from autopilot.model.testcase import Shell, Step, TestCase
from autopilot.report.html_report import render_report
from autopilot.report.result_json import cases_from_suite, write_result_json


def _dummy_case(name: str) -> TestCase:
    return TestCase(
        name=name,
        case=Shell("case", steps=[Step(keyword_id="log", comment="noop")]),
    )


def test_fail_then_pass_marks_flaky_and_surfaces_in_reports(tmp_path: Path) -> None:
    tc = _dummy_case("flaky_login")
    outcomes = [
        RunResult(
            case_name="flaky_login",
            duration_ms=120,
            results=[StepResult("click", "点击登录", "FAIL", "element timeout", duration_ms=120)],
        ),
        RunResult(
            case_name="flaky_login",
            duration_ms=85,
            results=[StepResult("click", "点击登录", "PASS", "ok", duration_ms=85)],
        ),
    ]
    call_iter = iter(outcomes)

    with patch.object(Executor, "run_testcase", side_effect=lambda _tc: next(call_iter)):
        suite = run_cases([tc], name="FlakySuite", fault_times=2)

    assert len(suite.results) == 1
    rr = suite.results[0]
    assert rr.passed is True
    assert rr.status == "PASS"
    assert rr.flaky is True
    assert rr.retry_count == 1
    assert len(rr.attempts) == 2
    assert rr.attempts[0]["attempt"] == 1
    assert rr.attempts[0]["status"] == "FAIL"
    assert rr.attempts[0]["duration_ms"] == 120
    assert "element timeout" in rr.attempts[0]["error"]
    assert rr.attempts[1]["attempt"] == 2
    assert rr.attempts[1]["status"] == "PASS"
    assert rr.attempts[1]["duration_ms"] == 85
    assert rr.attempts[1]["error"] == ""

    cases_payload = cases_from_suite(suite)
    assert len(cases_payload) == 1
    case_entry = cases_payload[0]
    assert case_entry["flaky"] is True
    assert case_entry["retry_count"] == 1
    assert len(case_entry["attempts"]) == 2

    out_json = tmp_path / "result.json"
    write_result_json(
        str(out_json),
        job_id="job-flaky-1",
        status="succeeded",
        suite_name=suite.name,
        passed=1,
        failed=0,
        total=1,
        duration_ms=suite.duration_ms,
        cases=cases_payload,
    )
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["suite"]["flaky"] == 1
    assert payload["cases"][0]["flaky"] is True
    assert payload["cases"][0]["retry_count"] == 1
    assert len(payload["cases"][0]["attempts"]) == 2

    html = render_report(suite)
    assert "FLAKY (重试1次)" in html


def test_clean_pass_is_not_flaky(tmp_path: Path) -> None:
    tc = _dummy_case("clean_pass")
    rr_pass = RunResult(
        case_name="clean_pass",
        duration_ms=40,
        results=[StepResult("log", "记录日志", "PASS", "ok", duration_ms=40)],
    )

    with patch.object(Executor, "run_testcase", return_value=rr_pass):
        suite = run_cases([tc], name="CleanSuite", fault_times=2)

    rr = suite.results[0]
    assert rr.passed is True
    assert rr.flaky is False
    assert rr.retry_count == 0
    assert rr.attempts == []

    cases_payload = cases_from_suite(suite)
    assert cases_payload[0]["flaky"] is False
    assert cases_payload[0]["retry_count"] == 0
    assert cases_payload[0]["attempts"] == []

    out_json = tmp_path / "result.json"
    write_result_json(
        str(out_json),
        job_id="job-clean-1",
        status="succeeded",
        suite_name=suite.name,
        passed=1,
        failed=0,
        total=1,
        duration_ms=suite.duration_ms,
        cases=cases_payload,
    )
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["suite"]["flaky"] == 0

    html = render_report(suite)
    assert "FLAKY (重试" not in html


def test_all_fail_not_flaky_with_retry_history(tmp_path: Path) -> None:
    tc = _dummy_case("always_fail")
    outcomes = [
        RunResult(
            case_name="always_fail",
            duration_ms=50,
            results=[StepResult("assert_eq", "断言", "FAIL", f"err-{i}", duration_ms=50)],
        )
        for i in range(1, 4)
    ]
    call_iter = iter(outcomes)

    with patch.object(Executor, "run_testcase", side_effect=lambda _tc: next(call_iter)):
        suite = run_cases([tc], name="FailSuite", fault_times=2)

    rr = suite.results[0]
    assert rr.passed is False
    assert rr.status == "FAIL"
    assert rr.flaky is False
    assert rr.retry_count == 2
    assert len(rr.attempts) == 3
    assert [a["attempt"] for a in rr.attempts] == [1, 2, 3]
    assert all(a["status"] == "FAIL" for a in rr.attempts)
    assert [a["error"] for a in rr.attempts] == ["err-1", "err-2", "err-3"]

    cases_payload = cases_from_suite(suite)
    assert cases_payload[0]["flaky"] is False
    assert cases_payload[0]["retry_count"] == 2
    assert len(cases_payload[0]["attempts"]) == 3

    out_json = tmp_path / "result.json"
    write_result_json(
        str(out_json),
        job_id="job-fail-1",
        status="failed",
        suite_name=suite.name,
        passed=0,
        failed=1,
        total=1,
        duration_ms=suite.duration_ms,
        cases=cases_payload,
    )
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["suite"]["flaky"] == 0

    html = render_report(suite)
    assert "FLAKY (重试" not in html
