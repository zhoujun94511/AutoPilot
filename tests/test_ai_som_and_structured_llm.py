"""Unit tests for P1-1: SoM visual grounding, coordinate click, and structured LLM outputs."""

from __future__ import annotations

import io
import json
from typing import Any

from autopilot.authoring import llm_client
from autopilot.intent import vision_plugin
from autopilot.intent.som import (
    annotate_som_screenshot,
    build_som_index,
    format_som_legend,
    resolve_som_candidate,
)
from autopilot.intent.structured_llm import (
    build_anthropic_tool_payload,
    build_openai_json_schema_format,
    build_openai_tool_payload,
    extract_structured_response,
    is_structured_unsupported_error,
)


def _make_png_bytes(width: int = 200, height: int = 120) -> bytes:
    from PIL import Image

    img = Image.new("RGB", (width, height), color=(240, 240, 240))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---- SoM tests ----


def test_build_som_index_and_format_legend():
    elements = [
        {
            "locator": "id=btn_login",
            "text": "登录",
            "type": "button",
            "bounds": [20, 40, 100, 40],
        },
        {
            "l": "accessibility_id=search_box",
            "tx": "搜索商品",
            "t": "android.widget.EditText",
            "p": "10,100,180,30",
        },
        # Invalid bounds & invisible elements must be skipped
        {"locator": "id=hidden", "text": "隐藏", "bounds": [0, 0, 50, 20], "visible": False},
        {"locator": "id=zero", "text": "零尺寸", "bounds": [0, 0, 0, 10]},
        # Valid bounds without locator
        {"text": "图标", "type": "icon", "bounds": [150, 10, 30, 30]},
    ]
    index_map = build_som_index(elements, max_marks=10, screen_size=(200, 200))
    assert list(index_map.keys()) == [1, 2, 3]

    first = index_map[1]
    assert first["locator"] == "id=btn_login"
    assert first["text"] == "登录"
    assert first["type"] == "button"
    assert first["bounds"] == [20, 40, 100, 40]
    assert first["center"] == (70, 60)
    assert first["norm_center"] == (0.35, 0.3)

    second = index_map[2]
    assert second["locator"] == "accessibility_id=search_box"
    assert second["type"] == "edittext"
    assert second["center"] == (100, 115)

    legend = format_som_legend(index_map)
    assert '[1] button "登录" (loc=id=btn_login)' in legend
    assert '[2] edittext "搜索商品" (loc=accessibility_id=search_box)' in legend
    assert '[3] icon "图标" (xy=165,25)' in legend

    truncated = format_som_legend(index_map, max_chars=45)
    assert "[1]" in truncated
    assert "[3]" not in truncated


def test_annotate_som_screenshot_draws_and_handles_invalid_bytes():
    png = _make_png_bytes(200, 120)
    index_map = build_som_index(
        [
            {"locator": "id=btn_login", "text": "登录", "type": "button", "bounds": [20, 30, 80, 30]},
            {"locator": "id=btn_cancel", "text": "取消", "type": "button", "bounds": [110, 30, 70, 30]},
        ],
        screen_size=(200, 120),
    )
    annotated = annotate_som_screenshot(png, index_map)
    assert annotated.startswith(b"\x89PNG\r\n\x1a\n")
    assert annotated != png

    # Graceful fallback on invalid bytes
    bad_bytes = b"not-a-valid-png"
    assert annotate_som_screenshot(bad_bytes, index_map) == bad_bytes
    assert annotate_som_screenshot(png, {}) == png


def test_resolve_som_candidate_by_mark_id():
    index_map = build_som_index(
        [
            {"locator": "id=btn_login", "text": "登录", "type": "button", "bounds": [20, 40, 100, 40]},
            {"text": "无定位图标", "type": "icon", "bounds": [140, 40, 40, 40]},
        ],
        screen_size=(200, 200),
    )
    cand = resolve_som_candidate(
        {"mark_id": 1, "confidence": 0.9, "reason": "匹配登录按钮"},
        index_map,
        action="click",
        value="",
        platform="android",
        screen_size=(200, 200),
    )
    assert cand is not None
    assert cand["locator"] == "id=btn_login"
    assert cand["keyword_id"] == "mobile_element_click"
    assert cand["resolver"] == "vision_som"
    assert cand["mark_id"] == 1

    # Mark without locator falls back to coordinate tap
    coord_cand = resolve_som_candidate(
        {"index": 2, "confidence": 0.8},
        index_map,
        action="click",
        value="",
        platform="android",
        screen_size=(200, 200),
    )
    assert coord_cand is not None
    assert coord_cand["resolver"] == "vision_som"
    assert coord_cand["keyword_id"] in ("mobile_tap", "mobile_tap_xy", "mobile_element_click_xy")
    assert coord_cand["coordinate_click"] == {"x": 160, "y": 60}


