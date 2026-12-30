"""Authoring LLM 客户端：企业默认 Platform 持钥网关；本机 AP_AI_* 为逃生口。"""

from __future__ import annotations

import json
import os
import re
import threading
from typing import Any, Callable

from ..intent import config as _intent_cfg
from ..runtime.log import get_logger
from .contract import AuthoringError

log = get_logger("authoring.llm")

ChatFn = Callable[[str], str]

#: 单次 prompt 上限（与 Platform ``MAX_AI_PROMPT_CHARS`` 对齐），本地先拦以省一次往返
MAX_PROMPT_CHARS = 60000
AI_CODEGEN_WIRE_MAJOR = "1"
#: 未接管理台又没有本机 Key 时的统一提示。环境变量名只在日志里出现，
#: 界面上给用户能执行的动作（登录 / 找管理员）。
NO_LOCAL_KEY_MESSAGE = "AI 服务尚未就绪：请登录管理台，或联系管理员开通 AI 能力。"
_LAST_PLATFORM_CAPABILITIES: dict[str, Any] = {}
_CAPABILITIES_LOCK = threading.Lock()


def validate_platform_wire_contract(payload: dict[str, Any]) -> None:
    """兼容未声明版本的旧平台；拒绝已声明但 major 不兼容的新协议。"""
    version = str(payload.get("wire_contract_version") or "").strip()
    if version and version.split(".", 1)[0] != AI_CODEGEN_WIRE_MAJOR:
        raise AuthoringError(
            "IDE 与 Platform 的 AI 编写协议不兼容："
            f"IDE={AI_CODEGEN_WIRE_MAJOR}.x，Platform={version}"
        )


