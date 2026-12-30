"""AI 用例一键精修器（纯无头，零 PyQt6 依赖）。

两阶段精修：
1. 确定性预精修（零 LLM 依赖，始终执行）：合并冗余等待与连续相同截屏、
   提取敏感凭据与重复字面量、补全中文步骤说明、补插 HTTP 200 断言与告警。
2. 可选 LLM 增强精修（``use_llm=True``）：仅发送脱敏/参数化后的步骤，
   按 ``REGISTRY`` 严格校验关键字，异常时平滑回退到确定性结果。
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable

from ..model.testcase import ParamValue, Step, TestCase
from .contract import AuthoringError, is_authoring_blocked_keyword
from .llm_client import complete_json, complete_structured_json
from .secrets import classify_secret_texts, extract_nl_secret_values

ChatFn = Callable[[str], str]

_SLEEP_KEYWORDS = frozenset({"sleep", "web_common_sleep", "common_sleep", "mobile_sleep"})
_SNAPSHOT_KEYWORDS = frozenset({
    "web_browser_snapshot", "mobile_app_snapshot", "mobile_screenshot",
    "web_screenshot", "screenshot", "snapshot",
})
_HTTP_REQUEST_KEYWORDS = frozenset({
    "http_get", "http_post", "http_put", "http_patch",
    "http_delete", "http_head", "http_options", "http_request",
})
_MUTATING_HINTS = (
    "click", "submit", "login", "save", "confirm", "pay",
    "delete", "remove", "input", "post", "put", "patch",
)
_GENERIC_COMMENTS = frozenset({"", "step", "步骤", "操作", "todo", "待补充"})

_SECRET_PARAM_RE = re.compile(
    r"(?:^|_)(?:pass(?:word|wd)?|pwd|secret|token|api_?key|access_?key|"
    r"authorization|auth_?token|cookie|otp|pin|auth_?code|verify_?code)(?:$|_)",
    re.IGNORECASE,
)
_SECRET_CONTEXT_RE = re.compile(
    r"密码|口令|密钥|验证码|password|passwd|secret|token|api[_-]?key|authorization|bearer",
    re.IGNORECASE,
)
_BEARER_VALUE_RE = re.compile(r"^(Bearer\s+)([A-Za-z0-9._~+/=-]{6,})$", re.IGNORECASE)
_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_URL_ORIGIN_RE = re.compile(r"^(https?://[A-Za-z0-9.-]+(?::\d+)?)(/.*)?$", re.IGNORECASE)

_URL_PARAM_KEYS = frozenset({"url", "base_url", "endpoint", "uri", "href", "target_url"})
_VALUE_PARAM_KEYS = frozenset({
    "text", "value", "input", "content", "data", "body", "val",
    "query", "keyword", "username", "account", "user", "header", "headers",
})
_LOCATOR_PARAM_KEYS = frozenset({"locator", "element", "target", "selector", "xpath", "id", "name"})
_MAX_COMBINED_SLEEP_MS = 10_000

_FALLBACK_ZH_NAMES: dict[str, str] = {
    "sleep": "等待", "web_common_sleep": "等待时间", "web_browser_open": "打开页面",
    "web_element_click": "点击元素", "web_element_text_input": "输入文本",
    "web_browser_snapshot": "浏览器截屏", "mobile_app_start": "启动应用",
    "mobile_element_click": "点击控件", "mobile_element_text_input": "输入文本",
    "mobile_app_snapshot": "移动端截屏", "http_get": "发送 GET 请求",
    "http_post": "发送 POST 请求", "http_put": "发送 PUT 请求",
    "http_patch": "发送 PATCH 请求", "http_delete": "发送 DELETE 请求",
    "http_assert_status": "断言HTTP状态码", "http_assert_body_contains": "断言响应体包含",
    "set_var": "设置变量", "verify_equals": "校验相等", "verify_contains": "校验包含",
}

_LLM_REFINE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "keyword_id": {"type": "string"},
                    "params": {"type": "object", "additionalProperties": {"type": "string"}},
                    "comment": {"type": "string"},
                },
                "required": ["keyword_id", "params", "comment"],
                "additionalProperties": False,
            },
        },
        "extracted_vars": {"type": "object", "additionalProperties": {"type": "string"}},
        "notes": {"type": "string"},
    },
    "required": ["steps", "extracted_vars", "notes"],
    "additionalProperties": False,
}


@dataclass
class RefineChange:
    """单条精修变更记录。"""

    kind: str
    step_index: int
    summary: str
    detail: str = ""


@dataclass
class RefineResult:
    """用例精修结果。"""

    refined_steps: list[dict[str, Any]]
    extracted_vars: dict[str, str] = field(default_factory=dict)
    secret_vars: set[str] = field(default_factory=set)
    changes: list[RefineChange] = field(default_factory=list)
    used_llm: bool = False
    warnings: list[str] = field(default_factory=list)
    original_count: int = 0
    refined_count: int = 0


def _ensure_registry() -> dict[str, Any]:
    """懒加载关键字注册表，确保内置关键字已注册。"""
    import autopilot.keywords  # noqa: F401
    from ..keywords.registry import REGISTRY

    return REGISTRY


def _mask_secret_display(value: str) -> str:
    s = str(value or "")
    if len(s) <= 4:
        return "***"
    return f"{s[0]}***{s[-1]}" if len(s) <= 8 else f"{s[:2]}***{s[-2:]}"


def _is_already_parameterized(value: str) -> bool:
    s = (value or "").strip()
    return (
        not s
        or "${" in s
        or s.upper().startswith(("COLUMN(", "DATATABLE("))
        or s.startswith(("map::", "picture::"))
    )


def _normalize_step_dict(raw: dict[str, Any]) -> dict[str, Any]:
    kid = str(raw.get("keyword_id") or raw.get("step") or "").strip()
    params_in = raw.get("params")
    params = (
        {str(k): ("" if v is None else str(v)) for k, v in params_in.items()}
        if isinstance(params_in, dict)
        else {}
    )
    out: dict[str, Any] = {
        "keyword_id": kid,
        "params": params,
        "comment": str(raw.get("comment") or "").strip(),
    }
    if raw.get("remark"):
        out["remark"] = str(raw["remark"])
    if "is_run" in raw:
        out["is_run"] = bool(raw["is_run"])
    if isinstance(raw.get("children"), list):
        out["children"] = copy.deepcopy(raw["children"])
    return out


def _is_sleep_step(step: dict[str, Any]) -> bool:
    return step.get("keyword_id", "").lower() in _SLEEP_KEYWORDS


def _parse_sleep_ms(step: dict[str, Any]) -> tuple[float | None, str, bool]:
    """返回 ``(毫秒值或 None, 参数键, 是否毫秒单位)``。"""
    params = step.get("params") or {}
    groups = (
        (("millis", "ms", "milliseconds"), 1.0, True),
        (("seconds", "sec", "time", "duration", "wait"), 1000.0, False),
    )
    for keys, scale, is_ms in groups:
        for key in keys:
            if key in params:
                raw = str(params[key]).strip()
                if not raw:
                    return 0.0, key, is_ms
                if "${" in raw:
                    return None, key, is_ms
                try:
                    return float(raw) * scale, key, is_ms
                except ValueError:
                    return None, key, is_ms
    default_key = "millis" if step.get("keyword_id") == "web_common_sleep" else "seconds"
    return 0.0, default_key, default_key == "millis"


def _format_sleep_value(ms: float, *, is_millis: bool) -> str:
    if is_millis:
        return str(int(round(ms)))
    sec = ms / 1000.0
    return str(int(round(sec))) if abs(sec - round(sec)) < 1e-6 else f"{sec:.2f}".rstrip("0").rstrip(".")


def _is_snapshot_step(step: dict[str, Any]) -> bool:
    kid = step.get("keyword_id", "").lower()
    return kid in _SNAPSHOT_KEYWORDS or kid.endswith(("_snapshot", "_screenshot"))


def _is_assertion_keyword(keyword_id: str) -> bool:
    kid = (keyword_id or "").lower()
    return (
        kid.startswith(("verify_", "assert_", "http_assert_", "json_assert_"))
        or "_verify_" in kid
        or "_assert_" in kid
        or kid.endswith("_verify")
    )


def _collapse_redundant_steps(
    steps: list[dict[str, Any]],
    changes: list[RefineChange],
) -> list[dict[str, Any]]:
    """合并连续等待、移除 0 等待、去重连续相同截屏。"""
    out: list[dict[str, Any]] = []
    i, n = 0, len(steps)
    while i < n:
        cur = steps[i]
        if _is_sleep_step(cur):
            ms, param_key, is_millis = _parse_sleep_ms(cur)
            if ms is not None and ms <= 0:
                changes.append(RefineChange(
                    "remove_sleep", i, f"移除第 {i + 1} 步无效/0 时长等待（{cur['keyword_id']}）",
                ))
                i += 1
                continue
            if ms is not None:
                run_ms = [ms]
                j = i + 1
                while j < n and _is_sleep_step(steps[j]):
                    nxt_ms, _, _ = _parse_sleep_ms(steps[j])
                    if nxt_ms is None:
                        break
                    if nxt_ms > 0:
                        run_ms.append(nxt_ms)
                    j += 1
                if j > i + 1:
                    combined = min(sum(run_ms), max(max(run_ms), _MAX_COMBINED_SLEEP_MS))
                    merged = copy.deepcopy(cur)
                    merged["params"][param_key] = _format_sleep_value(combined, is_millis=is_millis)
                    out.append(merged)
                    changes.append(RefineChange(
                        "collapse_sleep", i,
                        f"合并第 {i + 1}–{j} 步连续等待（{j - i} 步 → 1 步，{int(round(combined))}ms）",
                    ))
                    i = j
                    continue
            out.append(cur)
            i += 1
            continue

        if (
            _is_snapshot_step(cur)
            and out
            and _is_snapshot_step(out[-1])
            and out[-1].get("keyword_id") == cur.get("keyword_id")
            and (out[-1].get("params") or {}) == (cur.get("params") or {})
        ):
            changes.append(RefineChange(
                "dedupe_snapshot", i, f"去除第 {i + 1} 步重复截屏（{cur['keyword_id']}）",
            ))
            i += 1
            continue

        out.append(cur)
        i += 1
    return out


def _suggest_secret_var_name(param_key: str, context: str, raw_val: str) -> str:
    combined = f"{param_key} {context}".lower()
    if any(k in combined for k in ("password", "passwd", "pwd", "密码", "口令")):
        return "password"
    if any(k in combined for k in ("api_key", "apikey", "密钥")) or raw_val.startswith("sk-"):
        return "api_key"
    if any(k in combined for k in ("authorization", "bearer", "token")):
        return "auth_token"
    if "cookie" in combined:
        return "auth_cookie"
    if any(k in combined for k in ("otp", "验证码")):
        return "verify_code"
    return "secret_value"


def _alloc_var_name(
    base: str,
    raw_val: str,
    extracted_vars: dict[str, str],
    val_to_var: dict[str, str],
) -> str:
    if raw_val in val_to_var:
        return val_to_var[raw_val]
    candidate = re.sub(r"[^A-Za-z0-9_]+", "_", base).strip("_").lower() or "var"
    name = candidate
    idx = 2
    while name in extracted_vars:
        name = f"{candidate}_{idx}"
        idx += 1
    extracted_vars[name] = raw_val
    val_to_var[raw_val] = name
    return name


def _extract_variables(
    steps: list[dict[str, Any]],
    *,
    natural_language: str,
    changes: list[RefineChange],
) -> tuple[dict[str, str], set[str]]:
    """提取硬编码敏感值、手机号、邮箱、重复 Base URL 及重复字面量。"""
    extracted_vars: dict[str, str] = {}
    val_to_var: dict[str, str] = {}
    secret_vars: set[str] = set()
    nl_secrets = set(extract_nl_secret_values(natural_language or ""))

    origin_counts: Counter[str] = Counter()
    literal_counts: Counter[str] = Counter()
    for step in steps:
        kid = step.get("keyword_id", "")
        for k, v in (step.get("params") or {}).items():
            val = (v or "").strip()
            if _is_already_parameterized(val):
                continue
            k_low = k.lower()
            m_url = _URL_ORIGIN_RE.match(val)
            if m_url and (k_low in _URL_PARAM_KEYS or kid.startswith(("http_", "web_browser_"))):
                origin_counts[m_url.group(1)] += 1
            elif k_low in _VALUE_PARAM_KEYS and len(val) >= 4:
                literal_counts[val] += 1

    for idx, step in enumerate(steps):
        params = step.get("params") or {}
        ctx_parts = [step.get("comment", ""), step.get("remark", "")] + [
            str(params[lk]) for lk in _LOCATOR_PARAM_KEYS if params.get(lk)
        ]
        step_ctx = " ".join(p for p in ctx_parts if p)

        for k, v in list(params.items()):
            val = (v or "").strip()
            k_low = k.lower()
            if _is_already_parameterized(val) or k_low in _LOCATOR_PARAM_KEYS:
                continue

            m_bearer = _BEARER_VALUE_RE.match(val)
            if m_bearer:
                prefix, raw_tok = m_bearer.group(1), m_bearer.group(2)
                var_name = _alloc_var_name("auth_token", raw_tok, extracted_vars, val_to_var)
                secret_vars.add(var_name)
                params[k] = f"{prefix}${{{var_name}}}"
                changes.append(RefineChange(
                    "extract_secret", idx, f"提取敏感凭据为 ${{{var_name}}}",
                    f"参数 {k}: {prefix}{_mask_secret_display(raw_tok)} → {prefix}${{{var_name}}}",
                ))
                continue

            is_secret = (
                bool(_SECRET_PARAM_RE.search(k_low))
                or (k_low in _VALUE_PARAM_KEYS and bool(_SECRET_CONTEXT_RE.search(step_ctx)))
                or val in nl_secrets
                or bool(extract_nl_secret_values(f"{k}: {val}"))
                or bool(classify_secret_texts(f"{natural_language}\n{step_ctx}", [val]))
            )
            if is_secret:
                base = _suggest_secret_var_name(k_low, step_ctx, val)
                var_name = _alloc_var_name(base, val, extracted_vars, val_to_var)
                secret_vars.add(var_name)
                params[k] = f"${{{var_name}}}"
                changes.append(RefineChange(
                    "extract_secret", idx, f"提取敏感凭据为 ${{{var_name}}}",
                    f"参数 {k}: {_mask_secret_display(val)} → ${{{var_name}}}",
                ))
                continue

            if _PHONE_RE.match(val):
                var_name = _alloc_var_name("phone", val, extracted_vars, val_to_var)
                params[k] = f"${{{var_name}}}"
                changes.append(RefineChange(
                    "extract_var", idx, f"提取手机号为 ${{{var_name}}}",
                    f"参数 {k}: {val} → ${{{var_name}}}",
                ))
                continue

            if _EMAIL_RE.match(val):
                var_name = _alloc_var_name("email", val, extracted_vars, val_to_var)
                params[k] = f"${{{var_name}}}"
                changes.append(RefineChange(
                    "extract_var", idx, f"提取邮箱为 ${{{var_name}}}",
                    f"参数 {k}: {val} → ${{{var_name}}}",
                ))
                continue

            m_url = _URL_ORIGIN_RE.match(val)
            if m_url and origin_counts.get(m_url.group(1), 0) >= 2:
                origin, rest = m_url.group(1), m_url.group(2) or ""
                var_name = _alloc_var_name("base_url", origin, extracted_vars, val_to_var)
                params[k] = f"${{{var_name}}}{rest}"
                changes.append(RefineChange(
                    "extract_var", idx, f"提取公共 Base URL 为 ${{{var_name}}}",
                    f"参数 {k}: {origin} → ${{{var_name}}}",
                ))
                continue

            if k_low in _VALUE_PARAM_KEYS and literal_counts.get(val, 0) >= 2:
                base = k_low if k_low not in ("text", "value", "input", "val") else "input_text"
                var_name = _alloc_var_name(base, val, extracted_vars, val_to_var)
                params[k] = f"${{{var_name}}}"
                changes.append(RefineChange(
                    "extract_var", idx, f"提取重复输入为 ${{{var_name}}}",
                    f"参数 {k}: {val} → ${{{var_name}}}",
                ))

    return extracted_vars, secret_vars


def _describe_step(step: dict[str, Any], registry: dict[str, Any]) -> str:
    kid = step.get("keyword_id", "")
    params = step.get("params") or {}
    kd = registry.get(kid)
    base_name = (getattr(kd, "name", "") if kd is not None else "") or _FALLBACK_ZH_NAMES.get(kid) or kid
    for key in ("url", "locator", "element", "target", "expected", "text", "value", "millis", "seconds"):
        v = str(params.get(key) or "").strip()
        if v:
            detail_val = v[:32] + ("…" if len(v) > 32 else "")
            if kid in _SLEEP_KEYWORDS and "millis" in params:
                return f"{base_name} {detail_val}ms"
            return f"{base_name}「{detail_val}」"
    return base_name


def _fill_missing_comments(
    steps: list[dict[str, Any]],
    registry: dict[str, Any],
    changes: list[RefineChange],
) -> None:
    for idx, step in enumerate(steps):
        cur_comment = str(step.get("comment") or "").strip()
        kid = str(step.get("keyword_id") or "").strip()
        if cur_comment.lower() in _GENERIC_COMMENTS or cur_comment.lower() == kid.lower():
            generated = _describe_step(step, registry)
            if generated and generated != cur_comment:
                step["comment"] = generated
                changes.append(RefineChange("fill_comment", idx, f"补全第 {idx + 1} 步说明：{generated}"))


def _ensure_assertions(
    steps: list[dict[str, Any]],
    changes: list[RefineChange],
    warnings: list[str],
) -> list[dict[str, Any]]:
    """为缺少状态码断言的 HTTP 请求自动补插 http_assert_status，并检查写操作断言覆盖。"""
    out: list[dict[str, Any]] = []
    n = len(steps)
    for i, step in enumerate(steps):
        out.append(step)
        kid = str(step.get("keyword_id") or "").lower()
        if kid in _HTTP_REQUEST_KEYWORDS:
            has_status_assert = False
            for j in range(i + 1, n):
                nxt_kid = str(steps[j].get("keyword_id") or "").lower()
                if nxt_kid in _HTTP_REQUEST_KEYWORDS:
                    break
                if nxt_kid == "http_assert_status":
                    has_status_assert = True
                    break
            if not has_status_assert:
                out.append({
                    "keyword_id": "http_assert_status",
                    "params": {"expected": "200"},
                    "comment": "断言HTTP状态码 200",
                })
                changes.append(RefineChange(
                    "insert_assertion", len(out) - 1,
                    f"为 {kid} 自动补全 HTTP 200 状态码断言",
                    "插入 http_assert_status(expected=200)",
                ))

    has_any_assert = any(_is_assertion_keyword(str(s.get("keyword_id") or "")) for s in out)
    has_mutating = any(
        any(hint in str(s.get("keyword_id") or "").lower() for hint in _MUTATING_HINTS)
        for s in out
    )
    if has_mutating and not has_any_assert:
        warnings.append(
            "当前用例包含交互/写操作但缺少校验或断言步骤，建议补充 verify_* / assert_* / http_assert_* 步骤。"
        )
    return out


def _build_llm_refine_prompt(
    steps: list[dict[str, Any]],
    *,
    platform: str,
    natural_language: str,
    extracted_var_names: list[str],
    registry: dict[str, Any],
) -> str:
    used_kids = {str(s.get("keyword_id") or "") for s in steps if s.get("keyword_id")}
    common_kids = (
        "web_common_sleep", "set_var", "verify_equals", "verify_contains",
        "http_assert_status", "http_assert_body_contains",
        "web_verify_element_visible", "web_verify_element_text",
        "mobile_verify_element_visible", "mobile_verify_element_text",
    )
    sample_kids = sorted(used_kids | {k for k in common_kids if k in registry})
    payload = {
        "platform": platform or "auto",
        "goal": natural_language or "",
        "existing_vars": extracted_var_names,
        "steps": steps,
    }
    return (
        "你是 AutoPilot 测试用例精修助手。请在不改变业务意图的前提下，精简冗余步骤、"
        "优化中文步骤说明、保留已有 ${var} 占位符并可补充合理断言。\n"
        f"可用关键字示例（必须使用已注册 keyword_id）：{', '.join(sample_kids)}\n"
        "请只输出合法 JSON 对象：{\"steps\": [{\"keyword_id\": \"...\", \"params\": {}, \"comment\": \"...\"}], "
        "\"extracted_vars\": {}, \"notes\": \"...\"}\n"
        "输入用例：\n" + json.dumps(payload, ensure_ascii=False)
    )


def _apply_llm_enhancement(
    base_steps: list[dict[str, Any]],
    extracted_vars: dict[str, str],
    secret_vars: set[str],
    *,
    platform: str,
    natural_language: str,
    chat_fn: ChatFn | None,
    registry: dict[str, Any],
    changes: list[RefineChange],
    warnings: list[str],
) -> tuple[list[dict[str, Any]], dict[str, str], bool]:
    prompt = _build_llm_refine_prompt(
        base_steps,
        platform=platform,
        natural_language=natural_language,
        extracted_var_names=sorted(extracted_vars.keys()),
        registry=registry,
    )
    llm_errs = (AuthoringError, RuntimeError, ValueError, TypeError, OSError, KeyError, TimeoutError)
    try:
        if chat_fn is None:
            try:
                data = complete_structured_json(
                    prompt, "case_refine", _LLM_REFINE_SCHEMA, purpose="authoring",
                )
            except llm_errs:
                data = complete_json(prompt, purpose="authoring")
        else:
            data = complete_json(prompt, chat=chat_fn, purpose="authoring")
    except llm_errs as exc:
        warnings.append(f"LLM 精修不可用，已回退到规则精修：{exc}")
        return base_steps, extracted_vars, False

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        warnings.append("LLM 未返回有效 steps，已回退到规则精修。")
        return base_steps, extracted_vars, False

    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            warnings.append(f"LLM 返回第 {idx + 1} 步非对象，已跳过。")
            continue
        norm = _normalize_step_dict(item)
        kid = norm["keyword_id"]
        if not kid or is_authoring_blocked_keyword(kid) or kid not in registry:
            warnings.append(f"LLM 返回非法或未注册关键字已拒绝：{kid or '(空)'}")
            continue
        for var_name in secret_vars:
            raw_secret = extracted_vars.get(var_name, "")
            if not raw_secret:
                continue
            for pk, pv in list(norm["params"].items()):
                if raw_secret in pv:
                    norm["params"][pk] = pv.replace(raw_secret, f"${{{var_name}}}")
            if raw_secret in norm.get("comment", ""):
                norm["comment"] = norm["comment"].replace(raw_secret, f"${{{var_name}}}")
        validated.append(norm)

    if not validated:
        warnings.append("LLM 返回步骤经关键字白名单校验后为空，已回退到规则精修。")
        return base_steps, extracted_vars, False

    merged_vars = dict(extracted_vars)
    llm_vars = data.get("extracted_vars")
    if isinstance(llm_vars, dict):
        for k, v in llm_vars.items():
            key = str(k or "").strip()
            if key and key not in secret_vars and key not in merged_vars and v is not None:
                merged_vars[key] = str(v)

    notes = str(data.get("notes") or "").strip()
    changes.append(RefineChange(
        "llm_refine", -1,
        "AI 增强精修完成" if notes else f"AI 增强精修完成（{len(base_steps)} → {len(validated)} 步）",
        notes,
    ))
    return validated, merged_vars, True


def refine_case_steps(
    steps: list[dict[str, Any]],
    *,
    platform: str = "",
    natural_language: str = "",
    use_llm: bool = False,
    chat_fn: ChatFn | None = None,
) -> RefineResult:
    """对步骤字典列表执行确定性预精修与可选 LLM 增强精修（不修改入参）。"""
    registry = _ensure_registry()
    normalized = [_normalize_step_dict(s) for s in (steps or []) if isinstance(s, dict)]
    original_count = len(normalized)
    changes: list[RefineChange] = []
    warnings: list[str] = []

    working = _collapse_redundant_steps(normalized, changes)
    extracted_vars, secret_vars = _extract_variables(
        working, natural_language=natural_language, changes=changes,
    )
    _fill_missing_comments(working, registry, changes)
    working = _ensure_assertions(working, changes, warnings)

    used_llm = False
    if use_llm:
        working, extracted_vars, used_llm = _apply_llm_enhancement(
            working, extracted_vars, secret_vars,
            platform=platform, natural_language=natural_language,
            chat_fn=chat_fn, registry=registry, changes=changes, warnings=warnings,
        )

    return RefineResult(
        refined_steps=working,
        extracted_vars=extracted_vars,
        secret_vars=secret_vars,
        changes=changes,
        used_llm=used_llm,
        warnings=warnings,
        original_count=original_count,
        refined_count=len(working),
    )


def _step_model_to_dict(step: Step) -> dict[str, Any]:
    return {
        "keyword_id": step.keyword_id, "params": {p.param_id: p.value for p in step.params},
        "comment": step.comment, "remark": step.remark, "is_run": step.is_run,
    }


def _dict_to_step_model(d: dict[str, Any]) -> Step:
    params = [
        ParamValue(param_id=str(k), value="" if v is None else str(v))
        for k, v in (d.get("params") or {}).items()
    ]
    return Step(
        keyword_id=str(d.get("keyword_id") or d.get("step") or ""),
        comment=str(d.get("comment") or ""), remark=str(d.get("remark") or ""),
        is_run=bool(d.get("is_run", True)), params=params,
    )


def _is_secret_var_name(name: str) -> bool:
    return bool(_SECRET_PARAM_RE.search(name or ""))


def _refine_case_node_segments(
    nodes: list[Any],
    *,
    platform: str,
    natural_language: str,
    use_llm: bool,
    chat_fn: ChatFn | None,
) -> tuple[list[Any], RefineResult]:
    """按非简单控制流节点切分，对每段连续简单 Step 分别精修并保序重组。"""
    segments: list[tuple[str, Any]] = []
    cur_simple: list[dict[str, Any]] = []
    for node in nodes:
        if isinstance(node, Step) and not node.children:
            cur_simple.append(_step_model_to_dict(node))
        else:
            if cur_simple:
                segments.append(("simple", cur_simple))
                cur_simple = []
            segments.append(("other", node))
    if cur_simple:
        segments.append(("simple", cur_simple))

    simple_segments = [seg for kind, seg in segments if kind == "simple"]
    if not simple_segments:
        return list(nodes), RefineResult(refined_steps=[])

    if len(simple_segments) == 1 and len(segments) == 1:
        res = refine_case_steps(
            simple_segments[0],
            platform=platform,
            natural_language=natural_language,
            use_llm=use_llm,
            chat_fn=chat_fn,
        )
        return [_dict_to_step_model(d) for d in res.refined_steps], res

    new_steps: list[Any] = []
    all_refined_dicts: list[dict[str, Any]] = []
    merged_vars: dict[str, str] = {}
    merged_secrets: set[str] = set()
    merged_changes: list[RefineChange] = []
    merged_warnings: list[str] = []
    seen_warnings: set[str] = set()
    used_llm = False
    orig_total = 0
    step_offset = 0

    for kind, payload in segments:
        if kind != "simple":
            new_steps.append(payload)
            step_offset += 1
            continue
        seg_res = refine_case_steps(
            payload,
            platform=platform,
            natural_language=natural_language,
            use_llm=use_llm,
            chat_fn=chat_fn,
        )
        orig_total += seg_res.original_count
        used_llm = used_llm or seg_res.used_llm
        rename_map: dict[str, str] = {}
        for k, v in seg_res.extracted_vars.items():
            target_k = k
            if target_k in merged_vars and merged_vars[target_k] != v:
                idx = 2
                while f"{k}_{idx}" in merged_vars and merged_vars[f"{k}_{idx}"] != v:
                    idx += 1
                target_k = f"{k}_{idx}"
                rename_map[k] = target_k
            merged_vars[target_k] = v
            if k in seg_res.secret_vars:
                merged_secrets.add(target_k)
        seg_steps = seg_res.refined_steps
        if rename_map:
            for s in seg_steps:
                params = s.get("params") or {}
                for pk, pv in list(params.items()):
                    new_pv = pv
                    for old_k, new_k in rename_map.items():
                        new_pv = new_pv.replace(f"${{{old_k}}}", f"${{{new_k}}}")
                    params[pk] = new_pv
        for d in seg_steps:
            all_refined_dicts.append(d)
            new_steps.append(_dict_to_step_model(d))
        for ch in seg_res.changes:
            adj_idx = ch.step_index + step_offset if ch.step_index >= 0 else -1
            merged_changes.append(
                RefineChange(ch.kind, adj_idx, ch.summary, ch.detail)
            )
        for w in seg_res.warnings:
            if w not in seen_warnings:
                seen_warnings.add(w)
                merged_warnings.append(w)
        step_offset += len(seg_steps)

    return new_steps, RefineResult(
        refined_steps=all_refined_dicts,
        extracted_vars=merged_vars,
        secret_vars=merged_secrets,
        changes=merged_changes,
        used_llm=used_llm,
        warnings=merged_warnings,
        original_count=orig_total,
        refined_count=len(all_refined_dicts),
    )


def refine_testcase_model(
    tc: TestCase,
    *,
    use_llm: bool = False,
    chat_fn: ChatFn | None = None,
) -> tuple[TestCase, RefineResult]:
    """克隆 ``TestCase``，精修 ``tc.case.steps`` 并安全合并提取变量，不修改原对象。"""
    refined_tc = copy.deepcopy(tc)
    new_steps, result = _refine_case_node_segments(
        refined_tc.case.steps,
        platform=refined_tc.platform or "",
        natural_language=refined_tc.desc.description if refined_tc.desc else "",
        use_llm=use_llm,
        chat_fn=chat_fn,
    )
    refined_tc.case.steps = new_steps

    # 安全合并提取变量：敏感变量绝不写入明文，仅留空占位并记录告警
    if result.extracted_vars:
        dc = getattr(refined_tc, "dataconfig", None)
        tvars = getattr(refined_tc, "vars", None)
        for k, v in result.extracted_vars.items():
            if k in result.secret_vars or _is_secret_var_name(k):
                continue
            if isinstance(dc, dict):
                dc.setdefault(k, v)
            if isinstance(tvars, dict):
                tvars.setdefault(k, v)

        existing_before_vars = {
            s.param("name")
            for s in refined_tc.before.steps
            if isinstance(s, Step) and s.keyword_id == "set_var"
        }
        prepended: list[Step] = []
        for var_name, var_val in result.extracted_vars.items():
            is_secret = var_name in result.secret_vars or _is_secret_var_name(var_name)
            if is_secret:
                result.warnings.append(
                    f"敏感变量 ${{{var_name}}} 未写入明文，请在环境变量或运行配置中注入真实值"
                )
            if var_name in existing_before_vars:
                continue
            prepended.append(Step(
                keyword_id="set_var",
                comment=(
                    f"占位提示（已禁用，运行时不覆盖外部注入值）：请通过环境变量或凭据库注入敏感变量 {var_name}"
                    if is_secret
                    else f"初始化变量 {var_name}"
                ),
                is_run=not is_secret,
                params=[
                    ParamValue(param_id="name", value=var_name),
                    ParamValue(param_id="value", value="" if is_secret else var_val),
                ],
            ))
        if prepended:
            refined_tc.before.steps = prepended + list(refined_tc.before.steps)

    return refined_tc, result


def format_refine_summary(result: RefineResult) -> str:
    """生成人类可读的精修差异摘要，敏感变量值自动脱敏。"""
    mode = "AI 增强精修" if result.used_llm else "规则确定性精修"
    lines = [f"精修模式：{mode}", f"步骤数量：{result.original_count} → {result.refined_count}"]
    if result.extracted_vars:
        lines.extend(["", f"提取变量（{len(result.extracted_vars)} 项）："])
        for k, v in result.extracted_vars.items():
            is_secret = k in result.secret_vars or _is_secret_var_name(k)
            shown = _mask_secret_display(v) if is_secret else v
            lines.append(f"  • ${{{k}}} = {shown}")
    if result.changes:
        lines.extend(["", f"变更明细（{len(result.changes)} 项）："])
        for ch in result.changes[:20]:
            suffix = f"（{ch.detail}）" if ch.detail else ""
            lines.append(f"  • [{ch.kind}] {ch.summary}{suffix}")
        if len(result.changes) > 20:
            lines.append(f"  • … 其余 {len(result.changes) - 20} 项已省略")
    else:
        lines.extend(["", "未发现需要自动调整的步骤。"])
    if result.warnings:
        lines.extend(["", f"提示/告警（{len(result.warnings)} 项）："])
        lines.extend(f"  ⚠ {w}" for w in result.warnings)
    return "\n".join(lines)