def test_resolve_som_candidate_by_normalized_bbox_hits_containing_element():
    index_map = build_som_index(
        [
            {"locator": "id=container", "text": "容器", "type": "div", "bounds": [0, 0, 1000, 1000]},
            {"locator": "id=btn_submit", "text": "提交", "type": "button", "bounds": [400, 500, 200, 100]},
        ],
        screen_size=(1000, 1000),
    )
    # Normalized 0..1 bbox centered at (0.5, 0.55) -> pixel (500, 550), inside smaller btn_submit
    cand = resolve_som_candidate(
        {"bbox": [0.42, 0.52, 0.58, 0.58], "confidence": 0.85},
        index_map,
        action="click",
        value="",
        platform="web",
        screen_size=(1000, 1000),
    )
    assert cand is not None
    assert cand["locator"] == "id=btn_submit"
    assert cand["keyword_id"] == "web_element_click"
    assert cand["resolver"] == "vision_som"
    assert cand["coordinate_click"] == {"x": 500, "y": 550}
    assert cand["mark_id"] == 2


def test_resolve_som_candidate_by_raw_pixel_point():
    index_map = build_som_index(
        [{"locator": "id=top_btn", "text": "顶部", "type": "button", "bounds": [10, 10, 50, 30]}],
        screen_size=(1080, 1920),
    )
    cand = resolve_som_candidate(
        {"point": [540, 1200], "confidence": 0.75, "reason": "底部悬浮图标"},
        index_map,
        action="click",
        value="",
        platform="android",
        screen_size=(1080, 1920),
    )
    assert cand is not None
    assert cand["resolver"] == "vision_som_coord"
    assert cand["keyword_id"] in ("mobile_tap", "mobile_tap_xy", "mobile_element_click_xy")
    assert cand["params"]["x"] == "540"
    assert cand["params"]["y"] == "1200"
    assert cand["coordinate_click"] == {"x": 540, "y": 1200}


# ---- structured_llm tests ----


def test_openai_tool_and_json_schema_builders():
    schema = {
        "type": "object",
        "properties": {"action": {"type": "string"}},
        "required": ["action"],
        "additionalProperties": False,
    }
    rf = build_openai_json_schema_format("step_plan", schema, strict=True)
    assert rf == {
        "type": "json_schema",
        "json_schema": {
            "name": "step_plan",
            "strict": True,
            "schema": schema,
        },
    }

    tool_payload = build_openai_tool_payload(
        [{"name": "emit_plan", "description": "Output plan", "parameters": schema}],
        tool_choice="required",
    )
    assert tool_payload["tool_choice"] == "required"
    assert tool_payload["tools"][0]["type"] == "function"
    assert tool_payload["tools"][0]["function"]["name"] == "emit_plan"
    assert tool_payload["tools"][0]["function"]["parameters"] == schema


def test_anthropic_tool_payload_conversion():
    openai_tools = [
        {
            "type": "function",
            "function": {
                "name": "emit_steps",
                "description": "Emit test steps",
                "parameters": {
                    "type": "object",
                    "properties": {"steps": {"type": "array"}},
                    "required": ["steps"],
                },
            },
        }
    ]
    payload = build_anthropic_tool_payload(openai_tools, forced_tool="emit_steps")
    assert payload["tool_choice"] == {"type": "tool", "name": "emit_steps"}
    assert len(payload["tools"]) == 1
    assert payload["tools"][0]["name"] == "emit_steps"
    assert payload["tools"][0]["input_schema"]["required"] == ["steps"]
    assert "parameters" not in payload["tools"][0]

    auto_payload = build_anthropic_tool_payload(openai_tools)
    assert auto_payload["tool_choice"] == {"type": "auto"}


