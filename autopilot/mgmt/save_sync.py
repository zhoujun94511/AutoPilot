"""保存用例后的 Platform 同步辅助（UX-P2-001：保存≠自动同步）。

纯逻辑层：从 TestCase 提取 intent_steps 并 PATCH 设计域；UI 提示在 mgmt Mixin。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..model.testcase import Step, StepNode, TestCase


def is_platform_configured() -> bool:
    from ..runtime import settings

    return settings.mc_is_logged_in()


def save_sync_prompt_enabled() -> bool:
    from ..runtime import settings

    return bool(settings.mc_save_sync_prompt())


def should_offer_save_sync(tc: "TestCase | None") -> bool:
    """是否应在保存后弹出「是否同步 Platform」提示。"""
    if tc is None:
        return False
    if not is_platform_configured() or not save_sync_prompt_enabled():
        return False
    # 已绑定 Platform 逻辑用例，或工程已配置项目空间（可上传制品）
    if str(getattr(tc, "logical_case_id", "") or "").strip():
        return True
    from ..runtime import settings

    return bool(settings.mc_project_id())


def _is_intent_step(node: "StepNode") -> bool:
    from ..model.testcase import Step

    if not isinstance(node, Step):
        return False
    kid = str(node.keyword_id or "").strip()
    remark = str(node.remark or "")
    return (
        kid == "intent_act"
        and "|solidified:" not in remark
        and not remark.startswith("solidified:")
    )


def _intent_from_step(
    step: "Step",
    *,
    case_platform: str = "",
    fallback_id: str = "s1",
) -> dict[str, Any]:
    params = {p.param_id: (p.value or "") for p in step.params}
    sid = str(params.get("intent_id") or "").strip()
    if not sid:
        remark = str(step.remark or "")
        if remark.startswith("intent:"):
            sid = remark.split("|", 1)[0].removeprefix("intent:").strip()
    if not sid:
        sid = fallback_id
    channel = str(params.get("channel") or "").strip().lower()
    raw_hint = str(params.get("platform_hint") or "").strip()
    plat = str(case_platform or "").strip().lower()
    if raw_hint:
        platform_hint = raw_hint
    elif plat in ("web", "android", "ios"):
        platform_hint = plat
    else:
        platform_hint = ""
    text = str(params.get("text") or step.comment or "").strip()
    item: dict[str, Any] = {
        "id": sid,
        "action": str(params.get("action") or "custom").strip() or "custom",
        "target": str(params.get("target") or "").strip(),
        "value": str(params.get("value") or "").strip(),
        **({"platform_hint": platform_hint} if platform_hint else {}),
        **({"channel": channel} if channel in ("ui", "http", "auto") else {}),
        **({"expected_result": params["expected_result"]} if params.get("expected_result") else {}),
        "text": text or sid,
    }
    return item


def extract_intent_steps_from_testcase(tc: "TestCase") -> list[dict[str, Any]]:
    """从用例 case shell 提取 intent_act 步骤，供 Platform PATCH。"""
    from ..model.testcase import Step, StepSet

    raw_steps: list[Step] = []
    case_platform = str(getattr(tc, "platform", "") or "").strip()

    def walk(nodes: list) -> None:
        for node in nodes or []:
            if isinstance(node, StepSet):
                walk(node.children)
                continue
            if _is_intent_step(node) and isinstance(node, Step) and not any(p.param_id == "manual_expectation" and p.value for p in node.params):
                raw_steps.append(node)

    walk(tc.case.steps)
    used_ids: set[str] = set()
    for step in raw_steps:
        params = {p.param_id: (p.value or "") for p in step.params}
        explicit_id = str(params.get("intent_id") or "").strip()
        if not explicit_id:
            remark = str(step.remark or "")
            if remark.startswith("intent:"):
                explicit_id = remark.split("|", 1)[0].removeprefix("intent:").strip()
        if explicit_id:
            used_ids.add(explicit_id)

    out: list[dict[str, Any]] = []
    seq = 1
    for step in raw_steps:
        while f"s{seq}" in used_ids:
            seq += 1
        item = _intent_from_step(
            step,
            case_platform=case_platform,
            fallback_id=f"s{seq}",
        )
        used_ids.add(str(item["id"]))
        out.append(item)
    return out


def _has_solidified_step(nodes: list) -> bool:
    """检查步骤树中是否包含已固化步骤（避免清空设计域原始意图步）。"""
    from ..model.testcase import Step, StepSet

    for node in nodes or []:
        if isinstance(node, StepSet):
            if _has_solidified_step(node.children):
                return True
            continue
        if isinstance(node, Step):
            remark = str(node.remark or "")
            if "|solidified:" in remark or remark.startswith("solidified:"):
                return True
    return False


def build_logical_case_patch(tc: "TestCase") -> dict[str, Any]:
    """构造 PATCH /design/logical-cases/{id} 请求体。"""
    body: dict[str, Any] = {}
    is_bound = bool(str(getattr(tc, "logical_case_id", "") or "").strip())
    title = str(tc.name or "").strip()
    if title:
        body["title"] = title
    desc = str(getattr(getattr(tc, "desc", None), "description", "") or "").strip()
    if desc or is_bound:
        body["description"] = desc
    pre = str(getattr(getattr(tc, "desc", None), "precondition", "") or "").strip()
    pre_items = [part.strip() for part in re.split(r"[；;]", pre) if part.strip()]
    if pre_items or is_bound:
        body["preconditions"] = pre_items
    steps = extract_intent_steps_from_testcase(tc)
    if steps:
        body["intent_steps"] = steps
        logical_steps = [
            str(s.get("text") or "").strip()
            for s in steps
            if str(s.get("text") or "").strip()
        ]
        if logical_steps:
            body["logical_steps"] = logical_steps
    elif is_bound and not _has_solidified_step(getattr(getattr(tc, "case", None), "steps", [])):
        body["intent_steps"] = []
        body["logical_steps"] = []
    return body


def push_logical_case_update(client, tc: "TestCase") -> dict[str, Any]:
    """将已保存用例回写到 Platform 设计域。"""
    cid = str(getattr(tc, "logical_case_id", "") or "").strip()
    if not cid:
        raise ValueError("logical_case_id 为空，无法回写设计域")
    body = build_logical_case_patch(tc)
    if not body:
        raise ValueError("无可同步字段（title / intent_steps 均为空）")
    if tc.revision_id:
        body["expected_revision_id"] = tc.revision_id
    return client.update_logical_case(cid, body)


def apply_saved_revision(editor: "TestCase", sent: "TestCase", response: dict[str, Any]) -> bool:
    """Attach the accepted design revision while preserving later edits and execution-only steps."""
    from pathlib import Path
    from ..model import serializer
    from ..model.testcase import ParamValue, Step, StepSet, TestCase
    from .logical_import import import_content_hash, logical_case_to_tc_dict

    revision = str(response.get("revision_id") or "")
    path = Path(sent.source_path)
    if not revision or not path.is_file() or response.get("logical_case_id") != sent.logical_case_id:
        return False
    disk = serializer.load(str(path))
    if not isinstance(disk, TestCase):
        return False

    def matches(tc):
        return (tc.logical_case_id, tc.project_id, tc.automation_case_id, tc.revision_id) == (
            sent.logical_case_id, sent.project_id, sent.automation_case_id, sent.revision_id)

    if not matches(disk):
        return False
    baseline = logical_case_to_tc_dict(response, project_id=sent.project_id)
    baseline.update(automation_case_id=sent.automation_case_id, data_id=sent.data_id)
    disk_dict = serializer.testcase_to_dict(disk)
    baseline["platform"] = disk_dict.get("platform", "")
    disk_shells = disk_dict.get("shells") if isinstance(disk_dict.get("shells"), dict) else {}
    base_shells = baseline.get("shells") if isinstance(baseline.get("shells"), dict) else {}
    for shell_key in ("before", "after"):
        if shell_key in disk_shells:
            base_shells[shell_key] = list(disk_shells[shell_key] or [])
    baseline["shells"] = base_shells
    digest = import_content_hash(baseline)

    def adopt(tc):
        if "expected_results" in response:
            tc.expected_results = list(baseline["expected_results"])
        tc.revision_id = revision
        tc.import_content_sha256 = digest
        for shell in tc.shells:
            pending = list(shell.steps)
            while pending:
                node = pending.pop()
                if isinstance(node, StepSet):
                    pending.extend(node.children)
                elif isinstance(node, Step) and node.keyword_id == "intent_act":
                    params = {p.param_id: p for p in node.params}
                    linked = params.get("logical_case_id")
                    if linked and linked.value != sent.logical_case_id:
                        continue
                    if "revision_id" in params:
                        params["revision_id"].value = revision
                    else:
                        node.params.append(ParamValue("revision_id", revision))

    adopt(disk)
    serializer.save_testcase(disk, str(path))
    if matches(editor):
        adopt(editor)
    return True


def save_sync_action_label(tc: "TestCase | None") -> str:
    """提示文案中的动作说明。"""
    if tc and str(getattr(tc, "logical_case_id", "") or "").strip():
        return "回写 intent 步骤到 Platform 设计域"
    return "上传工程制品到 Platform"
