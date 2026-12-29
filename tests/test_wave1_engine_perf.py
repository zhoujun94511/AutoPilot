"""Wave 1 & 3 regression tests: pre-action screenshot overhead, mock isolation, suite hygiene."""

from __future__ import annotations

import base64

from autopilot.engine.executor import Executor
from autopilot.engine.suite import run_cases
from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.http.mock_server import get_mock_server
from autopilot.keywords.registry import REGISTRY, KeywordError, keyword
from autopilot.model.testcase import Shell, Step, TestCase


class _SpyDriver:
    def __init__(self, png: bytes = b"\x89PNG\r\n\x1a\nFAKE") -> None:
        self._png = png
        self.shot_calls = 0
        self.page_source_calls = 0

    def get_screenshot_as_png(self) -> bytes:
        self.shot_calls += 1
        return self._png

    @property
    def page_source(self) -> str:
        self.page_source_calls += 1
        return "<hierarchy><node text='ok'/></hierarchy>"


class _FakeWebManager:
    def __init__(self, drv: _SpyDriver) -> None:
        self._drv = drv

    def driver(self):
        return self._drv

    def quit_all(self) -> None:
        pass


@keyword("_wave1_click_pass", name="测试点击通过", category="Test")
def _kw_click_pass(_ctx, **_kw):
    return "ok"


@keyword("_wave1_click_fail", name="测试点击失败", category="Test")
def _kw_click_fail(_ctx, **_kw):
    raise KeywordError("boom")


def test_pre_action_shot_skips_dom_and_disk_on_pass(tmp_path):
    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(tmp_path))
    drv = _SpyDriver(b"\x89PNG\r\n\x1a\nBEFORE")
    ctx.web = _FakeWebManager(drv)

    tc = TestCase(
        name="pass_case",
        case=Shell("case", [Step(keyword_id="_wave1_click_pass", comment="click ok")]),
    )
    rr = Executor(ctx).run_testcase(tc)
    assert rr.passed
    assert drv.shot_calls == 1
    assert drv.page_source_calls == 0
    assert not (tmp_path / "reports" / "evidence").exists()


def test_pre_action_shot_attaches_and_writes_on_fail(tmp_path):
    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(tmp_path))
    drv = _SpyDriver(b"\x89PNG\r\n\x1a\nSNAP")
    ctx.web = _FakeWebManager(drv)

    tc = TestCase(
        name="fail_case",
        case=Shell("case", [Step(keyword_id="_wave1_click_fail", comment="click fail")]),
    )
    rr = Executor(ctx).run_testcase(tc)
    assert not rr.passed
    sr = rr.results[0]
    assert sr.screenshot_before == base64.b64encode(b"\x89PNG\r\n\x1a\nSNAP").decode("ascii")
    assert sr.screenshot == base64.b64encode(b"\x89PNG\r\n\x1a\nSNAP").decode("ascii")
    assert sr.screenshot_before_path.endswith("screenshot_before.png")
    assert (tmp_path / sr.screenshot_before_path).is_file()
    assert sr.screenshot_path.endswith("screenshot.png")
    assert sr.dom_path.endswith("page_source.xml")
    assert drv.page_source_calls == 1


def test_pre_action_shot_disabled_by_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AP_PRE_ACTION_SCREENSHOT", "0")
    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(tmp_path))
    drv = _SpyDriver()
    ctx.web = _FakeWebManager(drv)

    tc = TestCase(
        name="disabled_pre",
        case=Shell("case", [Step(keyword_id="_wave1_click_pass", comment="click ok")]),
    )
    rr = Executor(ctx).run_testcase(tc)
    assert rr.passed
    assert drv.shot_calls == 0
    assert drv.page_source_calls == 0


def test_parallel_mock_server_isolated_per_worker_ctx():
    ctx0 = ExecutionContext()
    ctx0.set_var("__worker_slot__", 0)
    ctx0.set_var("__parallel_run__", True)
    ctx1 = ExecutionContext()
    ctx1.set_var("__worker_slot__", 1)
    ctx1.set_var("__parallel_run__", True)
    srv0 = get_mock_server(ctx0)
    srv1 = get_mock_server(ctx1)
    try:
        assert srv0 is not srv1
        srv0.mode = "timeout"
        srv1.mode = "normal"
        assert srv0.mode == "timeout"
        assert srv1.mode == "normal"
    finally:
        srv0.stop()
        srv1.stop()

    serial0 = ExecutionContext()
    serial0.set_var("__worker_slot__", 0)
    serial1 = ExecutionContext()
    serial1.set_var("__worker_slot__", 0)
    assert get_mock_server(serial0) is get_mock_server(serial1)


def test_run_cases_skips_mobile_manager_and_deep_copies_base_vars():
    seen_ctxs: list[ExecutionContext] = []

    @keyword("_wave1_mutate_var", name="修改容器变量", category="Test")
    def _kw_mutate(ctx, **_kw):
        items = ctx.get_var("shared_list")
        items.append("mutated")
        return len(items)

    tc1 = TestCase(name="c1", case=Shell("case", [Step(keyword_id="_wave1_mutate_var")]))
    tc2 = TestCase(name="c2", case=Shell("case", [Step(keyword_id="_wave1_mutate_var")]))
    base = {"shared_list": ["init"]}
    sr = run_cases([tc1, tc2], base_vars=base, on_context=seen_ctxs.append)
    assert sr.case_counts()["passed"] == 2
    assert base["shared_list"] == ["init"]
    assert all(getattr(c, "appium", None) is None for c in seen_ctxs)
    REGISTRY.pop("_wave1_mutate_var", None)