def test_extract_structured_response_openai_anthropic_and_fallback():
    # 1. OpenAI tool_calls
    openai_tool_resp = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "emit_plan",
                                "arguments": '{"steps": [{"action": "click"}]}',
                            },
                        }
                    ],
                }
            }
        ]
    }
    assert extract_structured_response(openai_tool_resp, provider="openai") == {
        "steps": [{"action": "click"}]
    }

    # 2. Anthropic tool_use
    anthropic_tool_resp = {
        "content": [
            {"type": "text", "text": "thinking..."},
            {"type": "tool_use", "id": "tu_1", "name": "emit_plan", "input": {"ok": True}},
        ]
    }
    assert extract_structured_response(anthropic_tool_resp, provider="anthropic") == {"ok": True}

    # 3. Fallback to OpenAI message.content fenced JSON
    openai_text_resp = {
        "choices": [{"message": {"content": '```json\n{"candidates": [{"mark_id": 2}]}\n```'}}]
    }
    assert extract_structured_response(openai_text_resp, provider="openai") == {
        "candidates": [{"mark_id": 2}]
    }

    # 4. Fallback to Anthropic text block JSON
    anthropic_text_resp = {
        "content": [{"type": "text", "text": 'Result: {"status": "ready"}'}]
    }
    assert extract_structured_response(anthropic_text_resp, provider="anthropic") == {
        "status": "ready"
    }


def test_is_structured_unsupported_error():
    assert is_structured_unsupported_error(400, '{"error": "response_format json_schema is not supported"}') is True
    assert is_structured_unsupported_error(422, "unknown field: tool_choice") is True
    assert is_structured_unsupported_error(400, "invalid api key") is False
    assert is_structured_unsupported_error(401, "response_format unauthorized") is False
    assert is_structured_unsupported_error(500, "response_format internal error") is False


# ---- vision_plugin SoM integration tests ----


def test_vision_plugin_parses_som_mark_id_without_xpath():
    raw_reply = json.dumps(
        {
            "candidates": [
                {"mark_id": 1, "confidence": 0.92, "reason": "图例 [1] 为登录按钮"}
            ]
        },
        ensure_ascii=False,
    )
    hints = vision_plugin.parse_vision_response(raw_reply)
    assert len(hints) == 1
    assert hints[0]["mark_id"] == 1
    assert hints[0]["locator"] == ""

    som_index = build_som_index(
        [{"locator": "id=btn_login", "text": "登录", "type": "button", "bounds": [10, 20, 80, 30]}],
        screen_size=(200, 120),
    )
    cands = vision_plugin.candidates_from_hints(
        hints,
        action="click",
        value="",
        platform="android",
        som_index=som_index,
        screen_size=(200, 120),
    )
    assert len(cands) == 1
    assert cands[0]["locator"] == "id=btn_login"
    assert cands[0]["resolver"] == "vision_som"
    assert cands[0]["keyword_id"] == "mobile_element_click"


def test_vision_plugin_build_payload_includes_som_legend(monkeypatch):
    monkeypatch.setenv("AUTOPILOT_VISION_IMAGE_MODE", "force")
    monkeypatch.setenv("AUTOPILOT_VISION_DOM", "1")
    monkeypatch.setenv("AUTOPILOT_VISION_SCREENSHOT", "1")
    monkeypatch.setattr(
        vision_plugin,
        "collect_ui_elements",
        lambda ctx, platform="web": [
            {"locator": "id=btn_login", "text": "登录", "type": "button", "bounds": [20, 20, 80, 30]}
        ],
    )
    parts, meta = vision_plugin.build_vision_payload(
        action="click",
        target="登录",
        value="",
        platform="web",
        png=_make_png_bytes(200, 120),
    )
    assert meta["som"] is True
    assert meta["som_count"] == 1
    assert 1 in meta["som_index"]
    assert meta["screenshot"] is True
    text_part = next(p["text"] for p in parts if p.get("type") == "text")
    assert '[1] button "登录" (loc=id=btn_login)' in text_part


# ---- authoring llm_client.complete_structured_json tests ----


