"""AI 用例一键精修器单元测试（无头，零 PyQt6 依赖）。"""

from __future__ import annotations

import copy
import json

from autopilot.authoring.case_refiner import (
    RefineResult,
    format_refine_summary,
    refine_case_steps,
    refine_testcase_model,
)
from autopilot.model.testcase import Desc, ParamValue, Shell, Step, StepInnerCase, TestCase


def test_collapse_redundant_sleeps_and_snapshots():
    steps = [
        {"keyword_id": "web_common_sleep", "params": {"millis": "0"}, "comment": ""},
        {"keyword_id": "web_browser_open", "params": {"url": "https://example.com"}, "comment": "打开首页"},
        {"keyword_id": "web_common_sleep", "params": {"millis": "1000"}, "comment": ""},
        {"keyword_id": "web_common_sleep", "params": {"millis": "1500"}, "comment": ""},
        {"keyword_id": "web_browser_snapshot", "params": {"path": "a.png"}, "comment": "截屏"},
        {"keyword_id": "web_browser_snapshot", "params": {"path": "a.png"}, "comment": "截屏"},
        {"keyword_id": "web_browser_snapshot", "params": {"path": "b.png"}, "comment": "截屏2"},
    ]
    orig = copy.deepcopy(steps)

    res = refine_case_steps(steps, platform="web")

    assert steps == orig, "入参 steps 不得被原地修改"
    assert isinstance(res, RefineResult)
    assert res.original_count == 7
    assert res.refined_count == 4
    kids = [s["keyword_id"] for s in res.refined_steps]
    assert kids == [
        "web_browser_open",
        "web_common_sleep",
        "web_browser_snapshot",
        "web_browser_snapshot",
    ]
    assert res.refined_steps[1]["params"]["millis"] == "2500"
    change_kinds = {c.kind for c in res.changes}
    assert {"remove_sleep", "collapse_sleep", "dedupe_snapshot"} <= change_kinds


def test_extract_secrets_phone_email_and_base_url():
    demo_api_key = "sk-demo" + "1234567890"
    demo_bearer = "Bearer " + "tokDemo987654321"
    steps = [
        {
            "keyword_id": "web_element_text_input",
            "params": {"locator": "#phone", "text": "13800138000"},
            "comment": "输入手机号",
        },
        {
            "keyword_id": "web_element_text_input",
            "params": {"locator": "#email", "text": "qa_user@example.com"},
            "comment": "输入邮箱",
        },
        {
            "keyword_id": "web_element_text_input",
            "params": {"locator": "#password", "text": "MySuperPass99!"},
            "comment": "输入登录密码",
        },
        {
            "keyword_id": "http_post",
            "params": {
                "url": "https://api.demo.local:8443/v1/login",
                "authorization": demo_bearer,
                "api_key": demo_api_key,
            },
            "comment": "登录接口",
        },
        {
            "keyword_id": "http_get",
            "params": {"url": "https://api.demo.local:8443/v1/profile"},
            "comment": "查询资料",
        },
    ]

    res = refine_case_steps(steps, platform="http")

    assert res.extracted_vars["phone"] == "13800138000"
    assert res.extracted_vars["email"] == "qa_user@example.com"
    assert res.extracted_vars["password"] == "MySuperPass99!"
    assert res.extracted_vars["auth_token"] == "tokDemo987654321"
    assert res.extracted_vars["api_key"] == demo_api_key
    assert res.extracted_vars["base_url"] == "https://api.demo.local:8443"

    assert res.refined_steps[0]["params"]["text"] == "${phone}"
    assert res.refined_steps[1]["params"]["text"] == "${email}"
    assert res.refined_steps[2]["params"]["text"] == "${password}"
    assert res.refined_steps[3]["params"]["url"] == "${base_url}/v1/login"
    assert res.refined_steps[3]["params"]["authorization"] == "Bearer ${auth_token}"
    assert res.refined_steps[3]["params"]["api_key"] == "${api_key}"

    # 敏感明文不得出现在变更明细或人类摘要中
    summary = format_refine_summary(res)
    for secret_val in ("MySuperPass99!", "tokDemo987654321", demo_api_key):
        assert secret_val not in summary
        for ch in res.changes:
            assert secret_val not in ch.summary
            assert secret_val not in ch.detail


