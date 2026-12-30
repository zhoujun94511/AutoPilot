"""Tests for unified 3-role AI model profiles."""

from __future__ import annotations

import json
import pytest

from autopilot.intent.model_profiles import (
    MODEL_ROLES,
    ModelProfile,
    list_model_profiles,
    resolve_model_profile,
)

_CLEAR_ENVS = (
    "AP_AI_PROFILES",
    "AP_AI_PROVIDER",
    "AP_AI_MODEL",
    "AP_AI_BASE_URL",
    "AP_AI_API_KEY",
    "AUTOPILOT_VISION_PROVIDER",
    "AUTOPILOT_VISION_MODEL",
    "AUTOPILOT_VISION_BASE_URL",
    "AUTOPILOT_VISION_API_KEY",
    "AUTOPILOT_VISION_IMAGE_MODE",
    "AUTOPILOT_VISION_ALLOW_LOCAL_KEY",
    "AUTOPILOT_PLATFORM_URL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_BASE_URL",
    "GEMINI_MODEL",
    "DASHSCOPE_API_KEY",
    "QWEN_API_KEY",
    "QWEN_BASE_URL",
    "DASHSCOPE_BASE_URL",
    "QWEN_MODEL",
    "DASHSCOPE_MODEL",
)


@pytest.fixture(autouse=True)
def _clean_ai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _CLEAR_ENVS:
        monkeypatch.delenv(key, raising=False)
    for role in MODEL_ROLES:
        prefix = f"AP_AI_PROFILE_{role.upper()}_"
        for suffix in ("PROVIDER", "MODEL", "BASE_URL", "API_KEY"):
            monkeypatch.delenv(f"{prefix}{suffix}", raising=False)


def test_explicit_grounding_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_PROVIDER", "qwen")
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_MODEL", "qwen-vl-max")
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1/")
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_API_KEY", "sk-grounding-secret")

    prof = resolve_model_profile("grounding")
    assert isinstance(prof, ModelProfile)
    assert prof.role == "grounding"
    assert prof.provider == "qwen"
    assert prof.model == "qwen-vl-max"
    assert prof.base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert prof.api_key == "sk-grounding-secret"
    assert prof.supports_vision is True
    assert prof.supports_tools is True
    assert prof.source == "env"


def test_json_profiles_configuration_and_env_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "AP_AI_PROFILES",
        json.dumps(
            {
                "planner": {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-ant-planner",
                },
                "fast": {
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "api_key": "sk-ds-fast",
                },
            }
        ),
    )

    planner = resolve_model_profile("planner")
    assert planner.provider == "anthropic"
    assert planner.model == "claude-sonnet-4-5"
    assert planner.api_key == "sk-ant-planner"
    assert planner.supports_vision is True
    assert planner.supports_tools is True
    assert planner.source == "json"

    fast = resolve_model_profile("fast")
    assert fast.provider == "deepseek"
    assert fast.model == "deepseek-chat"
    assert fast.base_url == "https://api.deepseek.com"
    assert fast.api_key == "sk-ds-fast"
    assert fast.supports_vision is False
    assert fast.supports_tools is True
    assert fast.source == "json"

    # Per-role env var overrides JSON for the same role
    monkeypatch.setenv("AP_AI_PROFILE_FAST_MODEL", "deepseek-v4-flash")
    fast_override = resolve_model_profile("fast")
    assert fast_override.model == "deepseek-v4-flash"
    assert fast_override.api_key == "sk-ds-fast"
    assert fast_override.source == "env"


def test_backward_compatible_fallback_to_intent_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AP_AI_PROVIDER", "openai")
    monkeypatch.setenv("AP_AI_MODEL", "gpt-5.4-mini")
    monkeypatch.setenv("AP_AI_API_KEY", "sk-openai-legacy")
    monkeypatch.setenv("AUTOPILOT_VISION_MODEL", "gpt-5.4")

    planner = resolve_model_profile("planner")
    assert planner.provider == "openai"
    assert planner.model == "gpt-5.4-mini"
    assert planner.base_url == "https://api.openai.com/v1"
    assert planner.api_key == "sk-openai-legacy"
    assert planner.supports_tools is True
    assert planner.source == "fallback"

    grounding = resolve_model_profile("grounding")
    assert grounding.provider == "openai"
    assert grounding.model == "gpt-5.4"
    assert grounding.supports_vision is True
    assert grounding.source == "fallback"

    fast = resolve_model_profile("fast")
    assert fast.provider == "openai"
    assert fast.model == "gpt-5.4-mini"
    assert fast.source == "fallback"