def test_complete_structured_json_with_chat_fn_fallback():
    out = llm_client.complete_structured_json(
        "hello",
        "demo_schema",
        {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        chat_fn=lambda _p: '{"ok": true}',
    )
    assert out == {"ok": True}


def test_complete_structured_json_openai_fallback_on_400(monkeypatch):
    import httpx

    monkeypatch.setenv("AUTOPILOT_AUTHORING_LLM_MODE", "local")
    monkeypatch.setenv("AP_AI_PROVIDER", "openai")
    monkeypatch.setenv("AP_AI_API_KEY", "test-local-key")
    monkeypatch.setenv("AP_AI_MODEL", "gpt-5.4-mini")

    captured: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, status_code: int, body: dict[str, Any] | str):
            self.status_code = status_code
            self._body = body
            self.text = body if isinstance(body, str) else json.dumps(body)

        def json(self) -> Any:
            return self._body

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
            captured.append({"url": url, "json": json})
            if "response_format" in json:
                return _FakeResp(400, '{"error": "response_format json_schema is not supported"}')
            return _FakeResp(200, {"choices": [{"message": {"content": '{"fallback": true}'}}]})

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    res = llm_client.complete_structured_json(
        "plan steps",
        "plan_schema",
        {"type": "object", "properties": {"fallback": {"type": "boolean"}}},
    )
    assert res == {"fallback": True}
    assert len(captured) == 2
    assert captured[0]["json"]["response_format"]["type"] == "json_schema"
    assert "response_format" not in captured[1]["json"]


def test_complete_structured_json_anthropic_forced_tool(monkeypatch):
    import httpx

    monkeypatch.setenv("AUTOPILOT_AUTHORING_LLM_MODE", "local")
    monkeypatch.setenv("AP_AI_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")

    captured: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "emit_case",
                        "input": {"title": "登录校验"},
                    }
                ]
            }

        def raise_for_status(self) -> None:
            return None

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
            captured.append({"url": url, "json": json})
            return _FakeResp()

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    res = llm_client.complete_structured_json(
        "create case",
        "emit_case",
        {"type": "object", "properties": {"title": {"type": "string"}}},
    )
    assert res == {"title": "登录校验"}
    assert len(captured) == 1
    assert captured[0]["json"]["tool_choice"] == {"type": "tool", "name": "emit_case"}
    assert captured[0]["json"]["tools"][0]["input_schema"]["type"] == "object"


# ---- web_click_xy & runtime vision_som screenshot tracking tests ----


def test_web_click_xy_registered_and_executes_playwright_mouse_click():
    import pytest
    import autopilot.keywords.web.element  # noqa: F401
    from autopilot.intent.som import _coordinate_keyword_id
    from autopilot.keywords.context import ExecutionContext
    from autopilot.keywords.registry import REGISTRY, KeywordError

    assert "web_click_xy" in REGISTRY
    assert _coordinate_keyword_id("web") == "web_click_xy"

    clicks: list[tuple[float, float]] = []

    class _FakeMouse:
        def click(self, x: float, y: float) -> None:
            clicks.append((x, y))

    class _FakePage:
        mouse = _FakeMouse()

    class _FakeAdapter:
        page = _FakePage()

    class _FakeManager:
        engine = "playwright"

        def driver(self):
            return _FakeAdapter()

    ctx = ExecutionContext()
    ctx.web = _FakeManager()  # type: ignore[attr-defined]

    kw = REGISTRY["web_click_xy"]
    kw.func(ctx, x=320, y="240")
    assert clicks == [(320.0, 240.0)]

    with pytest.raises(KeywordError):
        kw.func(ctx, x="bad", y="10")


def test_intent_runtime_records_screenshot_used_for_vision_som(monkeypatch, tmp_path):
    import autopilot.keywords.web.element  # noqa: F401
    from autopilot.intent import runtime as rt_mod
    from autopilot.keywords.context import ExecutionContext

    clicks: list[tuple[float, float]] = []

    class _FakeMouse:
        def click(self, x: float, y: float) -> None:
            clicks.append((x, y))

    class _FakePage:
        mouse = _FakeMouse()

    class _FakeAdapter:
        page = _FakePage()

    class _FakeManager:
        engine = "playwright"

        def driver(self):
            return _FakeAdapter()

    ctx = ExecutionContext()
    ctx.web = _FakeManager()  # type: ignore[attr-defined]
    ctx.set_var("__project_path__", str(tmp_path))
    ctx.set_var("__last_vision_used_screenshot__", True)

    monkeypatch.setattr(rt_mod, "detect_platform", lambda _ctx: "web")
    monkeypatch.setattr(
        rt_mod,
        "resolve_candidates",
        lambda **kwargs: [
            {
                "keyword_id": "web_click_xy",
                "params": {"x": 150, "y": 260},
                "locator": "xy::150,260",
                "score": 0.9,
                "resolver": "vision_som",
            }
        ],
    )

    out = rt_mod.IntentRuntime(ctx).run(
        intent_id="som_step_1",
        action="click",
        target="提交按钮",
        logical_case_id="case_som_1",
    )
    assert out.binding_hit == "resolved"
    assert out.keyword_id == "web_click_xy"
    assert out.resolve_strategy == "vision_som"
    assert out.perception_used_screenshot is True
    assert clicks == [(150.0, 260.0)]
    meta = ctx.get_var("__last_intent_meta__")
    assert isinstance(meta, dict)
    assert meta["perception_used_screenshot"] is True
    assert meta["resolve_strategy"] == "vision_som"