def test_http_auto_assertion_comments_and_mutating_warning():
    http_steps = [
        {"keyword_id": "http_get", "params": {"url": "https://api.test/items"}, "comment": ""},
        {"keyword_id": "http_post", "params": {"url": "https://api.test/items"}, "comment": "step"},
        {"keyword_id": "http_assert_status", "params": {"expected": "201"}, "comment": ""},
    ]
    res_http = refine_case_steps(http_steps, platform="http")

    kids = [s["keyword_id"] for s in res_http.refined_steps]
    # 第一个 http_get 自动补插 http_assert_status(200)，第二个已有 201 不重复补插
    assert kids == ["http_get", "http_assert_status", "http_post", "http_assert_status"]
    assert res_http.refined_steps[1]["params"]["expected"] == "200"
    assert res_http.refined_steps[3]["params"]["expected"] == "201"
    # 缺失/泛化说明已自动补全为可读中文
    assert all(s["comment"] and s["comment"] != "step" for s in res_http.refined_steps)
    assert not res_http.warnings

    # 纯写操作 UI 流程缺少校验步骤时给出告警
    ui_steps = [
        {"keyword_id": "web_element_click", "params": {"locator": "#submit"}, "comment": ""},
    ]
    res_ui = refine_case_steps(ui_steps, platform="web")
    assert res_ui.refined_steps[0]["comment"]
    assert any("断言" in w or "校验" in w for w in res_ui.warnings)


def test_llm_enhancement_validation_and_fallback():
    base_steps = [
        {"keyword_id": "web_element_text_input", "params": {"locator": "#pwd", "text": "SecPass123!"}, "comment": "密码"},
        {"keyword_id": "web_element_click", "params": {"locator": "#login"}, "comment": "点击登录"},
    ]

    # 1) 正常 LLM 响应 + 夹带非法关键字 → 非法关键字被拒绝，合法步骤保留，密码不回写明文
    def stub_chat_mixed(_prompt: str) -> str:
        assert "SecPass123!" not in _prompt, "发送给 LLM 的 prompt 不得包含敏感明文"
        return json.dumps({
            "steps": [
                {"keyword_id": "web_element_text_input", "params": {"locator": "#pwd", "text": "${password}"}, "comment": "输入登录密码"},
                {"keyword_id": "nonexistent_magic_kw", "params": {}, "comment": "非法关键字"},
                {"keyword_id": "web_element_click", "params": {"locator": "#login"}, "comment": "提交登录"},
                {"keyword_id": "web_verify_element_visible", "params": {"locator": "#welcome"}, "comment": "校验登录成功"},
            ],
            "extracted_vars": {"welcome_locator": "#welcome", "password": "SHOULD_NOT_OVERWRITE"},
            "notes": "已补充登录成功断言",
        }, ensure_ascii=False)

    res_ok = refine_case_steps(base_steps, platform="web", use_llm=True, chat_fn=stub_chat_mixed)
    assert res_ok.used_llm is True
    assert [s["keyword_id"] for s in res_ok.refined_steps] == [
        "web_element_text_input",
        "web_element_click",
        "web_verify_element_visible",
    ]
    assert res_ok.extracted_vars["password"] == "SecPass123!"
    assert res_ok.extracted_vars["welcome_locator"] == "#welcome"
    assert any("nonexistent_magic_kw" in w for w in res_ok.warnings)

    # 2) LLM 全部返回非法关键字 → 回退确定性结果
    def stub_chat_all_invalid(_prompt: str) -> str:
        return json.dumps({"steps": [{"keyword_id": "fake_kw_1", "params": {}}]})

    res_inv = refine_case_steps(base_steps, platform="web", use_llm=True, chat_fn=stub_chat_all_invalid)
    assert res_inv.used_llm is False
    assert [s["keyword_id"] for s in res_inv.refined_steps] == [
        "web_element_text_input",
        "web_element_click",
    ]
    assert any("回退" in w for w in res_inv.warnings)

    # 3) LLM 抛异常 → 平滑回退确定性结果
    def stub_chat_error(_prompt: str) -> str:
        raise RuntimeError("network timeout")

    res_err = refine_case_steps(base_steps, platform="web", use_llm=True, chat_fn=stub_chat_error)
    assert res_err.used_llm is False
    assert res_err.refined_count == 2
    assert any("回退" in w and "network timeout" in w for w in res_err.warnings)


