"""双仓共享执行核审计整改回归测试（Coordinator Domain）。"""

from __future__ import annotations

import io
import os
import sys
import threading
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from autopilot.engine.suite import load_case, run_cases
from autopilot.intent import config as intent_cfg
from autopilot.intent.bindings import binding_matches_intent, intent_signature, load_binding, upsert_step_binding
from autopilot.intent.manual_bind import apply_manual_binding
from autopilot.intent.provider_profile import (
    anthropic_messages_url,
    extract_anthropic_text,
    is_native_anthropic_endpoint,
    openai_content_to_anthropic,
    should_omit_temperature,
)
from autopilot.intent.risk import risk_level
from autopilot.intent.solidify import solidify_intent_step
from autopilot.intent.usage import extract_usage
from autopilot.intent.webhook_server import make_handler
from autopilot.keywords.context import ExecutionContext
from autopilot.mobile import ios_bootstrap as ib
from autopilot.mobile import ios_screen_record as isr
from autopilot.mobile import xapk
from autopilot.report.result_json import cases_from_suite
from autopilot.runner.agent import RunnerAgent
from autopilot.runner.contract import JobOut, JobStatus
from autopilot.runner.execute import _ListHandler, _resolve_project_dir
from autopilot.runtime import device_runtime as dr
from autopilot.runtime import settings


def test_device_runtime_skips_busy_slot(monkeypatch) -> None:
    reg = dr.DeviceRuntimeRegistry()
    slot0 = dr.PortAllocator.ports_for_slot(0)
    monkeypatch.setattr(
        dr,
        "is_port_free",
        lambda port, host="127.0.0.1": port != slot0.wda_port,
    )
    rt = reg.acquire("UDID-PHONE-B", "ios")
    assert rt.slot == 1


def test_clear_mc_session_preserves_password_while_clear_mc_credentials_wipes_all(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AUTOPILOT_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "_secret_keyring_store", lambda *_a, **_k: False)
    monkeypatch.setattr(settings, "_secret_keyring_get", lambda *_a, **_k: "")
    settings.set_mc_password("SuperSecret123")
    settings.set_mc_jwt("jwt-tok")
    settings.set_mc_org_id("org-stale")
    assert settings.mc_password() == "SuperSecret123"
    # clear_mc_session 仅清会话令牌（保证菜单登录与连接设置保存后立即重登不丢密码）
    settings.clear_mc_session()
    assert settings.mc_jwt() == ""
    assert settings.mc_password() == "SuperSecret123"
    # 显式注销调 clear_mc_credentials 才擦除保存密码与组织上下文
    settings.clear_mc_credentials()
    assert settings.mc_password() == ""
    assert settings.mc_org_id() == ""


def test_xapk_uses_safe_extractall_against_zip_slip(tmp_path) -> None:
    bad_xapk = tmp_path / "evil.xapk"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.apk", b"apk")
    bad_xapk.write_bytes(buf.getvalue())
    with pytest.raises(ValueError, match="unsafe zip path"):
        xapk.extract_xapk_apks(str(bad_xapk), str(tmp_path / "out"))


def test_ios_screen_record_stops_previous_session_before_pop(monkeypatch, tmp_path) -> None:
    stopped: list[int] = []
    fake_proc = SimpleNamespace(
        pid=999,
        poll=lambda: None,
        terminate=lambda: stopped.append(999),
        wait=lambda timeout=None: 0,
        kill=lambda: None,
    )
    dummy_thread = threading.Thread(target=lambda: None)
    dummy_thread.start()
    dummy_thread.join()
    isr._SESSIONS["UDID-REC-1"] = isr.IosScreenRecordSession(
        udid="UDID-REC-1",
        port=9100,
        process=fake_proc,  # type: ignore[arg-type]
        stop_evt=threading.Event(),
        thread=dummy_thread,
        path=str(tmp_path / "old.mp4"),
    )
    monkeypatch.setattr(isr, "probe_ios_screen_record", lambda: (True, ""))
    monkeypatch.setattr(isr, "_attach_existing_mjpeg", lambda *_a, **_k: "http://127.0.0.1:9100/")
    monkeypatch.setattr(isr, "_record_mjpeg_to_mp4", lambda *_a, **_k: None)
    try:
        isr.start_ios_screen_record("UDID-REC-1", str(tmp_path / "new.mp4"))
        assert stopped == [999]
    finally:
        isr.stop_ios_screen_record("UDID-REC-1", ignore_missing=True, require_output=False)