def platform_llm_capabilities() -> dict[str, Any]:
    """读取平台当前模型能力；仅访问本平台，不调用厂商、不会消耗 token。

    走 ``ensure_user_session``：access token 过期会自动用 refresh_token 续期，
    否则每次 token 到期都得人工重登一遍才能开始编写。
    """
    from ..mgmt.auth_api import ensure_user_session
    from ..mgmt.client import MgmtClientError
    from ..runtime import settings

    if not settings.mc_is_logged_in():
        raise AuthoringError("请先登录管理台再读取 AI 模型能力")
    try:
        client, _ = ensure_user_session()
        try:
            out = client.ai_codegen_capabilities()
        finally:
            client.close()
    except MgmtClientError as exc:
        raise AuthoringError(f"平台 AI 能力预检失败：{exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise AuthoringError(f"平台 AI 能力预检异常：{exc}") from exc
    if not isinstance(out, dict):
        raise AuthoringError("平台 AI 能力预检返回格式异常")
    validate_platform_wire_contract(out)
    if not bool(out.get("enabled")):
        raise AuthoringError("管理台尚未开通 AI 能力，请联系管理员配置后再试。")
    with _CAPABILITIES_LOCK:
        _LAST_PLATFORM_CAPABILITIES.clear()
        _LAST_PLATFORM_CAPABILITIES.update(out)
    return dict(out)


def last_platform_llm_capabilities() -> dict[str, Any]:
    """最近一次平台预检/调用返回的能力快照（不含 Key）。"""
    with _CAPABILITIES_LOCK:
        return dict(_LAST_PLATFORM_CAPABILITIES)


def _env_str(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _explicit_provider_env() -> str:
    return (
        _env_str("AP_AI_PROVIDER") or _env_str("AUTOPILOT_AUTHORING_PROVIDER")
    ).lower()


def _profile_role_for_purpose(purpose: str | None) -> str:
    raw = (purpose or "authoring").strip().lower()
    if raw == "fast":
        return "fast"
    kind = normalize_llm_purpose(purpose)
    if kind == "locate":
        return "grounding"
    return "planner"


def _explicit_profile_for_purpose(purpose: str | None = "authoring"):
    from ..intent.model_profiles import resolve_model_profile

    prof = resolve_model_profile(_profile_role_for_purpose(purpose))
    return prof if prof.source in ("env", "json") else None


def local_api_key(model: str = "", *, purpose: str | None = None) -> str:
    """解析本机直连 LLM API Key（与生效 Provider 严格同源，禁止跨厂商混用 Key）。"""
    if not _intent_cfg.vision_local_key_allowed():
        return ""
    prof = _explicit_profile_for_purpose(purpose)
    if prof is not None and prof.api_key:
        return prof.api_key
    for key in ("AUTOPILOT_VISION_API_KEY", "AP_AI_API_KEY"):
        val = _env_str(key)
        if val:
            return val
    exp = _explicit_provider_env()
    if not model and not _env_str("AUTOPILOT_AUTHORING_PROVIDER"):
        return _intent_cfg.vision_api_key()
    prov = _intent_cfg.resolve_provider(exp, model=model)
    for key in _intent_cfg.provider_key_envs(prov):
        if val := _env_str(key):
            return val
    return _intent_cfg.custom_gateway_fallback_key(prov)


def assert_llm_ready() -> str:
    """调用前预检：platform 模式须已登录，local 模式须有本机 Key；返回生效模式。

    目的是在建会话、采页之前失败，避免拉起设备/浏览器后才发现无法调用 AI。
    """
    mode = llm_mode()
    if mode == "platform":
        from ..runtime import settings

        if not settings.mc_is_logged_in():
            raise AuthoringError("请先登录管理台，再使用 AI 辅助编写。")
        platform_llm_capabilities()
    elif not local_api_key():
        raise AuthoringError(NO_LOCAL_KEY_MESSAGE)
    return mode


def llm_mode() -> str:
    """local | platform。

    优先级：
    1. 显式 ``AUTOPILOT_AUTHORING_LLM_MODE``
    2. 企业部署锁定 Platform URL → platform
    3. 否则 local（开源/单机开发）
    """
    raw = (os.environ.get("AUTOPILOT_AUTHORING_LLM_MODE") or "").strip().lower()
    if raw in ("platform", "remote", "mgmt"):
        return "platform"
    if raw in ("local", "direct", "ide"):
        return "local"
    try:
        from ..runtime.platform_deploy import platform_url_locked

        if platform_url_locked():
            return "platform"
    except (ImportError, OSError, AttributeError, TypeError, RuntimeError):
        pass
    # 用户已经登录平台时优先使用平台持钥网关。此前「未锁 URL → local」会误报 IDE
    # 缺 Key，即使平台 DeepSeek Key 已配置；显式 local 仍可覆盖这一默认值。
    try:
        from ..runtime import settings

        if settings.mc_is_logged_in():
            return "platform"
    except (ImportError, OSError, AttributeError, TypeError, RuntimeError):
        pass
    return "local"


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        raise AuthoringError("LLM 返回为空")
    if raw.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", raw, count=1, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```\s*$", "", stripped, count=1)
        raw = stripped.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if 0 <= start < end:
        raw = raw[start : end + 1]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AuthoringError(f"LLM 返回非 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise AuthoringError("LLM JSON 根须为对象")
    return data


def normalize_llm_purpose(purpose: str | None) -> str:
    """authoring | planning | locate | nl → 规范化用途名。"""
    raw = (purpose or "authoring").strip().lower()
    if raw in ("locate", "location", "deep_think", "deep-think"):
        return "locate"
    if raw in ("planning", "plan", "nl", "nl_bootstrap", "bootstrap"):
        return "planning"
    if raw in ("authoring", "codegen", "agent", "session"):
        return "authoring"
    return "authoring"


DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"
DEFAULT_QWEN_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
ANTHROPIC_API_VERSION = "2023-06-01"


def _is_claude_5_model(model: str) -> bool:
    """Claude 5.x（如 claude-sonnet-5 / claude-opus-5-0 / claude-5-*）需省略 temperature。

    注意区分 claude-3-5-* 与 claude-sonnet-4-5（主版本为 3 / 4，次版本为 5）。
    """
    m = (model or "").strip().lower()
    return bool(re.match(r"^claude-(?:5(?:$|[-._])|[a-z]+-5(?:$|[-._]))", m))


def model_for_purpose(purpose: str | None = "authoring") -> str:
    """本机按用途选模型：ModelProfile → locate → PLANNING → 厂商专属环境变量 → 生效厂商默认模型。"""
    prof = _explicit_profile_for_purpose(purpose)
    if prof is not None and prof.model:
        return prof.model
    kind = normalize_llm_purpose(purpose)
    if kind == "locate":
        for key in ("AP_AI_LOCATE_MODEL", "AUTOPILOT_AUTHORING_LOCATE_MODEL"):
            val = _env_str(key)
            if val:
                return val
    if kind in ("locate", "planning", "authoring"):
        for key in ("AP_AI_PLANNING_MODEL", "AUTOPILOT_AUTHORING_PLANNING_MODEL"):
            val = _env_str(key)
            if val:
                return val
    if val := _env_str("AP_AI_MODEL"):
        return val
    exp = _explicit_provider_env()
    if exp == "anthropic":
        return _env_str("ANTHROPIC_MODEL") or DEFAULT_ANTHROPIC_MODEL
    if exp == "qwen":
        return _env_str("QWEN_MODEL") or _env_str("DASHSCOPE_MODEL") or "qwen-plus"
    if exp == "gemini":
        return _env_str("GEMINI_MODEL") or "gemini-2.5-flash"
    if exp == "deepseek":
        return _env_str("DEEPSEEK_MODEL") or _intent_cfg.provider_default_model("deepseek")
    if exp == "openai":
        return _env_str("OPENAI_MODEL") or _intent_cfg.provider_default_model("openai")

    for model_env in (
        "ANTHROPIC_MODEL",
        "DEEPSEEK_MODEL",
        "OPENAI_MODEL",
        "QWEN_MODEL",
        "DASHSCOPE_MODEL",
        "GEMINI_MODEL",
    ):
        if val := _env_str(model_env):
            return val
    return _intent_cfg.provider_default_model(_intent_cfg.resolve_provider(exp))


def local_model(purpose: str | None = "authoring") -> str:
    """本机直连默认模型解析（等价于 ``model_for_purpose``）。"""
    return model_for_purpose(purpose)


def local_base_url(model: str = "", *, purpose: str | None = None) -> str:
    """按显式配置 / 厂商环境变量 / 模型前缀解析本机直连 Base URL（与 local_api_key 同源）。"""
    prof = _explicit_profile_for_purpose(purpose)
    if prof is not None and prof.base_url:
        return prof.base_url.rstrip("/")
    for key in ("AUTOPILOT_VISION_BASE_URL", "AP_AI_BASE_URL"):
        if val := _env_str(key):
            return val.rstrip("/")
    prov = _intent_cfg.resolve_provider(_explicit_provider_env(), model=model)
    return _intent_cfg.provider_base_url(prov)


def _use_anthropic_messages_api(provider_hint: str, model: str, base_url: str) -> bool:
    """判定是否走原生 Anthropic Messages API（而非 OpenAI /chat/completions 兼容网关）。"""
    exp = (provider_hint or "").strip().lower()
    if exp == "anthropic":
        return True
    if exp in ("openai", "deepseek", "qwen", "gemini", "ollama", "openrouter"):
        return False
    url_low = (base_url or "").strip().lower()
    m_low = (model or "").strip().lower()
    if "api.anthropic.com" in url_low or "anthropic" in url_low:
        return True
    if m_low.startswith("claude-") and _env_str("ANTHROPIC_API_KEY"):
        # 若用户显式指向第三方 OpenAI 兼容网关（如 openrouter），不强切原生端点
        explicit_compat = _env_str("AP_AI_BASE_URL") or _env_str("OPENAI_BASE_URL")
        if not explicit_compat:
            return True
    return False


def _extract_anthropic_content_text(data: Any) -> str:
    if not isinstance(data, dict):
        raise AuthoringError("LLM 响应结构异常: Anthropic 返回非对象")
    blocks = data.get("content")
    if not isinstance(blocks, list):
        raise AuthoringError("LLM 响应结构异常: Anthropic 缺少 content 数组")
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, dict):
            btype = str(block.get("type") or "text").strip().lower()
            if btype == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        elif isinstance(block, str):
            parts.append(block)
    return "".join(parts)


def chat_local(prompt: str, *, purpose: str = "authoring") -> str:
    """直连本机配置的厂商 API（Anthropic 原生 Messages API 或 OpenAI 兼容 Chat Completions）。"""
    prof = _explicit_profile_for_purpose(purpose)
    exp_provider = (prof.provider if prof is not None and prof.provider else _explicit_provider_env())
    model = model_for_purpose(purpose)
    key = local_api_key(model, purpose=purpose)
    if not key:
        log.warning(
            "本机未配置 AI Key（AP_AI_API_KEY / ANTHROPIC_API_KEY / AUTOPILOT_VISION_API_KEY），"
            "且未登录管理台"
        )
        raise AuthoringError(NO_LOCAL_KEY_MESSAGE)
    import httpx

    from ..intent.provider_profile import (
        apply_max_output_tokens,
        apply_reasoning_to_body,
        detect_provider,
        should_omit_temperature,
    )
    from ..intent.config import vision_reasoning_effort, vision_temperature

    base = local_base_url(model, purpose=purpose)
    provider = detect_provider(exp_provider, model, base)
    raw_max_tokens = (
        os.environ.get("AP_AI_CODEGEN_MAX_TOKENS")
        or os.environ.get("AP_AI_MAX_TOKENS")
        or "4096"
    )
    try:
        max_tokens = max(512, min(8192, int(raw_max_tokens)))
    except ValueError:
        max_tokens = 4096

    system_prompt = "你只输出合法 JSON，不要 Markdown。"
    if _use_anthropic_messages_api(exp_provider, model, base):
        clean_base = base.rstrip("/")
        url = (
            f"{clean_base}/messages"
            if clean_base.endswith("/v1")
            else f"{clean_base}/v1/messages"
        )
        anth_body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": prompt}],
        }
        if not _is_claude_5_model(model) and not should_omit_temperature(
            "anthropic", model
        ):
            anth_body["temperature"] = vision_temperature()
        headers = {
            "x-api-key": key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(timeout=_intent_cfg.vision_timeout_sec()) as client:
                resp = client.post(url, headers=headers, json=anth_body)
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPError as exc:
            raise AuthoringError(f"LLM 请求失败：{exc}") from exc
        return _extract_anthropic_content_text(data)

    url = f"{base.rstrip('/')}/chat/completions"
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
    }
    apply_max_output_tokens(body, model, max_tokens)
    apply_reasoning_to_body(
        body,
        provider=provider,
        model=model,
        effort=vision_reasoning_effort(),
        base_url=base,
    )
    thinking_on = body.get("thinking") == {"type": "enabled"}
    if not should_omit_temperature(provider, model, thinking_enabled=bool(thinking_on)):
        body["temperature"] = vision_temperature()

    try:
        with httpx.Client(timeout=_intent_cfg.vision_timeout_sec()) as client:
            resp = client.post(
                url,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise AuthoringError(f"LLM 请求失败：{exc}") from exc
    try:
        return str(data["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError) as exc:
        raise AuthoringError(f"LLM 响应结构异常: {exc}") from exc


def _current_project_id() -> str:
    """当前登录项目号（用于平台侧分账）；取不到时返回空串。"""
    from ..runtime import settings

    try:
        return str(settings.mc_project_id() or "").strip()
    except (AttributeError, TypeError, RuntimeError):
        return ""


def chat_platform(prompt: str, *, purpose: str = "authoring") -> str:
    """经 Platform ``POST /ops/ai/codegen``（需已登录；Key 仅服务端）。

    ``project_id`` 可空：平台走 ``__authoring__`` 合成计费桶，不要求已绑项目。
    """
    from ..mgmt.auth_api import ensure_user_session
    from ..mgmt.client import MgmtClientError
    from ..runtime import settings

    if not settings.mc_is_logged_in():
        raise AuthoringError("请先登录管理台，再使用 AI 辅助编写。")
    project_id = _current_project_id()
    purpose_norm = normalize_llm_purpose(purpose)
    try:
        # 多回合编写可能跨过 access token 有效期：这里统一走会话续期，
        # 避免编写到一半因 401 中断，已跑过的真机步骤白扔
        client, _ = ensure_user_session()
        try:
            out = client.ai_codegen(
                prompt, purpose=purpose_norm, project_id=project_id
            )
        finally:
            client.close()
    except MgmtClientError as exc:
        raise AuthoringError(f"AI 服务暂时不可用：{exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise AuthoringError(f"AI 服务调用失败：{exc}") from exc
    if not isinstance(out, dict):
        raise AuthoringError("AI 服务返回格式异常")
    validate_platform_wire_contract(out)
    capabilities = out.get("capabilities")
    if isinstance(capabilities, dict):
        validate_platform_wire_contract(capabilities)
        with _CAPABILITIES_LOCK:
            _LAST_PLATFORM_CAPABILITIES.clear()
            _LAST_PLATFORM_CAPABILITIES.update(capabilities)
    content = out.get("content") or out.get("text") or ""
    if not content and isinstance(out.get("steps"), list):
        return json.dumps(out, ensure_ascii=False)
    if not content:
        raise AuthoringError("AI 服务未返回内容")
    return str(content)


def complete_json(
    prompt: str,
    *,
    chat: ChatFn | None = None,
    purpose: str = "authoring",
) -> dict[str, Any]:
    if len(prompt or "") > MAX_PROMPT_CHARS:
        log.warning("prompt 过长：%d > %d 字符", len(prompt), MAX_PROMPT_CHARS)
        raise AuthoringError("当前页面内容过多，AI 无法一次处理：请把需求拆成更小的步骤")
    if chat is not None:
        text = chat(prompt)
    elif llm_mode() == "platform":
        text = chat_platform(prompt, purpose=purpose)
    else:
        text = chat_local(prompt, purpose=purpose)
    return _extract_json_object(text)


def complete_structured_json(
    prompt: str,
    schema_name: str,
    schema: dict[str, Any],
    *,
    purpose: str = "authoring",
    chat_fn: ChatFn | None = None,
) -> dict[str, Any]:
    """使用原生结构化输出（OpenAI json_schema / Anthropic forced tool_use）获取 JSON。

    若传入自定义 ``chat_fn``、走 Platform 网关，或本机网关拒绝 ``response_format`` / ``tools``，
    自动无缝降级回 ``complete_json``。
    """
    if len(prompt or "") > MAX_PROMPT_CHARS:
        log.warning("prompt 过长：%d > %d 字符", len(prompt), MAX_PROMPT_CHARS)
        raise AuthoringError("当前页面内容过多，AI 无法一次处理：请把需求拆成更小的步骤")
    if chat_fn is not None or llm_mode() == "platform":
        return complete_json(prompt, chat=chat_fn, purpose=purpose)

    prof = _explicit_profile_for_purpose(purpose)
    exp_provider = (prof.provider if prof is not None and prof.provider else _explicit_provider_env())
    model = model_for_purpose(purpose)
    key = local_api_key(model, purpose=purpose)
    if not key:
        log.warning(
            "本机未配置 AI Key（AP_AI_API_KEY / ANTHROPIC_API_KEY / AUTOPILOT_VISION_API_KEY），"
            "且未登录管理台"
        )
        raise AuthoringError(NO_LOCAL_KEY_MESSAGE)

    import httpx

    from ..intent.config import vision_reasoning_effort, vision_temperature
    from ..intent.provider_profile import (
        apply_max_output_tokens,
        apply_reasoning_to_body,
        detect_provider,
        should_omit_temperature,
    )
    from ..intent.structured_llm import (
        build_anthropic_tool_payload,
        build_openai_json_schema_format,
        extract_structured_response,
        is_structured_unsupported_error,
    )

    base = local_base_url(model, purpose=purpose)
    provider = detect_provider(exp_provider, model, base)
    raw_max_tokens = (
        os.environ.get("AP_AI_CODEGEN_MAX_TOKENS")
        or os.environ.get("AP_AI_MAX_TOKENS")
        or "4096"
    )
    try:
        max_tokens = max(512, min(8192, int(raw_max_tokens)))
    except ValueError:
        max_tokens = 4096

    system_prompt = "你只输出合法 JSON，不要 Markdown。"
    use_anthropic = _use_anthropic_messages_api(exp_provider, model, base)
    if use_anthropic:
        clean_base = base.rstrip("/")
        url = (
            f"{clean_base}/messages"
            if clean_base.endswith("/v1")
            else f"{clean_base}/v1/messages"
        )
        tool_payload = build_anthropic_tool_payload(
            [
                {
                    "name": schema_name,
                    "description": f"Return structured JSON for {schema_name}",
                    "parameters": schema,
                }
            ],
            forced_tool=schema_name,
        )
        req_body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system_prompt,
            "messages": [{"role": "user", "content": prompt}],
            **tool_payload,
        }
        if not _is_claude_5_model(model) and not should_omit_temperature(
            "anthropic", model
        ):
            req_body["temperature"] = vision_temperature()
        headers = {
            "x-api-key": key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "Content-Type": "application/json",
        }
    else:
        url = f"{base.rstrip('/')}/chat/completions"
        req_body = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            "response_format": build_openai_json_schema_format(
                schema_name, schema, strict=True
            ),
        }
        apply_max_output_tokens(req_body, model, max_tokens)
        apply_reasoning_to_body(
            req_body,
            provider=provider,
            model=model,
            effort=vision_reasoning_effort(),
            base_url=base,
        )
        thinking_on = req_body.get("thinking") == {"type": "enabled"}
        if not should_omit_temperature(provider, model, thinking_enabled=bool(thinking_on)):
            req_body["temperature"] = vision_temperature()
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }

    try:
        with httpx.Client(timeout=_intent_cfg.vision_timeout_sec()) as client:
            resp = client.post(url, headers=headers, json=req_body)
            if resp.status_code >= 400:
                if is_structured_unsupported_error(resp.status_code, resp.text or ""):
                    log.warning(
                        "structured output unsupported (HTTP %s); falling back to complete_json",
                        resp.status_code,
                    )
                    return complete_json(prompt, purpose=purpose)
                resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise AuthoringError(f"LLM 请求失败：{exc}") from exc

    extracted = extract_structured_response(
        data, provider="anthropic" if use_anthropic else "openai"
    )
    if isinstance(extracted, dict):
        return extracted
    return complete_json(prompt, purpose=purpose)