def test_resolve_som_candidate_inverse_transforms_crop_and_scale():
    # Mark in cropped+scaled image space: bounds [40, 60, 40, 20] -> center (60, 70)
    # With crop_box=(100, 200, 500, 600) and scale_xy=(0.5, 0.5):
    # orig_x = round(60 / 0.5) + 100 = 220, orig_y = round(70 / 0.5) + 200 = 340
    index_map = build_som_index(
        [{"text": "无定位图标", "type": "icon", "bounds": [40, 60, 40, 20]}],
        screen_size=(200, 200),
    )
    cand_mark = resolve_som_candidate(
        {"mark_id": 1, "confidence": 0.9},
        index_map,
        action="click",
        value="",
        platform="android",
        screen_size=(200, 200),
        crop_box=(100, 200, 500, 600),
        scale_xy=(0.5, 0.5),
    )
    assert cand_mark is not None
    assert cand_mark["params"]["x"] == "220"
    assert cand_mark["params"]["y"] == "340"
    assert cand_mark["locator"] == "xy::220,340"
    assert cand_mark["coordinate_click"] == {"x": 220, "y": 340}

    # Raw pixel point via candidates_from_hints on web
    cands = vision_plugin.candidates_from_hints(
        [{"point": [50, 80], "confidence": 0.8}],
        action="click",
        value="",
        platform="web",
        som_index={},
        screen_size=(200, 200),
        crop_box=(10, 20, 410, 420),
        scale_xy=(0.5, 0.5),
    )
    assert len(cands) == 1
    assert cands[0]["keyword_id"] == "web_click_xy"
    assert cands[0]["params"] == {"x": 110, "y": 180}
    assert cands[0]["coordinate_click"] == {"x": 110, "y": 180}


def test_httpx_error_wrapped_in_vision_plugin_and_llm_client(monkeypatch):
    import httpx
    import pytest
    from autopilot.authoring.contract import AuthoringError

    class _TimeoutClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            raise httpx.ConnectTimeout("simulated timeout")

    monkeypatch.setattr(httpx, "Client", _TimeoutClient)

    # 1) llm_client.chat_local & complete_structured_json wrap httpx.HTTPError as AuthoringError
    monkeypatch.setenv("AUTOPILOT_AUTHORING_LLM_MODE", "local")
    monkeypatch.setenv("AP_AI_PROVIDER", "openai")
    monkeypatch.setenv("AP_AI_API_KEY", "test-local-key")
    monkeypatch.setenv("AP_AI_MODEL", "gpt-5.4-mini")

    with pytest.raises(AuthoringError, match="LLM 请求失败"):
        llm_client.chat_local("hello")
    with pytest.raises(AuthoringError, match="LLM 请求失败"):
        llm_client.complete_structured_json(
            "hello",
            "demo",
            {"type": "object", "properties": {"ok": {"type": "boolean"}}},
        )

    # 2) vision_plugin.propose_candidates degrades cleanly to [] on httpx.HTTPError
    monkeypatch.setenv("AUTOPILOT_VISION_API_KEY", "test-vision-key")
    monkeypatch.setattr(
        vision_plugin,
        "build_vision_payload",
        lambda **kwargs: ([{"type": "text", "text": "find login"}], {"som_index": {}}),
    )
    assert (
        vision_plugin.propose_candidates(
            action="click", target="登录", value="", platform="web"
        )
        == []
    )