def test_refine_testcase_model_end_to_end_immutability():
    tc = TestCase(
        name="登录并查询",
        platform="http",
        desc=Desc(description="测试登录接口"),
        case=Shell(
            name="case",
            steps=[
                Step(keyword_id="web_common_sleep", params=[ParamValue("millis", "500")]),
                Step(keyword_id="web_common_sleep", params=[ParamValue("millis", "500")]),
                Step(
                    keyword_id="http_post",
                    params=[
                        ParamValue("url", "https://svc.example.com/login"),
                        ParamValue("password", "TopSecret88"),
                    ],
                ),
                Step(
                    keyword_id="http_get",
                    params=[ParamValue("url", "https://svc.example.com/me")],
                ),
                StepInnerCase(relative_path="sub/check.tc.yaml", comment="子用例校验"),
            ],
        ),
    )
    orig_snapshot = copy.deepcopy(tc)

    refined_tc, result = refine_testcase_model(tc, use_llm=False)

    # 原 TestCase 不得被修改
    assert tc == orig_snapshot
    assert refined_tc is not tc
    assert result.extracted_vars["password"] == "TopSecret88"
    assert result.extracted_vars["base_url"] == "https://svc.example.com"

    # before shell 自动注入 set_var 初始化步骤（敏感变量绝不写入明文）
    before_vars = {
        s.param("name"): s.param("value")
        for s in refined_tc.before.steps
        if isinstance(s, Step) and s.keyword_id == "set_var"
    }
    assert before_vars["password"] == ""
    assert before_vars["base_url"] == "https://svc.example.com"
    assert any(
        "敏感变量 ${password} 未写入明文" in w for w in result.warnings
    )

    # case shell 合并了 sleep、补全了 http_assert_status 并保留了 StepInnerCase
    case_kids = [
        s.keyword_id if isinstance(s, Step) else type(s).__name__
        for s in refined_tc.case.steps
    ]
    assert "http_assert_status" in case_kids
    assert "StepInnerCase" in case_kids
    assert case_kids.count("web_common_sleep") == 1


def test_refine_testcase_model_never_leaks_secrets_to_yaml_or_vars():
    """安全回归：密码/Token 等敏感明文不得落入 before/case/dataconfig/vars 或 YAML 序列化输出。"""
    from autopilot.model import serializer

    secret_pwd = "UltraSecretPwd!987"
    secret_tok = "tokLiveSecret987654321"
    tc = TestCase(
        name="敏感凭据安全回归",
        platform="http",
        desc=Desc(description="验证敏感变量不落盘"),
        case=Shell(
            name="case",
            steps=[
                Step(
                    keyword_id="web_element_text_input",
                    params=[ParamValue("locator", "#phone"), ParamValue("text", "13900139000")],
                    comment="输入手机号",
                ),
                Step(
                    keyword_id="http_post",
                    params=[
                        ParamValue("url", "https://sec.example.com/api/login"),
                        ParamValue("password", secret_pwd),
                        ParamValue("authorization", f"Bearer {secret_tok}"),
                    ],
                    comment="登录接口",
                ),
                Step(
                    keyword_id="http_get",
                    params=[ParamValue("url", "https://sec.example.com/api/profile")],
                    comment="查询资料",
                ),
            ],
        ),
    )
    tc.dataconfig = {}  # type: ignore[attr-defined]
    tc.vars = {}  # type: ignore[attr-defined]

    refined_tc, result = refine_testcase_model(tc, use_llm=False)

    # 1. before.steps 中敏感变量 value 必须为空且附带注入说明；非敏感变量正常初始化
    before_map = {
        s.param("name"): s
        for s in refined_tc.before.steps
        if isinstance(s, Step) and s.keyword_id == "set_var"
    }
    assert before_map["password"].param("value") == ""
    assert before_map["password"].is_run is False
    assert "占位提示（已禁用，运行时不覆盖外部注入值）：请通过环境变量或凭据库注入敏感变量 password" == before_map["password"].comment
    assert before_map["auth_token"].param("value") == ""
    assert before_map["auth_token"].is_run is False
    assert "占位提示（已禁用，运行时不覆盖外部注入值）：请通过环境变量或凭据库注入敏感变量 auth_token" == before_map["auth_token"].comment
    assert before_map["phone"].param("value") == "13900139000"
    assert before_map["phone"].is_run is True
    assert before_map["base_url"].param("value") == "https://sec.example.com"
    assert before_map["base_url"].is_run is True

    # 2. dataconfig / vars 仅写入非敏感变量，绝不写入敏感明文
    dc = getattr(refined_tc, "dataconfig")
    tvars = getattr(refined_tc, "vars")
    assert "password" not in dc and "auth_token" not in dc
    assert "password" not in tvars and "auth_token" not in tvars
    assert dc["phone"] == "13900139000"
    assert dc["base_url"] == "https://sec.example.com"

    # 3. 序列化为 dict / YAML 后全局搜索，绝不允许出现敏感明文
    serialized_dict = serializer.testcase_to_dict(refined_tc)
    dumped_yaml = serializer.yaml.safe_dump(serialized_dict, allow_unicode=True)
    for leaked in (secret_pwd, secret_tok):
        assert leaked not in dumped_yaml
        assert leaked not in json.dumps(serialized_dict, ensure_ascii=False)
        for s in list(refined_tc.before.steps) + list(refined_tc.case.steps):
            if isinstance(s, Step):
                assert leaked not in s.comment
                assert all(leaked not in p.value for p in s.params)

    # 4. 告警明确提醒用户通过环境变量或运行配置注入敏感变量
    assert any("敏感变量 ${password} 未写入明文" in w for w in result.warnings)
    assert any("敏感变量 ${auth_token} 未写入明文" in w for w in result.warnings)


