"""双仓全链路代码审计（Chain 1~4）核心 P0/P1 修复回归测试（IDE 侧）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from autopilot.authoring.contract import is_authoring_blocked_keyword
from autopilot.authoring.registry_catalog import allowed_keyword_ids
from autopilot.intent import risk as intent_risk
from autopilot.intent import ui_context, vision_doctor
from autopilot.keywords.context import ExecutionContext
from autopilot.mgmt import save_sync
from autopilot.model.testcase import ParamValue, Step, TestCase
from autopilot.runtime.paths import resolve_keyword_file


def test_p0_1_keyword_file_sandbox_and_authoring_intent_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    monkeypatch.setenv("MC_RUNNER_PROJECT_ROOT", str(proj))
    with pytest.raises(ValueError):
        resolve_keyword_file(str(outside), str(proj))
    with pytest.raises(ValueError):
        resolve_keyword_file("../secret.txt", str(proj))

    inside = resolve_keyword_file("data/input.csv", str(proj))
    assert Path(inside).resolve().is_relative_to(proj.resolve())

    for blocked_kw in (
        "common_CSVFile_create",
        "common_excel_writeCellValue",
        "database_executeNoneQueSQL",
        "web_browser_killAll",
        "web_browser_execute_js",
        "mobile_app_install_and_open",
    ):
        assert is_authoring_blocked_keyword(blocked_kw), blocked_kw
        with pytest.raises(Exception):
            intent_risk.assert_intent_keyword_allowed(blocked_kw)


def test_p0_4_vision_doctor_ping_anthropic_no_unbound_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    class _Resp:
        status_code = 200
        text = '{"content":[{"type":"text","text":"ok"}]}'

        @staticmethod
        def json() -> dict[str, Any]:
            return {"content": [{"type": "text", "text": "ok"}]}

    class _FakeClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        @staticmethod
        def post(url: str, headers: dict[str, str], json: dict[str, Any]) -> _Resp:
            captured.append({"url": url, "headers": headers, "json": json})
            return _Resp()

    monkeypatch.setenv("AP_AI_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    with patch("httpx.Client", _FakeClient):
        res = vision_doctor._ping_chat(
            base_url="https://api.anthropic.com/v1",
            api_key="sk-ant-test",
            model="claude-sonnet-4-5",
        )
    assert res["ok"] is True
    assert captured and captured[0]["json"]["model"] == "claude-sonnet-4-5"


def test_p0_5_save_sync_does_not_corrupt_solidified_steps_or_preconditions() -> None:
    tc = TestCase(name="Solidified Login", logical_case_id="lc-1")
    tc.desc.precondition = "环境可用；测试账号就绪"
    tc.case.steps = [
        Step(
            keyword_id="mobile_element_text_input",
            remark="intent:s1|type|solidified:intent:s1",
            params=[
                ParamValue(param_id="locator", value="id::username"),
                ParamValue(param_id="text", value="admin_secret"),
            ],
        )
    ]
    patch_body = save_sync.build_logical_case_patch(tc)
    assert "intent_steps" not in patch_body
    assert "logical_steps" not in patch_body
    assert patch_body["preconditions"] == ["环境可用", "测试账号就绪"]


def test_p1_2_context_resolve_xpath_axes_vars_and_sql_or() -> None:
    ctx = ExecutionContext()
    ctx.set_var("btn", "提交")
    # XPath 轴 + 变量展开
    loc = ctx.resolve("xpath:://div/following-sibling::button[@text='${btn}']")
    assert getattr(loc, "type", "").upper() == "XPATH"
    assert getattr(loc, "value", "") == "//div/following-sibling::button[@text='提交']"
    # SQL / JS 中的 || 不得被截断
    assert ctx.resolve("SELECT a || b FROM t") == "SELECT a || b FROM t"
    assert ctx.resolve("return window.a || window.b") == "return window.a || window.b"
    # 变量兜底语法 ${a}||fallback 仍正常工作
    ctx.set_var("empty_var", "")
    assert ctx.resolve("${empty_var}||default_val") == "default_val"


def test_p1_19_p2_11_authoring_catalog_and_xpath_escaping() -> None:
    web_ids = allowed_keyword_ids("web")
    assert "web_element_combo_select" in web_ids
    assert "web_element_double_click" in web_ids
    assert "web_verify_current_url" in web_ids

    pred = ui_context._xpath_attr_predicate("text", 'Say "Hi" & \'Go\'')
    assert "concat(" in pred
    long_pred = ui_context._xpath_attr_predicate("text", "A" * 80, max_len=60)
    assert "starts-with(" in long_pred