def test_list_model_profiles_redacts_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_a = "sk-super-secret-planner-999"
    secret_b = "sk-super-secret-grounding-888"
    monkeypatch.setenv("AP_AI_PROFILE_PLANNER_API_KEY", secret_a)
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_API_KEY", secret_b)

    summary = list_model_profiles()
    assert set(summary.keys()) == {"planner", "grounding", "fast"}
    assert summary["planner"]["has_api_key"] is True
    assert summary["grounding"]["has_api_key"] is True
    assert summary["fast"]["has_api_key"] is False

    serialized = json.dumps(summary)
    assert secret_a not in serialized
    assert secret_b not in serialized
    for info in summary.values():
        assert "api_key" not in info


def test_invalid_role_raises() -> None:
    with pytest.raises(ValueError, match="Unknown model profile role"):
        resolve_model_profile("unknown_role")


def test_grounding_profile_consumed_by_vision_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from autopilot.intent import vision_plugin

    monkeypatch.setenv("AP_AI_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-legacy")
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_PROVIDER", "qwen")
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_MODEL", "qwen-vl-max")
    monkeypatch.setenv(
        "AP_AI_PROFILE_GROUNDING_BASE_URL",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_API_KEY", "sk-grounding-only")

    captured: list[dict[str, object]] = []

    class _FakeResp:
        status_code = 200
        text = ""

        def json(self) -> dict[str, object]:
            return {
                "choices": [{"message": {"content": '{"candidates": []}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url: str, headers: dict[str, str], json: dict[str, object]):
            captured.append({"url": url, "headers": headers, "json": json})
            return _FakeResp()

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    reply = vision_plugin.call_vision_api(
        action="click",
        target="登录",
        value="",
        platform="web",
        content_parts=[{"type": "text", "text": "find login button"}],
    )
    assert reply == '{"candidates": []}'
    assert len(captured) == 1
    assert captured[0]["url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    assert captured[0]["headers"]["Authorization"] == "Bearer sk-grounding-only"  # type: ignore[index]
    assert captured[0]["json"]["model"] == "qwen-vl-max"  # type: ignore[index]


def test_planner_profile_consumed_by_llm_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from autopilot.authoring import llm_client

    monkeypatch.setenv("AP_AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-legacy")
    monkeypatch.setenv("AP_AI_PROFILE_PLANNER_PROVIDER", "anthropic")
    monkeypatch.setenv("AP_AI_PROFILE_PLANNER_MODEL", "claude-sonnet-4-5")
    monkeypatch.setenv("AP_AI_PROFILE_PLANNER_BASE_URL", "https://api.anthropic.com")
    monkeypatch.setenv("AP_AI_PROFILE_PLANNER_API_KEY", "sk-planner-secret")
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_MODEL", "gpt-5.4")
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("AP_AI_PROFILE_GROUNDING_API_KEY", "sk-grounding-secret")
    monkeypatch.setenv("AP_AI_PROFILE_FAST_MODEL", "deepseek-chat")

    assert llm_client.model_for_purpose("authoring") == "claude-sonnet-4-5"
    assert llm_client.model_for_purpose("planning") == "claude-sonnet-4-5"
    assert llm_client.local_base_url() == "https://api.anthropic.com"
    assert llm_client.local_api_key() == "sk-planner-secret"

    assert llm_client.model_for_purpose("locate") == "gpt-5.4"
    assert llm_client.local_base_url(purpose="locate") == "https://api.openai.com/v1"
    assert llm_client.local_api_key(purpose="locate") == "sk-grounding-secret"

    assert llm_client.model_for_purpose("fast") == "deepseek-chat"


def test_local_key_disallowed_blocks_profile_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTOPILOT_VISION_ALLOW_LOCAL_KEY", "0")
    monkeypatch.setenv("AP_AI_PROFILE_PLANNER_PROVIDER", "openai")
    monkeypatch.setenv("AP_AI_PROFILE_PLANNER_API_KEY", "sk-env-override")
    monkeypatch.setenv(
        "AP_AI_PROFILES",
        json.dumps({"fast": {"provider": "deepseek", "api_key": "sk-json-override"}}),
    )

    planner = resolve_model_profile("planner")
    fast = resolve_model_profile("fast")
    assert planner.api_key == ""
    assert fast.api_key == ""


def test_provider_override_does_not_leak_other_vendor_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AP_AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-only")
    monkeypatch.setenv("AP_AI_PROFILE_PLANNER_PROVIDER", "anthropic")

    planner = resolve_model_profile("planner")
    assert planner.provider == "anthropic"
    assert planner.api_key == ""

    # Explicit provider key for anthropic IS picked up
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-valid")
    planner_with_ant = resolve_model_profile("planner")
    assert planner_with_ant.api_key == "sk-ant-valid"