def test_llm_structured_json_wiring_and_fallback(monkeypatch):
    """use_llm=True 且未传 chat_fn 时优先走 complete_structured_json，失败时优雅降级。"""
    from autopilot.authoring import case_refiner

    called = {"structured": 0, "fallback": 0}

    def fake_structured(prompt, schema_name, schema, *, purpose="authoring", chat_fn=None):
        called["structured"] += 1
        assert schema_name == "case_refine"
        assert "steps" in schema["properties"]
        assert purpose == "authoring"
        return {
            "steps": [
                {"keyword_id": "web_element_click", "params": {"locator": "#go"}, "comment": "点击提交"},
                {"keyword_id": "web_verify_element_visible", "params": {"locator": "#ok"}, "comment": "校验结果"},
            ],
            "extracted_vars": {},
            "notes": "structured ok",
        }

    monkeypatch.setattr(case_refiner, "complete_structured_json", fake_structured)
    base_steps = [{"keyword_id": "web_element_click", "params": {"locator": "#go"}, "comment": ""}]
    res = refine_case_steps(base_steps, platform="web", use_llm=True)
    assert called["structured"] == 1
    assert res.used_llm is True
    assert [s["keyword_id"] for s in res.refined_steps] == [
        "web_element_click",
        "web_verify_element_visible",
    ]

    # structured 失败 → 回退 complete_json
    def fail_structured(*_args, **_kwargs):
        raise RuntimeError("structured unsupported")

    def fake_complete_json(_prompt, *, chat=None, purpose="authoring"):
        called["fallback"] += 1
        return {
            "steps": [
                {"keyword_id": "web_element_click", "params": {"locator": "#go"}, "comment": "回退成功"},
            ],
            "extracted_vars": {},
            "notes": "fallback ok",
        }

    monkeypatch.setattr(case_refiner, "complete_structured_json", fail_structured)
    monkeypatch.setattr(case_refiner, "complete_json", fake_complete_json)
    res_fb = refine_case_steps(base_steps, platform="web", use_llm=True)
    assert called["fallback"] == 1
    assert res_fb.used_llm is True
    assert res_fb.refined_steps[0]["comment"] == "回退成功"


def test_ui_action_wiring_for_ai_refine():
    from autopilot.ui.actions import ACTIONS_BY_ID, MENUS
    from autopilot.ui.main_window.authoring import AuthoringMixin

    spec = ACTIONS_BY_ID.get("authoring.ai_refine")
    assert spec is not None
    assert spec.text == "AI 精修当前用例"
    assert spec.slot == "authoring_ai_refine"
    assert callable(getattr(AuthoringMixin, "authoring_ai_refine", None))

    ai_menu = next(rows for title, rows in MENUS if title.startswith("AI"))
    assert "authoring.ai_refine" in ai_menu


