"""Round-2 Wave B IDE 桌面会话回归修复、Runner 优雅停机、镜像安全回收与 AI 录制脱敏测试。"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from autopilot.authoring import goal_judge
from autopilot.authoring.contract import GeneratedStep
from autopilot.inspector.stream.mjpeg_source import _MAX_JPEG_BUF, split_jpegs
from autopilot.mgmt import auth_api
from autopilot.mgmt.run_status_sync import collect_status_targets
from autopilot.runner.client import JobOut
from autopilot.runner.execute import _resolve_project_dir
from autopilot.runtime import settings


def test_login_and_persist_saves_only_after_api_login_and_clears_stale_org_on_user_switch(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AUTOPILOT_CONFIG_DIR", str(tmp_path))
    deleted_keyrings: list[str] = []
    monkeypatch.setattr(settings, "_secret_keyring_store", lambda *_a, **_k: False)
    monkeypatch.setattr(settings, "_secret_keyring_get", lambda *_a, **_k: "")
    monkeypatch.setattr(
        settings,
        "delete_mc_keyring_password",
        lambda u="": deleted_keyrings.append(u),
    )

    settings.set_mc_server_url("http://plat.local")
    settings.set_mc_username("user_a")
    settings.set_mc_password("pass_a")
    settings.set_mc_org_id("org-a")

    # 登录失败时不得污染已有保存凭据
    with patch.object(auth_api, "api_login", side_effect=RuntimeError("bad creds")):
        try:
            auth_api.login_and_persist(base_url="http://plat.local", username="user_b", password="wrong_pass")
        except RuntimeError:
            pass
    assert settings.mc_username() == "user_a"
    assert settings.mc_org_id() == "org-a"

    # 切换新账号登录成功：清理旧账号 keyring 并重置旧账号遗留 mc_org_id
    with patch.object(
        auth_api,
        "api_login",
        return_value={"access_token": "jwt-b", "refresh_token": "ref-b", "user": {"id": "u-b", "role": "user"}},
    ):
        auth_api.login_and_persist(base_url="http://plat.local", username="user_b", password="pass_b")

    assert "user_a" in deleted_keyrings
    assert settings.mc_username() == "user_b"
    assert settings.mc_org_id() == ""


def test_rename_mc_project_caches_migrates_artifact_and_app_build_entries(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AUTOPILOT_CONFIG_DIR", str(tmp_path))
    old_dir = str(tmp_path / "OldProj")
    new_dir = str(tmp_path / "NewProj")
    norm_old = os.path.normcase(os.path.abspath(old_dir))
    norm_new = os.path.normcase(os.path.abspath(new_dir))

    settings.set_value("mc_project_last_artifacts", {norm_old: "art-123"})
    settings.set_value("mc_project_last_app_builds", {norm_old: "bld-456"})
    settings.rename_mc_project_caches(old_dir, new_dir)

    arts = settings.load().get("mc_project_last_artifacts") or {}
    blds = settings.load().get("mc_project_last_app_builds") or {}
    assert arts.get(norm_new) == "art-123" and norm_old not in arts
    assert blds.get(norm_new) == "bld-456" and norm_old not in blds


def test_run_status_sync_collapses_multi_revision_cases_by_worst_case(tmp_path: Path) -> None:
    tc1 = tmp_path / "c1.tc.yaml"
    tc2 = tmp_path / "c2.tc.yaml"
    tc1.write_text(
        "type: testcase\nname: c1\nlogical_case_id: LC-99\nrevision_id: r1\nshells:\n  case: []\n",
        encoding="utf-8",
    )
    tc2.write_text(
        "type: testcase\nname: c2\nlogical_case_id: LC-99\nrevision_id: r2\nshells:\n  case: []\n",
        encoding="utf-8",
    )

    r_pass = SimpleNamespace(
        case_name="c1",
        passed=True,
        cancelled=False,
        source_path=str(tc1),
        results=[],
        duration_ms=10,
    )
    r_fail = SimpleNamespace(
        case_name="c2",
        passed=False,
        cancelled=False,
        source_path=str(tc2),
        results=[],
        duration_ms=10,
    )
    suite = SimpleNamespace(name="S", cancelled=False, results=[r_pass, r_fail], duration_ms=20)

    targets = collect_status_targets(suite, project_dir=str(tmp_path))
    assert "LC-99" in targets.get("DEBUGGING", [])
    assert "LC-99" not in targets.get("EXECUTABLE", [])


def test_runner_project_root_sandbox_is_case_insensitive_on_windows(monkeypatch, tmp_path: Path) -> None:
    import sys

    if sys.platform != "win32":
        import pytest

        pytest.skip("Windows-only case-insensitive path test")
    sandbox = tmp_path / "RunnerSandbox"
    proj = sandbox / "ChildProj"
    proj.mkdir(parents=True)
    monkeypatch.setenv("MC_RUNNER_PROJECT_ROOT", str(sandbox).lower())
    job = JobOut(id="j1", name="j1", status="running", project_dir=str(proj).upper())
    resolved, err, _staging = _resolve_project_dir(job, None)
    assert err is None
    assert Path(resolved).resolve() == proj.resolve()


def test_mjpeg_split_jpegs_caps_unbounded_partial_frame_buffer() -> None:
    huge = b"\xff\xd8" + b"A" * (_MAX_JPEG_BUF + 4096)
    frames, rem = split_jpegs(huge)
    assert frames == []
    assert len(rem) <= _MAX_JPEG_BUF


def test_goal_judge_llm_mode_invokes_complete_json_when_chat_is_none(monkeypatch) -> None:
    monkeypatch.setenv("AUTOPILOT_AUTHORING_GOAL_JUDGE", "llm")
    called: list[bool] = []

    def _fake_complete_json(prompt: str, *, chat=None, **_kwargs):
        called.append(chat is None)
        return {"passed": True, "confidence": 0.92, "reason": "matched terminal state"}

    monkeypatch.setattr(goal_judge, "complete_json", _fake_complete_json)
    verdict = goal_judge.maybe_llm_goal_judge(
        natural_language="打开设置页",
        recorded=[GeneratedStep(keyword_id="mobile_click", comment="点击设置", params={})],
        goal_completed=False,
        warnings=[],
        chat=None,
    )
    assert called == [True]
    assert verdict is not None and verdict.get("passed") is True


def test_secrets_chinese_quotes_parens_and_english_stopwords() -> None:
    from autopilot.authoring.secrets import extract_nl_secret_values

    assert "Abc123" in extract_nl_secret_values("输入密码“Abc123”")
    assert "123456" in extract_nl_secret_values("输入密码（123456）")
    assert "123456" in extract_nl_secret_values("密码(123456)")
    assert extract_nl_secret_values("Enter password into the field") == ()


def test_preflight_locator_unmasks_secret_map_before_live_check(monkeypatch) -> None:
    import json
    from autopilot.authoring import agent as auth_agent

    live_elements = json.dumps(
        [{"l": "id=SecretPass99", "t": "SecretPass99"}],
        ensure_ascii=False,
    )
    sig = auth_agent.page_signature(live_elements)
    monkeypatch.setattr(
        auth_agent,
        "capture_ui_context",
        lambda _ctx, _plat: {"elements_text": live_elements},
    )
    step = GeneratedStep(
        keyword_id="web_element_click",
        params={"locator": "id=__AP_SECRET_1__"},
        comment="点击",
    )
    ok, reason, live_sig = auth_agent._preflight_locator_step(
        step,
        ctx=object(),
        platform="web",
        expected_page_sig=sig,
        secret_map={"SecretPass99": "__AP_SECRET_1__"},
    )
    assert ok is True, reason
    assert live_sig == sig


def test_logical_reimport_accepts_legacy_file_without_platform_hint(tmp_path: Path) -> None:
    import yaml
    from autopilot.mgmt.logical_import import write_logical_cases_as_drafts
    from autopilot.model import serializer

    case = {
        "logical_case_id": "lc-legacy-1",
        "case_key": "TC-LEGACY-1",
        "title": "旧导入用例",
        "intent_steps": [
            {
                "id": "s1",
                "action": "click",
                "target": "登录",
                "text": "点击登录",
                "platform_hint": "android",
            }
        ],
    }
    written = write_logical_cases_as_drafts(tmp_path, [case], project_id="p1")
    tc_path = written[0]
    doc = yaml.safe_load(tc_path.read_text(encoding="utf-8"))
    # 模拟旧版导入文件：无 import_content_sha256 且 step.params 无 platform_hint
    doc.pop("import_content_sha256", None)
    for node in doc["shells"]["case"]:
        node["params"].pop("platform_hint", None)
    serializer.save_testcase(serializer.dict_to_testcase(doc), str(tc_path))

    # 重新导入应顺利通过并补齐 platform_hint 与新哈希
    rewritten = write_logical_cases_as_drafts(tmp_path, [case], project_id="p1")
    assert rewritten == [tc_path]
    updated = yaml.safe_load(tc_path.read_text(encoding="utf-8"))
    assert updated["shells"]["case"][0]["params"]["platform_hint"] == "android"
    assert updated.get("import_content_sha256")


def test_resolve_keyword_file_honors_allow_outside_and_truthy_disable_local(
    monkeypatch, tmp_path: Path
) -> None:
    import pytest
    from autopilot.runtime.paths import resolve_keyword_file

    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")

    monkeypatch.delenv("MC_RUNNER_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("MC_DISABLE_LOCAL_PROJECT_DIR", raising=False)

    # 本机 IDE（非 Runner 沙箱）默认允许工程外绝对路径，显式 allow_outside_when_local=False 时拒绝
    assert Path(
        resolve_keyword_file(str(outside), str(proj))
    ).resolve() == outside.resolve()
    with pytest.raises(ValueError):
        resolve_keyword_file(str(outside), str(proj), allow_outside_when_local=False)

    # MC_DISABLE_LOCAL_PROJECT_DIR=true/yes/on 与 1 同样生效，拒绝越出工程
    for truthy_val in ("true", "yes", "on", "1"):
        monkeypatch.setenv("MC_DISABLE_LOCAL_PROJECT_DIR", truthy_val)
        with pytest.raises(ValueError):
            resolve_keyword_file(str(outside), str(proj), allow_outside_when_local=True)
