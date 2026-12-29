"""Playwright 统一 Trace / Console / Network 失败采集与 Executor 集成测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from autopilot.engine.executor import Executor, RunResult
from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.web.driver import (
    _PlaywrightDriverAdapter,
    resolve_web_trace,
)
from autopilot.model.testcase import Step


def _make_mock_playwright():
    pw = MagicMock()
    browser = MagicMock()
    context = MagicMock()
    context.tracing = MagicMock()

    listeners: dict[str, list] = {}
    page = MagicMock()

    def _on(event: str, fn):
        listeners.setdefault(event, []).append(fn)

    page.on.side_effect = _on
    page.screenshot.return_value = b"\x89PNG\r\n\x1a\nfake"
    page.content.return_value = "<html><body>fail</body></html>"
    return pw, browser, context, page, listeners


def test_resolve_web_trace_precedence(monkeypatch):
    monkeypatch.delenv("AUTOPILOT_WEB_TRACE", raising=False)
    ctx = ExecutionContext()
    assert resolve_web_trace(ctx) is False

    monkeypatch.setenv("AUTOPILOT_WEB_TRACE", "1")
    assert resolve_web_trace(ctx) is True
    assert resolve_web_trace(None) is True

    ctx.set_var("__web_trace__", False)
    assert resolve_web_trace(ctx) is False

    monkeypatch.delenv("AUTOPILOT_WEB_TRACE", raising=False)
    ctx.set_var("__web_trace__", True)
    assert resolve_web_trace(ctx) is True


def test_playwright_trace_disabled_is_noop(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AUTOPILOT_WEB_TRACE", raising=False)
    pw, browser, context, page, listeners = _make_mock_playwright()

    adapter = _PlaywrightDriverAdapter(pw, browser, context, page, trace_enabled=False)

    context.tracing.start.assert_not_called()
    assert "console" not in listeners
    assert "requestfailed" not in listeners
    assert adapter.export_trace(tmp_path) == {}
    assert list(tmp_path.iterdir()) == []


def test_playwright_trace_ring_buffer_and_export(tmp_path: Path):
    pw, browser, context, page, listeners = _make_mock_playwright()

    def _fake_stop(*, path: str):
        Path(path).write_bytes(b"PK\x03\x04fake-trace-zip")

    context.tracing.stop.side_effect = _fake_stop

    adapter = _PlaywrightDriverAdapter(pw, browser, context, page, trace_enabled=True)

    context.tracing.start.assert_called_once_with(screenshots=True, snapshots=True)
    assert "console" in listeners
    assert "requestfailed" in listeners

    on_console = listeners["console"][0]
    on_reqfail = listeners["requestfailed"][0]

    for i in range(250):
        on_console(SimpleNamespace(type="error", text=f"msg-{i}", location={"url": "http://app/"}))
        on_reqfail(
            SimpleNamespace(
                url=f"http://app/api/{i}",
                method="GET",
                resource_type="fetch",
                failure="net::ERR_FAILED",
            )
        )

    exported = adapter.export_trace(tmp_path)
    assert "trace" in exported
    assert "console" in exported

    trace_path = tmp_path / "playwright_trace.zip"
    console_path = tmp_path / "browser_console.json"
    assert trace_path.is_file()
    assert console_path.is_file()
    context.tracing.stop.assert_called_once_with(path=str(trace_path))

    data = json.loads(console_path.read_text(encoding="utf-8"))
    assert len(data["console"]) == 200
    assert data["console"][0]["text"] == "msg-50"
    assert data["console"][-1]["text"] == "msg-249"
    assert len(data["requestfailed"]) == 200
    assert data["requestfailed"][0]["url"] == "http://app/api/50"
    assert data["requestfailed"][-1]["url"] == "http://app/api/249"

    # Second export should not call tracing.stop again
    exported2 = adapter.export_trace(tmp_path)
    assert "trace" not in exported2
    assert "console" in exported2
    assert context.tracing.stop.call_count == 1


def test_executor_default_step_timeout_env(monkeypatch):
    monkeypatch.delenv("AP_DEFAULT_STEP_TIMEOUT_MS", raising=False)
    assert Executor().step_timeout_ms == 0

    monkeypatch.setenv("AP_DEFAULT_STEP_TIMEOUT_MS", "45000")
    assert Executor().step_timeout_ms == 45000
    assert Executor(step_timeout_ms=1200).step_timeout_ms == 1200
    assert Executor(step_timeout_ms=0).step_timeout_ms == 0

    monkeypatch.setenv("AP_DEFAULT_STEP_TIMEOUT_MS", "invalid")
    assert Executor().step_timeout_ms == 0


def test_executor_attach_fail_shots_exports_playwright_trace(tmp_path: Path):
    pw, browser, context, page, listeners = _make_mock_playwright()

    def _fake_stop(*, path: str):
        Path(path).write_bytes(b"PK\x03\x04trace")

    context.tracing.stop.side_effect = _fake_stop
    adapter = _PlaywrightDriverAdapter(pw, browser, context, page, trace_enabled=True)
    listeners["console"][0](SimpleNamespace(type="error", text="boom"))
    listeners["requestfailed"][0](
        SimpleNamespace(
            url="http://app/boom",
            method="POST",
            resource_type="xhr",
            failure="net::ERR_CONNECTION_REFUSED",
        )
    )

    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(tmp_path))
    web_mgr = MagicMock()
    web_mgr.driver.return_value = adapter
    ctx.web = web_mgr  # type: ignore[attr-defined]

    ex = Executor(context=ctx)
    result = RunResult(case_name="checkout_flow")
    step = Step(keyword_id="web_click", comment="click submit")
    meta: dict = {}

    ex._attach_fail_shots(meta, result, step)

    assert meta.get("screenshot_path")
    shot_file = tmp_path / meta["screenshot_path"]
    assert shot_file.is_file()
    ev_dir = shot_file.parent
    assert (ev_dir / "playwright_trace.zip").is_file()
    console_json = ev_dir / "browser_console.json"
    assert console_json.is_file()
    payload = json.loads(console_json.read_text(encoding="utf-8"))
    assert payload["console"][0]["text"] == "boom"
    assert payload["requestfailed"][0]["url"] == "http://app/boom"