def test_refine_testcase_model_preserves_control_flow_positions():
    from autopilot.model.testcase import StepSet

    cond_step = Step(
        keyword_id="if",
        comment="条件分支",
        params=[ParamValue("param1", "${flag}"), ParamValue("param2", "1")],
        children=[Step(keyword_id="web_element_click", params=[ParamValue("locator", "#ok")])],
    )
    step_set = StepSet(
        name="数据组",
        comment="循环组",
        children=[Step(keyword_id="web_element_click", params=[ParamValue("locator", "#item")])],
    )
    inner = StepInnerCase(relative_path="sub/inner.tc.yaml", comment="子用例")
    tc = TestCase(
        name="控制流保序",
        platform="http",
        case=Shell(
            name="case",
            steps=[
                Step(keyword_id="web_common_sleep", params=[ParamValue("millis", "500")]),
                Step(keyword_id="web_common_sleep", params=[ParamValue("millis", "500")]),
                cond_step,
                Step(keyword_id="http_get", params=[ParamValue("url", "https://a.test/1")]),
                step_set,
                Step(keyword_id="http_get", params=[ParamValue("url", "https://a.test/2")]),
                inner,
            ],
        ),
    )

    refined_tc, _res = refine_testcase_model(tc, use_llm=False)
    order = [
        (s.keyword_id if isinstance(s, Step) else type(s).__name__)
        for s in refined_tc.case.steps
    ]
    # Exact order: merged sleep -> if -> http_get + auto assert -> StepSet -> http_get + auto assert -> StepInnerCase
    assert order == [
        "web_common_sleep",
        "if",
        "http_get",
        "http_assert_status",
        "StepSet",
        "http_get",
        "http_assert_status",
        "StepInnerCase",
    ]


def test_secret_vars_field_masks_non_standard_secret_names_and_httpx_fallback(monkeypatch):
    import httpx

    # 1) Non-standard var name listed in secret_vars must still be masked in summary
    res = RefineResult(
        refined_steps=[],
        extracted_vars={"custom_cred": "VerySecret999!"},
        secret_vars={"custom_cred"},
    )
    summary = format_refine_summary(res)
    assert "VerySecret999!" not in summary
    assert "${custom_cred}" in summary

    # 2) httpx.HTTPError during use_llm=True falls back cleanly to deterministic refinement
    class _FailClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("simulated read timeout")

    monkeypatch.setenv("AUTOPILOT_AUTHORING_LLM_MODE", "local")
    monkeypatch.setenv("AP_AI_PROVIDER", "openai")
    monkeypatch.setenv("AP_AI_API_KEY", "test-key")
    monkeypatch.setattr(httpx, "Client", _FailClient)

    steps = [{"keyword_id": "web_element_click", "params": {"locator": "#go"}, "comment": ""}]
    res_fb = refine_case_steps(steps, platform="web", use_llm=True)
    assert res_fb.used_llm is False
    assert res_fb.refined_count == 1
    assert any("回退" in w for w in res_fb.warnings)


def test_refined_secret_placeholder_preserves_injected_base_vars_at_runtime():
    """运行时回归：禁用态敏感变量占位步骤不得覆盖外部注入的 base_vars。"""
    from autopilot.engine.suite import run_cases

    tc = TestCase(
        name="敏感变量运行时保留外部注入值",
        platform="http",
        case=Shell(
            name="case",
            steps=[
                Step(
                    keyword_id="http_post",
                    params=[
                        ParamValue("url", "https://svc.example.com/login"),
                        ParamValue("password", "HardcodedPass99!"),
                    ],
                    comment="登录接口",
                ),
                Step(
                    keyword_id="http_get",
                    params=[ParamValue("url", "https://svc.example.com/me")],
                    comment="查询资料",
                ),
            ],
        ),
    )

    refined_tc, _res = refine_testcase_model(tc, use_llm=False)
    pwd_steps = [
        s for s in refined_tc.before.steps
        if isinstance(s, Step) and s.keyword_id == "set_var" and s.param("name") == "password"
    ]
    assert len(pwd_steps) == 1
    assert pwd_steps[0].is_run is False

    # 用离线 set_var 步骤替代真实 HTTP 调用，验证 before.steps 执行后外部注入值保持不变
    refined_tc.case.steps = [
        Step(
            keyword_id="set_var",
            comment="观测运行时密码变量",
            params=[ParamValue("name", "observed_password"), ParamValue("value", "${password}")],
        )
    ]

    captured = {}
    suite_res = run_cases(
        [refined_tc],
        base_vars={"password": "RealEnvSecret"},
        on_context=lambda ctx: captured.setdefault("ctx", ctx),
    )
    assert suite_res.status == "succeeded"
    ctx = captured["ctx"]
    assert ctx.get_var("password") == "RealEnvSecret"
    assert ctx.get_var("observed_password") == "RealEnvSecret"
    assert ctx.get_var("base_url") == "https://svc.example.com"