def test_ios_bootstrap_zip_extract_and_prepare_cleanup(monkeypatch, tmp_path) -> None:
    fake_res = tmp_path / "re_go_ios"
    utils = fake_res / "utils"
    utils.mkdir(parents=True)
    exe_name = "ios.exe" if os.name == "nt" else "ios"
    os_key = ib._os_subdir()
    zpath = utils / f"go-ios-{os_key}.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr(f"bin/{exe_name}", b"fake-binary")
    monkeypatch.setattr(ib, "_IOS_RES", fake_res)
    monkeypatch.setattr(ib, "_goios_usable", lambda p: bool(p and p.is_file()))
    resolved = ib.resolve_go_ios()
    assert resolved is not None and resolved.name == exe_name

    prep = ib.IosDevicePrep("UDID-FAIL", "com.demo.wda.xctrunner", log=lambda _m: None)
    monkeypatch.setattr(ib, "wda_alive", lambda *_a, **_k: False)
    monkeypatch.setattr(ib, "available", lambda: True)
    monkeypatch.setattr(prep, "reclaim", lambda **_k: None)
    monkeypatch.setattr(prep, "_sleep", lambda *_a: None)
    cleaned: list[str] = []
    monkeypatch.setattr(prep, "stop", lambda: cleaned.append("stopped"))

    def _boom(**_k):
        prep._procs.append(SimpleNamespace(pid=1234, poll=lambda: None))
        raise RuntimeError("tunnel failed")

    monkeypatch.setattr(prep, "_prepare_fresh", _boom)
    with pytest.raises(RuntimeError, match="tunnel failed"):
        prep.prepare()
    assert cleaned == ["stopped"]


def test_anthropic_config_profile_and_usage(monkeypatch) -> None:
    monkeypatch.setenv("AP_AI_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-123")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("AUTOPILOT_VISION_ALLOW_LOCAL_KEY", "1")
    for k in ("AUTOPILOT_VISION_API_KEY", "AP_AI_API_KEY", "AUTOPILOT_VISION_BASE_URL", "AP_AI_BASE_URL", "AP_AI_MODEL"):
        monkeypatch.delenv(k, raising=False)

    assert intent_cfg.vision_api_key() == "sk-ant-test-123"
    assert intent_cfg.vision_base_url() == "https://api.anthropic.com"
    assert intent_cfg.chat_model() == "claude-sonnet-5-5"
    assert is_native_anthropic_endpoint("anthropic", "claude-sonnet-5-5", "https://api.anthropic.com")
    assert anthropic_messages_url("https://api.anthropic.com") == "https://api.anthropic.com/v1/messages"
    assert anthropic_messages_url("https://api.anthropic.com/v1") == "https://api.anthropic.com/v1/messages"
    assert should_omit_temperature("anthropic", "claude-sonnet-5-5") is True

    converted = openai_content_to_anthropic(
        [
            {"type": "text", "text": "find login"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
        ]
    )
    assert converted == [
        {"type": "text", "text": "find login"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}},
    ]
    assert extract_anthropic_text({"content": [{"type": "text", "text": "hello"}]}) == "hello"

    u = extract_usage(
        {
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 500,
                "cache_creation_input_tokens": 100,
                "output_tokens": 40,
            }
        }
    )
    assert u["prompt_tokens"] == 610
    assert u["cached_tokens"] == 500
    assert u["total_tokens"] == 650


def test_intent_risk_levels_for_download_and_data_keywords() -> None:
    assert risk_level("http_get_download") == "write"
    for kid in (
        "database_non_query",
        "database_non_query_FromFile",
        "ftp_ftpclient_uploadFile",
        "hbase_del",
        "produceKafkaMsg",
        "common_excel_delRow",
        "mobile_app_reset",
    ):
        assert risk_level(kid) == "irreversible", kid


