"""环境变量默认兜底与 .env 加载。"""

from __future__ import annotations

from pathlib import Path

from autopilot.intent.config import (
    chat_model,
    intent_vision_enabled,
    intent_webhook_host,
    intent_webhook_port,
    vision_base_url,
    vision_model,
    vision_reasoning_effort,
    vision_temperature,
    vision_timeout_sec,
    vision_verbosity,
)
from autopilot.runtime.env_file import load_env_file


def test_intent_config_defaults(monkeypatch):
    for k in list(__import__("os").environ):
        if (
            k.startswith("AUTOPILOT_")
            or k.startswith("AP_AI_")
            or k.startswith("DEEPSEEK_")
            or k == "OPENAI_API_KEY"
        ):
            monkeypatch.delenv(k, raising=False)
    assert intent_vision_enabled() is False
    assert intent_webhook_host() == "127.0.0.1"
    assert intent_webhook_port() == 8765
    assert vision_base_url() == "https://api.openai.com/v1"
    assert vision_model() == "gpt-5.4-mini"
    assert vision_timeout_sec() == 45.0
    assert vision_reasoning_effort() == "none"
    assert vision_temperature() == 0.1
    assert vision_verbosity() == "none"


def test_intent_vision_not_auto_enabled_by_key(monkeypatch):
    monkeypatch.delenv("AUTOPILOT_INTENT_VISION", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert intent_vision_enabled() is False
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    assert intent_vision_enabled() is False
    monkeypatch.setenv("AUTOPILOT_INTENT_VISION", "1")
    assert intent_vision_enabled() is True


def test_chat_model_ignores_locate_and_vision_upgrade(monkeypatch):
    monkeypatch.delenv("AP_AI_MODEL", raising=False)
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("AP_AI_LOCATE_MODEL", "deepseek-v4-pro")
    assert chat_model() == "deepseek-v4-flash"


def test_vision_model_deepseek_only_upgrade(monkeypatch):
    from autopilot.intent.config import vision_model
    from autopilot.intent.provider_profile import DEFAULT_DEEPSEEK_VISION_MODEL

    monkeypatch.delenv("AUTOPILOT_VISION_MODEL", raising=False)
    monkeypatch.setenv("AUTOPILOT_VISION_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("AP_AI_MODEL", "gpt-5.4-mini")
    assert vision_model() == "gpt-5.4-mini"
    monkeypatch.setenv("AUTOPILOT_VISION_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
    monkeypatch.setenv("AP_AI_MODEL", "gemini-3.5-flash")
    assert vision_model() == "gemini-3.5-flash"
    monkeypatch.setenv(
        "AUTOPILOT_VISION_BASE_URL",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    monkeypatch.setenv("AP_AI_MODEL", "qwen-plus")
    assert vision_model() == "qwen-plus"
    monkeypatch.setenv("AUTOPILOT_VISION_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-v4-flash")
    assert vision_model() == DEFAULT_DEEPSEEK_VISION_MODEL


def test_vision_temperature_verbosity_env(monkeypatch):
    monkeypatch.setenv("AUTOPILOT_VISION_TEMPERATURE", "0.3")
    monkeypatch.setenv("AUTOPILOT_VISION_VERBOSITY", "medium")
    monkeypatch.setenv("AUTOPILOT_VISION_REASONING_EFFORT", "low")
    assert vision_temperature() == 0.3
    assert vision_verbosity() == "medium"
    assert vision_reasoning_effort() == "low"

    monkeypatch.delenv("AUTOPILOT_VISION_TEMPERATURE", raising=False)
    monkeypatch.delenv("AUTOPILOT_VISION_VERBOSITY", raising=False)
    monkeypatch.setenv("AP_AI_TEMPERATURE", "0.4")
    monkeypatch.setenv("AP_AI_VERBOSITY", "high")
    assert vision_temperature() == 0.4
    assert vision_verbosity() == "high"


def test_load_env_file_does_not_override(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AUTOPILOT_INTENT_VISION", "0")
    # load_env_file 直写 os.environ：先登记该键，既保证 override=False 可验证，
    # 也让 monkeypatch 在收尾时清掉，避免污染后续用例
    monkeypatch.delenv("AUTOPILOT_INTENT_WEBHOOK_PORT", raising=False)
    env = tmp_path / ".env"
    env.write_text("AUTOPILOT_INTENT_VISION=1\nAUTOPILOT_INTENT_WEBHOOK_PORT=9999\n", encoding="utf-8")
    assert load_env_file(env, override=False) is True
    assert __import__("os").environ["AUTOPILOT_INTENT_VISION"] == "0"
    assert __import__("os").environ["AUTOPILOT_INTENT_WEBHOOK_PORT"] == "9999"


def _clear_ai_env(monkeypatch) -> None:
    import os

    prefixes = (
        "AUTOPILOT_",
        "AP_AI_",
        "OPENAI_",
        "DEEPSEEK_",
        "DASHSCOPE_",
        "QWEN_",
        "GEMINI_",
        "GOOGLE_",
        "ANTHROPIC_",
    )
    for k in list(os.environ):
        if k.startswith(prefixes):
            monkeypatch.delenv(k, raising=False)


def test_multi_provider_routing_six_combinations(monkeypatch):
    from autopilot.authoring import llm_client as lc
    from autopilot.intent import config as cfg

    # 1. 显式 AP_AI_PROVIDER=openai 永不被模型前缀改写为 DashScope/DeepSeek/Gemini
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("AP_AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai-1")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-qwen-1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-1")
    monkeypatch.setenv("GEMINI_API_KEY", "sk-gem-1")
    monkeypatch.setenv("AP_AI_MODEL", "qwen-plus")
    assert cfg.vision_base_url() == "https://api.openai.com/v1"
    assert cfg.vision_api_key() == "sk-oai-1"
    assert lc.local_base_url("qwen-plus") == "https://api.openai.com/v1"
    assert lc.local_api_key("qwen-plus") == "sk-oai-1"
    assert lc.local_base_url("deepseek-chat") == "https://api.openai.com/v1"
    assert lc.local_api_key("deepseek-chat") == "sk-oai-1"

    # 2. 显式自定义 OPENAI_BASE_URL（无其他 AP_AI_PROVIDER）走网关 + OPENAI_API_KEY，绝不把 DashScope Key 发给网关
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.corp.local/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-gw-2")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-qwen-2")
    monkeypatch.setenv("QWEN_MODEL", "qwen-plus")
    assert cfg.vision_base_url() == "https://gateway.corp.local/v1"
    assert cfg.vision_api_key() == "sk-gw-2"
    assert lc.local_base_url("qwen-plus") == "https://gateway.corp.local/v1"
    assert lc.local_api_key("qwen-plus") == "sk-gw-2"
    # 即使没有 OPENAI_API_KEY，也绝不能把 DASHSCOPE_API_KEY 发给自定义网关
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert cfg.vision_api_key() == ""
    assert lc.local_api_key("qwen-plus") == ""

    # 3. OPENAI_API_KEY + DASHSCOPE_API_KEY + QWEN_MODEL：base_url 与 api_key 必须同源
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai-3")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-qwen-3")
    monkeypatch.setenv("QWEN_MODEL", "qwen-plus")
    assert cfg.vision_base_url() == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert cfg.vision_api_key() == "sk-qwen-3"
    assert lc.local_base_url() == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert lc.local_api_key() == "sk-qwen-3"
    assert lc.local_model() == "qwen-plus"

    # 4. OPENAI_API_KEY + GEMINI_API_KEY + GEMINI_MODEL：base_url 与 api_key 同源
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai-4")
    monkeypatch.setenv("GEMINI_API_KEY", "sk-gem-4")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    assert cfg.vision_base_url() == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert cfg.vision_api_key() == "sk-gem-4"
    assert lc.local_base_url() == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert lc.local_api_key() == "sk-gem-4"
    assert lc.local_model() == "gemini-2.5-flash"

    # 5. OPENAI_API_KEY + DEEPSEEK_API_KEY + DEEPSEEK_MODEL：base_url 与 api_key 同源
    _clear_ai_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai-5")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-5")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-chat")
    assert cfg.vision_base_url() == "https://api.deepseek.com"
    assert cfg.vision_api_key() == "sk-ds-5"
    assert lc.local_base_url() == "https://api.deepseek.com"
    assert lc.local_api_key() == "sk-ds-5"
    assert lc.local_model() == "deepseek-chat"

    # 6. 仅配单家非 OpenAI Key（无 OPENAI_API_KEY、无显式模型）时，local_model 默认切到该厂商模型而非 gpt-5.4-mini
    for env_key, expected_model, expected_url in (
        ("DEEPSEEK_API_KEY", "deepseek-chat", "https://api.deepseek.com"),
        ("DASHSCOPE_API_KEY", "qwen-plus", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
        ("GEMINI_API_KEY", "gemini-2.5-flash", "https://generativelanguage.googleapis.com/v1beta/openai"),
    ):
        _clear_ai_env(monkeypatch)
        monkeypatch.setenv(env_key, "sk-only-6")
        assert lc.local_model() == expected_model
        assert cfg.chat_model() == expected_model
        assert lc.local_base_url() == expected_url
        assert lc.local_api_key() == "sk-only-6"
