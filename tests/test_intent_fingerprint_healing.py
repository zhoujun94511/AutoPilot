"""Tests for P1-2 runtime multi-attribute element fingerprint self-healing."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema

from autopilot.intent import runtime as runtime_module
from autopilot.intent import vision
from autopilot.intent.bindings import intent_signature, load_binding, upsert_step_binding
from autopilot.intent.fingerprint import (
    extract_element_fingerprint,
    find_fingerprint_candidates,
    score_fingerprint_match,
)
from autopilot.intent.runtime import IntentRuntime
from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.registry import LocatorLookupError


def _sample_login_screen(*, login_text: str = "登录", login_rid: str = "com.app:id/btn_login") -> list[dict]:
    return [
        {
            "platform": "android",
            "class": "android.widget.EditText",
            "tag": "EditText",
            "text": "手机号",
            "resource_id": "com.app:id/input_phone",
            "clickable": True,
            "editable": True,
            "bounds": [80, 420, 920, 120],
            "locators": {"id": "com.app:id/input_phone"},
        },
        {
            "platform": "android",
            "class": "android.widget.EditText",
            "tag": "EditText",
            "text": "密码",
            "resource_id": "com.app:id/input_pwd",
            "clickable": True,
            "editable": True,
            "bounds": [80, 580, 920, 120],
            "locators": {"id": "com.app:id/input_pwd"},
        },
        {
            "platform": "android",
            "class": "android.widget.Button",
            "tag": "Button",
            "text": login_text,
            "resource_id": login_rid,
            "content_desc": "submit_login",
            "clickable": True,
            "editable": False,
            "bounds": [80, 760, 920, 130],
            "locators": {"id": login_rid, "accessibility_id": "submit_login"},
        },
        {
            "platform": "android",
            "class": "android.widget.TextView",
            "tag": "TextView",
            "text": "忘记密码",
            "resource_id": "com.app:id/link_forgot",
            "clickable": True,
            "editable": False,
            "bounds": [700, 920, 300, 60],
            "locators": {"id": "com.app:id/link_forgot"},
        },
        {
            "platform": "android",
            "class": "android.widget.TextView",
            "tag": "TextView",
            "text": "注册新账号",
            "resource_id": "com.app:id/link_register",
            "clickable": True,
            "editable": False,
            "bounds": [80, 920, 320, 60],
            "locators": {"id": "com.app:id/link_register"},
        },
    ]


def test_exact_attribute_match_scores_near_one():
    elements = _sample_login_screen()
    login_btn = elements[2]
    fp = extract_element_fingerprint(login_btn, all_elements=elements, screen_size=(1080, 1920))

    assert fp["resource_id"] == "com.app:id/btn_login"
    assert fp["accessibility_id"] == "submit_login"
    assert fp["text"] == "登录"
    assert fp["clickable"] is True
    assert fp["editable"] is False
    assert len(fp["rel_bounds"]) == 4
    assert len(fp["neighbors"]) == 4

    score, breakdown = score_fingerprint_match(
        fp, login_btn, all_elements=elements, screen_size=(1080, 1920)
    )
    assert score >= 0.99
    assert breakdown["id"] == 1.0
    assert breakdown["text"] == 1.0
    assert breakdown["role"] == 1.0
    assert breakdown["geometry"] == 1.0
    assert breakdown["neighbors"] == 1.0


def test_partial_fingerprint_renormalizes_weights():
    partial_fp = {"text": "登录", "clickable": True}
    cand = {"text": "登录", "clickable": True, "class": "android.widget.Button"}
    score, breakdown = score_fingerprint_match(partial_fp, cand)
    assert score == 1.0
    assert set(breakdown.keys()) == {"text", "role"}


def test_text_changed_heals_with_same_resource_id_position_and_neighbors():
    orig_elements = _sample_login_screen(login_text="登录", login_rid="com.app:id/btn_login")
    saved_fp = extract_element_fingerprint(
        orig_elements[2], all_elements=orig_elements, screen_size=(1080, 1920)
    )

    updated_elements = _sample_login_screen(login_text="立即登录", login_rid="com.app:id/btn_login")
    cands = find_fingerprint_candidates(
        saved_fp,
        updated_elements,
        keyword_id="mobile_element_click",
        action="click",
        value="",
        screen_size=(1080, 1920),
    )
    assert cands
    top = cands[0]
    assert top["locator"] == "id::com.app:id/btn_login"
    assert top["resolver"] == "fingerprint"
    assert top["score"] >= 0.85
    assert top["fingerprint"]["text"] == "立即登录"
    assert top["match_breakdown"]["id"] == 1.0
    assert top["match_breakdown"]["text"] > 0.7


def test_obfuscated_resource_id_heals_with_text_position_and_neighbors():
    orig_elements = _sample_login_screen(login_text="登录", login_rid="com.app:id/btn_login")
    # Remove accessibility_id to simulate React/Flutter build where only obfuscated ID exists
    orig_elements[2].pop("content_desc", None)
    orig_elements[2]["locators"].pop("accessibility_id", None)
    saved_fp = extract_element_fingerprint(
        orig_elements[2], all_elements=orig_elements, screen_size=(1080, 1920)
    )

    obfuscated_elements = _sample_login_screen(login_text="登录", login_rid="com.app:id/x9f2k1")
    obfuscated_elements[2].pop("content_desc", None)
    obfuscated_elements[2]["locators"].pop("accessibility_id", None)

    cands = find_fingerprint_candidates(
        saved_fp,
        obfuscated_elements,
        keyword_id="mobile_element_click",
        action="click",
        value="",
        screen_size=(1080, 1920),
    )
    assert cands
    top = cands[0]
    assert top["locator"] == "id::com.app:id/x9f2k1"
    assert top["score"] >= 0.55
    assert top["match_breakdown"]["id"] == 0.0
    assert top["match_breakdown"]["text"] == 1.0
    assert top["match_breakdown"]["geometry"] == 1.0
    assert top["match_breakdown"]["neighbors"] == 1.0


def test_unrelated_element_rejected_below_threshold():
    orig_elements = _sample_login_screen()
    saved_fp = extract_element_fingerprint(
        orig_elements[2], all_elements=orig_elements, screen_size=(1080, 1920)
    )

    unrelated_elements = [
        {
            "platform": "android",
            "class": "android.widget.ImageView",
            "tag": "ImageView",
            "text": "广告横幅",
            "resource_id": "com.app:id/promo_banner_img",
            "clickable": False,
            "editable": False,
            "bounds": [0, 0, 200, 200],
            "locators": {"id": "com.app:id/promo_banner_img"},
        },
        {
            "platform": "android",
            "class": "android.widget.Switch",
            "tag": "Switch",
            "text": "夜间模式",
            "resource_id": "com.app:id/switch_dark",
            "clickable": True,
            "editable": False,
            "bounds": [900, 100, 120, 60],
            "locators": {"id": "com.app:id/switch_dark"},
        },
    ]

    score, _ = score_fingerprint_match(
        saved_fp, unrelated_elements[0], all_elements=unrelated_elements, screen_size=(1080, 1920)
    )
    assert score < 0.55

    cands = find_fingerprint_candidates(
        saved_fp,
        unrelated_elements,
        keyword_id="mobile_element_click",
        action="click",
        value="",
        screen_size=(1080, 1920),
    )
    assert cands == []


def test_binding_omits_fingerprint_when_none(tmp_path: Path):
    entry = upsert_step_binding(
        tmp_path,
        "lc-no-fp",
        "s1",
        platform="web",
        keyword_id="web_element_click",
        params={"locator": "id::submit"},
    )
    assert "fingerprint" not in entry
    loaded = load_binding(tmp_path, "lc-no-fp")
    assert "fingerprint" not in loaded["steps"]["s1"]


def test_runtime_fingerprint_self_healing_e2e_zero_llm_and_persists(tmp_path: Path, monkeypatch):
    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(tmp_path))
    ctx.set_var("__run_platform__", "android")
    rt = IntentRuntime(ctx)

    # Initial screen & saved binding with old obfuscated locator + fingerprint
    orig_elements = _sample_login_screen(login_text="登录", login_rid="com.app:id/btn_login_v1")
    orig_elements[2].pop("content_desc", None)
    orig_elements[2]["locators"].pop("accessibility_id", None)
    saved_fp = extract_element_fingerprint(orig_elements[2], all_elements=orig_elements)

    sig = intent_signature("click", "登录", "", "点击登录", "ui")
    upsert_step_binding(
        tmp_path,
        "lc-heal",
        "s1",
        platform="android",
        keyword_id="mobile_element_click",
        params={"locator": "id::com.app:id/btn_login_v1"},
        candidates=[
            {
                "keyword_id": "mobile_element_click",
                "locator": "id::com.app:id/btn_login_v1",
                "params": {"locator": "id::com.app:id/btn_login_v1"},
                "resolver": "accessibility",
                "score": 0.9,
            }
        ],
        resolver="accessibility",
        revision_id="rev-1",
        signature=sig,
        fingerprint=saved_fp,
    )

    # New screen: resource_id changed to v2, text + layout + neighbors remain
    new_elements = _sample_login_screen(login_text="登录", login_rid="com.app:id/btn_login_v2")
    new_elements[2].pop("content_desc", None)
    new_elements[2]["locators"].pop("accessibility_id", None)

    monkeypatch.setattr(runtime_module, "collect_ui_elements", lambda _ctx, *, platform: new_elements)

    # Guard: neither heuristic resolve_candidates nor Vision should be called!
    resolve_calls: list[dict] = []
    vision_calls: list[dict] = []
    monkeypatch.setattr(
        runtime_module,
        "resolve_candidates",
        lambda **kw: resolve_calls.append(kw) or [],
    )
    monkeypatch.setattr(
        vision,
        "vision_candidates",
        lambda **kw: vision_calls.append(kw) or [],
    )

    invoked: list[tuple[str, dict]] = []

    def fake_invoke(kid: str, params: dict) -> None:
        invoked.append((kid, dict(params)))
        if params.get("locator") == "id::com.app:id/btn_login_v1":
            raise LocatorLookupError("Element not found: com.app:id/btn_login_v1")

    monkeypatch.setattr(rt, "_invoke", fake_invoke)

    outcome = rt.run(
        intent_id="s1",
        action="click",
        target="登录",
        text="点击登录",
        logical_case_id="lc-heal",
        revision_id="rev-1",
    )

    assert outcome.binding_hit == "healed"
    assert outcome.heal_applied is True
    assert outcome.resolve_strategy == "fingerprint"
    assert outcome.keyword_id == "mobile_element_click"
    assert resolve_calls == []
    assert vision_calls == []
    assert [p["locator"] for _, p in invoked] == [
        "id::com.app:id/btn_login_v1",
        "id::com.app:id/btn_login_v2",
    ]

    # Verify updated locator + fresh fingerprint persisted and schema-valid
    doc = load_binding(tmp_path, "lc-heal")
    step = doc["steps"]["s1"]
    assert step["params"]["locator"] == "id::com.app:id/btn_login_v2"
    assert step["resolver"] == "fingerprint"
    assert step["heal_count"] == 1
    assert step["fingerprint"]["resource_id"] == "com.app:id/btn_login_v2"
    assert step["fingerprint"]["text"] == "登录"

    schema_path = Path(__file__).resolve().parents[1] / "contracts/jsonschema/step_binding.v1.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(doc)

    # Next run hits the persisted healed locator directly from cache (0 heal, 0 LLM)
    invoked.clear()
    second = rt.run(
        intent_id="s1",
        action="click",
        target="登录",
        text="点击登录",
        logical_case_id="lc-heal",
        revision_id="rev-1",
    )
    assert second.binding_hit == "cache"
    assert second.resolve_strategy == "cache"
    assert [p["locator"] for _, p in invoked] == ["id::com.app:id/btn_login_v2"]