def test_solidify_preserves_expected_result_and_http_followups(tmp_path) -> None:
    lid = "lc-solid-1"
    rev = "rev-9"
    sig = intent_signature("assert", "/orders", "", "GET /orders returns 200", "http")
    tc_path = tmp_path / "http_case.tc.yaml"
    tc_doc = {
        "type": "testcase",
        "format_version": 1,
        "name": "http_case",
        "platform": "http",
        "logical_case_id": lid,
        "revision_id": rev,
        "expected_results": ["HTTP 200 OK"],
        "shells": {
            "case": [
                {
                    "step": "intent_act",
                    "comment": "Verify orders 200",
                    "params": {
                        "logical_case_id": lid,
                        "intent_id": "s1",
                        "revision_id": rev,
                        "action": "assert",
                        "target": "/orders",
                        "value": "",
                        "text": "GET /orders returns 200",
                        "channel": "http",
                        "expected_result": "HTTP 200 OK",
                    },
                }
            ]
        },
    }
    tc_path.write_text(yaml.safe_dump(tc_doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    upsert_step_binding(
        tmp_path,
        lid,
        "s1",
        platform="http",
        keyword_id="log",
        params={"message": "sent request"},
        resolver="http_heuristic",
        revision_id=rev,
        signature=sig,
        channel="http",
        follow_ups=[{"keyword_id": "verify_equals", "params": {"actual": "200", "expect": "200"}}],
    )
    res = solidify_intent_step(tmp_path, lid, "s1")
    assert res["ok"] is True

    tc = load_case(str(tc_path))
    assert [s.keyword_id for s in tc.case.steps] == ["log", "verify_equals"]
    _ = ExecutionContext()
    suite = run_cases([tc], base_vars={"__project_path__": str(tmp_path)})
    assert len(suite.results) == 1 and suite.results[0].passed is True
    items = cases_from_suite(suite, project_dir=str(tmp_path))
    assert items[0]["automation_status_evidence"] == "EXECUTABLE"


def test_manual_bind_syncs_revision_and_signature(tmp_path) -> None:
    lid = "lc-manual-1"
    rev = "rev-42"
    tc_path = tmp_path / "ui_case.tc.yaml"
    tc_doc = {
        "type": "testcase",
        "format_version": 1,
        "name": "ui_case",
        "platform": "web",
        "logical_case_id": lid,
        "revision_id": rev,
        "shells": {
            "case": [
                {
                    "step": "intent_act",
                    "params": {
                        "logical_case_id": lid,
                        "intent_id": "s1",
                        "revision_id": rev,
                        "action": "click",
                        "target": "提交按钮",
                        "value": "",
                        "text": "点击提交按钮",
                        "channel": "ui",
                    },
                }
            ]
        },
    }
    tc_path.write_text(yaml.safe_dump(tc_doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    apply_manual_binding(str(tmp_path), lid, "s1", locator="css=#submit", platform="web", action="click")
    doc = load_binding(tmp_path, lid)
    entry = doc["steps"]["s1"]
    sig = intent_signature("click", "提交按钮", "", "点击提交按钮", "ui")
    assert binding_matches_intent(entry, rev, sig) is True


def test_webhook_rejects_oversized_and_malformed_content_length(tmp_path) -> None:
    handler_cls = make_handler(project_dir=str(tmp_path), secret="sec", allow_insecure=False)
    responses: list[tuple[int, dict]] = []

    def _simulate(cl_header: str) -> tuple[int, dict]:
        responses.clear()
        inst = object.__new__(handler_cls)
        inst.path = "/hooks/intent"
        inst.headers = {"Content-Length": cl_header}
        inst.rfile = io.BytesIO(b"{}")
        inst._json = lambda code, obj: responses.append((code, obj))  # type: ignore[method-assign]
        inst.do_POST()
        return responses[0]

    code1, body1 = _simulate("not-a-number")
    assert code1 == 400 and body1["error"] == "invalid content-length"
    code2, body2 = _simulate(str(10 * 1024 * 1024))
    assert code2 == 413 and body2["error"] == "payload too large"


def test_ide_runner_sandbox_log_flush_and_broad_crash_reporting(monkeypatch, tmp_path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("MC_RUNNER_PROJECT_ROOT", str(allowed))
    job_bad = JobOut(id="j1", name="t", status=JobStatus.RUNNING, project_dir=str(outside), platform="http")
    pdir, err, _ = _resolve_project_dir(job_bad, None)
    assert pdir == "" and err is not None and "MC_RUNNER_PROJECT_ROOT" in err

    flushed: list[str] = []
    handler = _ListHandler("j-log", flush=flushed.append)
    handler.lines.append("line 1")
    handler.flush_incremental(force=True)
    assert flushed == ["line 1\n"]

    agent = RunnerAgent("http://127.0.0.1:8000", "tok", runner_id="r1")
    agent._result_directory = tmp_path / "pending"
    agent._result_directory.mkdir()
    failed_reports: list[str] = []

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        def mark_running(self, *_a, **_k):
            return None

        def complete(self, _jid, _rid, res, **_k):
            failed_reports.append(str(res.error or ""))

        def close(self):
            return None

    fake_client = _FakeClient()
    monkeypatch.setattr("autopilot.runner.agent.PlatformClient", lambda *_a, **_k: fake_client)
    monkeypatch.setattr(
        "autopilot.runner.agent.execute_job",
        Mock(side_effect=KeyError("unexpected_key")),
    )
    job = JobOut(id="j-crash", name="crash", status=JobStatus.CLAIMED, project_dir="", platform="http", claimed_at="2026-12-29T00:00:00Z")
    agent._run_claimed_job(job, threading.Event())
    assert len(failed_reports) == 1 and "unexpected_key" in failed_reports[0]
