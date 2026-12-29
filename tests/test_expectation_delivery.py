"""The approved expectation must determine the result, both locally and in a report."""
import pytest

from autopilot.engine.executor import Executor
from autopilot.engine.suite import SuiteResult
from autopilot.intent.runtime import IntentRuntime
from autopilot.keywords.context import ExecutionContext
from autopilot.mgmt.logical_import import write_logical_cases_as_drafts
from autopilot.mgmt.manifest import build_artifact_manifest
from autopilot.mgmt.run_status_sync import collect_status_targets
from autopilot.model import serializer
from autopilot.report.html_report import render_report
from autopilot.report.result_json import cases_from_suite


@pytest.mark.parametrize("visible", [True, False])
def test_checkout_expectation_roundtrip(tmp_path, monkeypatch, visible):
    case = dict(logical_case_id="lc", revision_id="r1", case_key="CHECKOUT", title="Checkout",
                intent_steps=[dict(id="submit", action="click", target="Submit", text="Submit")],
                expected_results=["Order number appears"])
    path, = write_logical_cases_as_drafts(tmp_path, [case], project_id="shop")
    case["revision_id"] = "r2"
    path2, = write_logical_cases_as_drafts(tmp_path, [case], project_id="shop")
    assert path == path2
    manifest = build_artifact_manifest(str(tmp_path))
    index, = manifest["case_index"]
    assert index["revision_id"] == "r2"
    assert path == tmp_path / index["relative_path"]
    tc = serializer.load(str(path))
    tc.platform = "web"
    calls = []

    def dispatch(_self, keyword, params):
        calls.append(keyword)
        if keyword == "web_verify_element_existed":
            assert "Order number" in params["locator"]
            assert visible, "Order number missing"

    monkeypatch.setattr(IntentRuntime, "_invoke", dispatch)
    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(tmp_path))
    rr = Executor(ctx).run_testcase(tc)
    assert rr.passed is visible
    assert calls.count("web_element_click") == 1
    assert "web_verify_element_existed" in calls
    suite = SuiteResult("checkout", [rr])
    report, = cases_from_suite(suite, project_dir=str(tmp_path))
    html = render_report(suite)
    assert "业务期望：Order number appears" in html
    assert ("核验结果：已验证" if visible else "核验结果：未通过") in html
    assert "修订 <code>r2</code>" in html
    assert report["revision_id"] == "r2"
    check, = [step for step in report["steps"] if step.get("expected_result") == "Order number appears"]
    assert check["status"] == ("PASS" if visible else "FAIL")
    assert collect_status_targets(suite, project_dir=str(tmp_path))[report["automation_status_evidence"]] == ["lc"]


def test_omitting_required_check_is_not_verified_locally(tmp_path):
    case = dict(logical_case_id="lc", revision_id="r1", title="Order",
                logical_steps=["Click submit"], expected_results=["Order number appears"])
    path, = write_logical_cases_as_drafts(tmp_path, [case])
    tc = serializer.load(str(path))
    assert tc.expected_results == case["expected_results"]
    tc.case.steps.clear()
    rr = Executor().run_testcase(tc)
    suite = SuiteResult("empty", [rr])
    report, = cases_from_suite(suite, project_dir=str(tmp_path))
    assert report["automation_status_evidence"] == "PENDING_VERIFY"
    assert collect_status_targets(suite, project_dir=str(tmp_path))["PENDING_VERIFY"] == ["lc"]


def test_http_channel_and_unmapped_expectation(tmp_path):
    case = dict(logical_case_id="api", revision_id="r1", title="API", intent_steps=[
        dict(id="s1", action="custom", channel="http", text="request", platform_hint="web")],
        expected_results=["采购经理已签收纸质合同"])
    path, = write_logical_cases_as_drafts(tmp_path, [case])
    tc = serializer.load(str(path))
    from autopilot.mgmt.save_sync import extract_intent_steps_from_testcase
    step, = extract_intent_steps_from_testcase(tc)
    assert (step["channel"], step["platform_hint"]) == ("http", "web")
    assert build_artifact_manifest(str(tmp_path))["required_capabilities"] == ["http"]
    tc.case.steps = tc.case.steps[1:]
    rr = Executor().run_testcase(tc)
    report, = cases_from_suite(SuiteResult("manual", [rr]), project_dir=str(tmp_path))
    assert report["status"] == "failed"
    assert report["steps"][0]["fail_reason"] == "manual_expectation"
    assert report["automation_status_evidence"] == "MAPPING_REQUIRED"
