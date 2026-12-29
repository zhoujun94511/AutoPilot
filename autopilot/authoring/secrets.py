"""编写 Prompt 中的敏感输入遮罩：真实值只在本地执行时还原。"""

from __future__ import annotations

import re
from typing import Any

SECRET_PLACEHOLDER_PREFIX = "__AP_SECRET_"
_SECRET_LABEL_ALT = (
    r"密码|口令|密钥|验证码|passwd|password|secret|token|otp|"
    r"api[_-]?key|apikey|access[_-]?key|bearer|authorization|cookie"
)
_DIRECT_LABEL_ALT = (
    r"密码|口令|密钥|验证码|passwd|password|secret|token|otp|"
    r"api[_-]?key|apikey|access[_-]?key"
)
_HEADER_STYLE_LABEL_ALT = r"bearer|authorization|cookie"
_NEAR_SECRET_LABEL = re.compile(_SECRET_LABEL_ALT, re.IGNORECASE)
_VALUE_AFTER_LABEL = re.compile(
    rf"(?:{_DIRECT_LABEL_ALT})"
    r"(?:"
    r"\s*(?:是(?!否)|为|is|:|：|=)\s*(?:Bearer\s+)?[「『\"'“‘(（]?(?!是否)([^\s」』\"'”’)），。；;,]+)"
    r"|\s+(?:Bearer\s+)?[「『\"'“‘(（]?(?!是否)([^\s」』\"'”’)），。；;,]+)"
    r"|[「『\"'“‘(（](?!是否)([^\s」』\"'”’)），。；;,]+)"
    r"|([A-Za-z0-9._~+/=!@#$%^&*-]{3,})"
    r")",
    re.IGNORECASE,
)
_HEADER_VALUE_AFTER_LABEL = re.compile(
    rf"(?:{_HEADER_STYLE_LABEL_ALT})\s*"
    r"(?:(?:是(?!否)|为|is|:|：|=)\s*(?:Bearer\s+)?"
    r"(?:[「『\"'“‘(（]([^」』\"'”’)\r\n]+)[」』\"'”’)]|([A-Za-z0-9._~+/=;%-]{4,}))"
    r"|\s+[「『\"'“‘(（]?([A-Za-z0-9._~+/=-]{6,}))",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(
    r"\bBearer\s+([A-Za-z0-9._~+/=-]{6,})",
    re.IGNORECASE,
)
_API_KEY_TOKEN_RE = re.compile(
    r"\b((?:sk|rk|pk|ak|ghp|gho|github_pat|xox[baprs])-[A-Za-z0-9_-]{8,})\b"
)
_JWT_TOKEN_RE = re.compile(
    r"\b(eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,})\b"
)
_SECRET_VALUE_STOP = frozenset({
    "is", "the", "to", "for", "from", "into", "in", "on", "and", "a", "an", "of", "my", "your",
    "bearer", "header", "headers", "cookie", "cookies", "token", "apikey", "key",
    "button", "input", "field", "box", "page", "link",
    "是", "为", "的", "登录", "输入", "填写", "提交",
    "按钮", "输入框", "文本框", "弹窗", "链接", "页面", "框", "栏", "区", "项",
    "菜单", "图标", "开关", "控件", "元素",
    "必填", "选填", "可选", "示例", "默认", "为空",
})


def _looks_like_intrinsic_secret(value: str) -> bool:
    s = (value or "").strip()
    if not s:
        return False
    return bool(_API_KEY_TOKEN_RE.fullmatch(s) or _JWT_TOKEN_RE.fullmatch(s))


def extract_nl_secret_values(natural_language: str) -> tuple[str, ...]:
    """从「密码 xxx / api_key: yyy / Authorization: Bearer zzz / sk-...」抽出敏感值。"""
    nl = natural_language or ""
    out: list[str] = []

    def _add(raw_val: str | None) -> None:
        val = (raw_val or "").strip("「」『』\"'“”‘’()（）")
        if not val or val.lower() in _SECRET_VALUE_STOP or val in out:
            return
        # 整段才是标签词才丢；「SuperSecret99」里碰巧含 secret 仍要遮罩
        if _NEAR_SECRET_LABEL.fullmatch(val):
            return
        out.append(val)

    for match in _BEARER_TOKEN_RE.finditer(nl):
        _add(match.group(1))
    for match in _VALUE_AFTER_LABEL.finditer(nl):
        _add(match.group(1) or match.group(2) or match.group(3) or match.group(4))
    for match in _HEADER_VALUE_AFTER_LABEL.finditer(nl):
        _add(match.group(1) or match.group(2) or match.group(3))
    for match in _API_KEY_TOKEN_RE.finditer(nl):
        _add(match.group(1))
    for match in _JWT_TOKEN_RE.finditer(nl):
        _add(match.group(1))
    return tuple(out)


def classify_secret_texts(natural_language: str, texts: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """需求里紧挨密码/密钥/Token/Cookie 等标签的输入值，或典型密钥形态视为敏感。"""
    nl = natural_language or ""
    extracted = set(extract_nl_secret_values(nl))
    out: list[str] = []
    for raw in texts or ():
        text = str(raw or "").strip()
        if not text or text in out or text.lower() in _SECRET_VALUE_STOP:
            continue
        if text in extracted or _looks_like_intrinsic_secret(text):
            out.append(text)
            continue
        escaped = re.escape(text)
        label = "(?:" + _SECRET_LABEL_ALT + ")"
        if re.search(
            label + r"[^，。；;\n]{0,20}" + escaped
            + r"|"
            + escaped + r"[^，。；;\n]{0,10}" + label,
            nl,
            re.IGNORECASE,
        ):
            out.append(text)
    return tuple(out)


def collect_secret_map(
    natural_language: str,
    extra_texts: tuple[str, ...] | list[str] = (),
) -> dict[str, str]:
    """合并 NL 内嵌口令与调用方给出的输入值，生成占位映射。"""
    merged: list[str] = []
    for item in list(extra_texts or ()) + list(extract_nl_secret_values(natural_language)):
        if item and item not in merged:
            merged.append(item)
    return build_secret_map(classify_secret_texts(natural_language, merged))


def extract_secrets(
    natural_language: str,
    extra_texts: tuple[str, ...] | list[str] = (),
) -> tuple[str, dict[str, str]]:
    """抽取并遮罩自然语言中的敏感凭据，返回 ``(遮罩后文本, secret_map)``。"""
    secret_map = collect_secret_map(natural_language, extra_texts)
    return mask_text(natural_language, secret_map), secret_map


def secret_placeholder(index: int) -> str:
    return f"{SECRET_PLACEHOLDER_PREFIX}{index}__"


def build_secret_map(secrets: tuple[str, ...] | list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for i, value in enumerate(secrets, start=1):
        if value and value not in mapping:
            mapping[value] = secret_placeholder(i)
    return mapping


def mask_text(text: str, secret_map: dict[str, str]) -> str:
    out = text or ""
    # 先替换更长的值，避免短串误伤
    for raw, token in sorted(secret_map.items(), key=lambda kv: len(kv[0]), reverse=True):
        if raw:
            out = out.replace(raw, token)
    return out


def restore_secrets(text: str, secret_map: dict[str, str]) -> str:
    out = text or ""
    for raw, token in secret_map.items():
        out = out.replace(token, raw)
    return out


def mask_history_row(row: dict[str, Any], secret_map: dict[str, str]) -> dict[str, Any]:
    if not secret_map or not isinstance(row, dict):
        return row
    out = dict(row)
    params = out.get("params")
    if isinstance(params, dict):
        out["params"] = {
            str(k): mask_text(str(v), secret_map) if v is not None else v
            for k, v in params.items()
        }
    comment = out.get("comment")
    if isinstance(comment, str):
        out["comment"] = mask_text(comment, secret_map)
    return out


def restore_step_params(params: dict[str, str] | None, secret_map: dict[str, str]) -> dict[str, str]:
    if not params:
        return {}
    if not secret_map:
        return dict(params)
    return {
        str(k): restore_secrets("" if v is None else str(v), secret_map)
        for k, v in params.items()
    }
