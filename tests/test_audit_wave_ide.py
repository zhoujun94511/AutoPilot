"""IDE-Exclusive Desktop, Packaging, Mirroring & AI Authoring Remediation 回归测试。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ===========================================================================
# 1. Packaging & Artifact Cache (T1.2 — P0-02, P2-02)
# ===========================================================================


def test_pack_and_manifest_exclude_authoring_release_and_trace_sidecars(tmp_path: Path):
    from autopilot.authoring.gate import ReleaseApproval
    from autopilot.mgmt.manifest import build_artifact_manifest, content_sha256, iter_project_files
    from autopilot.mgmt.pack import zip_project_dir

    root = tmp_path / "proj"
    authored = root / "authored"
    authored.mkdir(parents=True)
    case_rel = "authored/login.tc.yaml"
    case_bytes = (
        "type: testcase\nname: login\nplatform: web\n"
        "desc:\n  description: AI 辅助编写（链路3）\n"
    ).encode("utf-8")
    (root / case_rel).write_bytes(case_bytes)

    base_sha = content_sha256(str(root))

    # 磁盘残留 _authoring_release.json 与两类 trace sidecar：均不得进入哈希或制品 zip
    (root / "_authoring_release.json").write_text('{"stale": true}', encoding="utf-8")
    (authored / "_authoring_trace.json").write_text('{"secret_trace": 1}', encoding="utf-8")
    (authored / "login.tc.yaml.authoring.trace.json").write_text(
        '{"secret_trace": 2}', encoding="utf-8"
    )

    rels = [rel for _full, rel in iter_project_files(str(root))]
    assert "_authoring_release.json" not in rels
    assert "authored/_authoring_trace.json" not in rels
    assert "authored/login.tc.yaml.authoring.trace.json" not in rels
    assert content_sha256(str(root)) == base_sha

    man = build_artifact_manifest(str(root), project_id="p1")
    assert man["sha256"] == base_sha

    import hashlib

    digest = hashlib.sha256(case_bytes).hexdigest()
    approval = ReleaseApproval(
        actor="tester",
        approved_at=datetime.now(timezone.utc).isoformat(),
        digests={case_rel: digest},
    )
    zip_bytes = zip_project_dir(
        str(root), project_id="p1", authoring_approval=approval
    )
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = [n.replace("\\", "/") for n in zf.namelist()]
        assert not any(n.endswith("_authoring_trace.json") for n in names)
        assert not any(n.endswith(".authoring.trace.json") for n in names)
        rel_entries = [n for n in names if n.endswith("/_authoring_release.json")]
        assert len(rel_entries) == 1
        release_payload = json.loads(zf.read(rel_entries[0]))
        assert release_payload["approved_by"] == "tester"
        assert release_payload["cases"] == {case_rel: digest}
        zip_man = json.loads(
            zf.read(next(n for n in names if n.endswith("/manifest.json")))
        )
        assert zip_man["sha256"] == base_sha


def test_pack_and_manifest_skip_symlinks(tmp_path: Path, monkeypatch):
    from autopilot.mgmt.manifest import iter_project_files
    from autopilot.mgmt.pack import zip_project_dir

    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_HOST_FILE", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leaked.json").write_text('{"leak": true}', encoding="utf-8")

    root = tmp_path / "proj"
    root.mkdir()
    (root / "normal.tc.yaml").write_text("type: testcase\nname: ok\n", encoding="utf-8")
    fake_link = root / "linked_secret.txt"
    fake_dir_link = root / "linked_dir"

    real_symlink_created = False
    try:
        os.symlink(outside, fake_link)
        os.symlink(outside_dir, fake_dir_link, target_is_directory=True)
        real_symlink_created = True
    except (OSError, NotImplementedError):
        # Windows 非管理员环境无 SeCreateSymbolicLinkPrivilege：用物理文件 + islink 模拟
        fake_link.write_text("TOP_SECRET_HOST_FILE", encoding="utf-8")
        fake_dir_link.mkdir()
        (fake_dir_link / "leaked.json").write_text('{"leak": true}', encoding="utf-8")
        real_islink = os.path.islink
        linked_targets = {
            os.path.normcase(os.path.abspath(str(fake_link))),
            os.path.normcase(os.path.abspath(str(fake_dir_link))),
        }
        monkeypatch.setattr(
            os.path,
            "islink",
            lambda p: os.path.normcase(os.path.abspath(str(p))) in linked_targets
            or real_islink(p),
        )

    rels = [rel for _full, rel in iter_project_files(str(root))]
    assert "normal.tc.yaml" in rels
    assert "linked_secret.txt" not in rels
    assert not any("leaked.json" in r for r in rels)

    data = zip_project_dir(str(root))
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = [n.replace("\\", "/") for n in zf.namelist()]
        assert any(n.endswith("normal.tc.yaml") for n in names)
        assert not any(n.endswith("linked_secret.txt") for n in names)
        assert not any(n.endswith("leaked.json") for n in names)
    _ = real_symlink_created


def test_mgmt_delivery_scopes_cached_ids_per_project_and_verifies_via_get_artifact(
    tmp_path: Path, monkeypatch
):
    from autopilot.mgmt.client import MgmtClientError
    from autopilot.runtime import settings
    from autopilot.ui.main_window.mgmt_delivery import (
        _PROJECT_LAST_APP_BUILDS_KEY,
        _PROJECT_LAST_ARTIFACTS_KEY,
        _fetch_cached_artifact,
        _get_project_cached_id,
        _set_project_cached_id,
    )

    monkeypatch.setenv("AUTOPILOT_CONFIG_DIR", str(tmp_path / "cfg"))
    proj_a = tmp_path / "ProjectA"
    proj_b = tmp_path / "ProjectB"
    proj_a.mkdir()
    proj_b.mkdir()

    _set_project_cached_id(_PROJECT_LAST_ARTIFACTS_KEY, str(proj_a), "art-A")
    _set_project_cached_id(_PROJECT_LAST_APP_BUILDS_KEY, str(proj_a), "build-A")

    # Project A 命中；切换到 Project B 时绝不串用 Project A 的缓存 ID
    assert _get_project_cached_id(_PROJECT_LAST_ARTIFACTS_KEY, str(proj_a)) == "art-A"
    assert _get_project_cached_id(_PROJECT_LAST_APP_BUILDS_KEY, str(proj_a)) == "build-A"
    assert _get_project_cached_id(_PROJECT_LAST_ARTIFACTS_KEY, str(proj_b)) == ""
    assert _get_project_cached_id(_PROJECT_LAST_APP_BUILDS_KEY, str(proj_b)) == ""
    assert isinstance(settings.get(_PROJECT_LAST_ARTIFACTS_KEY), dict)

    # >100 制品场景：走 get_artifact 精确校验，不调用 list_artifacts(limit=100)
    class _ClientStub:
        def __init__(self, payload=None, err=None):
            self._payload = payload
            self._err = err
            self.get_calls: list[str] = []

        def list_artifacts(self, **_kw):
            raise AssertionError("不得再使用 list_artifacts(limit=100) 校验缓存 artifact_id")

        def get_artifact(self, aid: str):
            self.get_calls.append(aid)
            if self._err is not None:
                raise self._err
            return self._payload

    ok_client = _ClientStub(
        {"id": "art-150", "project_id": "proj-1", "required_runtime_version": "0.1.0"}
    )
    selected = _fetch_cached_artifact(ok_client, "art-150", project_id="proj-1")
    assert selected["id"] == "art-150"
    assert ok_client.get_calls == ["art-150"]

    # 跨项目 artifact 拒绝
    with pytest.raises(ValueError, match="不属于当前项目"):
        _fetch_cached_artifact(ok_client, "art-150", project_id="proj-other")

    # 404 → 提示重新打包上传
    not_found_client = _ClientStub(err=MgmtClientError("not found", status_code=404))
    with pytest.raises(ValueError, match="缓存的 artifact_id 已不存在"):
        _fetch_cached_artifact(not_found_client, "art-missing", project_id="proj-1")


# ===========================================================================
# 2. Mirror QThread Crash, Scrcpy Injection, Sticky Ports & LocalRunner (P0-10, P0-04, P1-12)
# ===========================================================================


def test_mjpeg_source_stop_closes_active_stream_immediately():
    from tests._qt import get_qt_app
    from autopilot.inspector.stream.mjpeg_source import MjpegScreenSource

    get_qt_app()
    ready = threading.Event()
    release_server = threading.Event()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def _hung_mjpeg_server() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: multipart/x-mixed-replace; boundary=frame\r\n\r\n"
                    b"--frame\r\n"
                )
                ready.set()
                release_server.wait(timeout=10.0)
        except OSError:
            pass
        finally:
            srv.close()

    th = threading.Thread(target=_hung_mjpeg_server, daemon=True)
    th.start()

    src = MjpegScreenSource(f"http://127.0.0.1:{port}/mjpeg")
    src.start()
    try:
        assert ready.wait(timeout=5.0), "测试 MJPEG 服务未收到连接"
        time.sleep(0.05)
        t0 = time.monotonic()
        src.stop()
        elapsed = time.monotonic() - t0
        # 若未主动关闭 response/client，会卡满 read=10s 或 wait(3000)=3s
        assert elapsed < 2.2
        assert not src.isRunning()
    finally:
        release_server.set()
        src.wait(1000)


def test_hevc_source_stop_during_start_aborts_immediately(monkeypatch):
    from tests._qt import get_qt_app
    from autopilot.inspector.stream import hevc_source as hs

    get_qt_app()
    entered_start = threading.Event()
    stopped_event = threading.Event()

    class _FakeHevcStream:
        def __init__(self, udid: str):
            self.udid = udid
            self.stop_calls = 0

        def start(self) -> None:
            entered_start.set()
            # 模拟 25s 阻塞启动；只有 stop() 被并发调用才会立即唤醒
            if not stopped_event.wait(timeout=15.0):
                raise RuntimeError("timed out waiting for stop")

        def stop(self) -> None:
            self.stop_calls += 1
            stopped_event.set()

        @staticmethod
        def read(_timeout: float):
            return None

        @staticmethod
        def health() -> bool:
            return False

    monkeypatch.setattr(hs, "create_video_decoder", lambda _codec: object())
    monkeypatch.setattr("autopilot.mobile.ios_hevc.IosHevcStream", _FakeHevcStream)

    src = hs.HevcScreenSource("UDID-HEVC-1")
    src.start()
    assert entered_start.wait(timeout=3.0)
    t0 = time.monotonic()
    src.stop()
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert not src.isRunning()


def test_mirror_panel_retains_still_running_qthread_until_finished(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from tests._qt import get_qt_app
    from autopilot.inspector.stream.base import ScreenSource
    from autopilot.inspector.stream import factory
    from autopilot.ui.widgets.mirror_panel import MirrorPanel

    app = get_qt_app()
    allow_exit = threading.Event()

    class _StubbornSource(ScreenSource):
        def stop(self) -> None:
            self._stop = True
            # 模拟底层阻塞导致 stop() 返回时 QThread 仍在运行
            self.wait(10)

        def run(self) -> None:
            allow_exit.wait(timeout=5.0)

    class _QuickSource(ScreenSource):
        def stop(self) -> None:
            self._stop = True
            self.wait(500)

        def run(self) -> None:
            while not self._stop:
                self.msleep(10)

    stubborn = _StubbornSource()
    quick = _QuickSource()

    panel = MirrorPanel()
    panel._source = stubborn
    stubborn.frame.connect(panel._on_frame)
    stubborn.failed.connect(panel._on_failed)
    stubborn.start()
    deadline = time.monotonic() + 2.0
    while not stubborn.isRunning() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stubborn.isRunning()

    monkeypatch.setattr(factory, "make_source", lambda _plat, _opts: quick)
    monkeypatch.setattr(factory, "describe_source", lambda _plat, _opts: "mjpeg")
    assert panel.swap_video("ios", {"mjpeg_url": "http://127.0.0.1:9100"}) is True
    # stubborn 仍在运行，必须保留在 _retiring_sources 中防止 Python GC 触发 qFatal
    assert stubborn in panel._retiring_sources

    allow_exit.set()
    assert stubborn.wait(2000)
    for _ in range(20):
        QApplication.processEvents()
        time.sleep(0.01)
    assert stubborn not in panel._retiring_sources

    panel.stop(blocking=True)
    quick.wait(1000)
    panel.close()
    _ = app


def test_scrcpy_fallback_rejects_shell_metacharacters():
    from autopilot.inspector.stream._scrcpy_core import ScrcpyCore

    core = ScrcpyCore("dummy.jar")
    core._control_sock = None
    fake_dev = MagicMock()
    core._device = fake_dev

    for payload in (
        "hi; rm -rf /sdcard/x",
        "a && id",
        "a | id",
        "$(whoami)",
        "`id`",
        "a > /tmp/pwn",
        "line1\nline2",
        "nul\x00byte",
    ):
        with pytest.raises(ValueError, match="shell 元字符"):
            core.text(payload)
        with pytest.raises(ValueError, match="shell 元字符"):
            core.set_clipboard(payload, paste=False)

    fake_dev.shell.assert_not_called()

    # 合法文本（含空格与中文剪贴板回退）正常放行
    core.text("hello world")
    assert fake_dev.shell.call_args_list[-1][0][0] == ["input", "text", "hello%sworld"]
    core.set_clipboard("安全中文123", paste=False)
    assert fake_dev.shell.call_args_list[-1][0][0] == [
        "am", "broadcast", "-a", "clipper.set", "-e", "text", "安全中文123"
    ]


def test_inspector_and_mirror_acquire_sticky_isolated_ports(monkeypatch):
    from autopilot.keywords.context import ExecutionContext
    from autopilot.runtime.device_runtime import reset_device_runtimes_for_tests
    from autopilot.ui.main_window.device import DeviceMixin

    reset_device_runtimes_for_tests()
    try:
        class _Host(DeviceMixin):
            pass

        host_a = _Host()
        ctx_a = ExecutionContext()
        rt_a = host_a._bind_sticky_mobile_ports(ctx_a, "IOS-DEV-A", "iOS")

        host_b = _Host()
        ctx_b = ExecutionContext()
        rt_b = host_b._bind_sticky_mobile_ports(ctx_b, "IOS-DEV-B", "iOS")

        assert rt_a is not None and rt_b is not None
        assert rt_a.ports.slot != rt_b.ports.slot
        assert ctx_a.get_var("__appium_port__") != ctx_b.get_var("__appium_port__")
        assert ctx_a.get_var("__wda_local_port__") != ctx_b.get_var("__wda_local_port__")
        assert ctx_a.get_var("__mjpeg_server_port__") != ctx_b.get_var("__mjpeg_server_port__")
        assert ctx_a.get_var("__go_ios_tunnel_info_port__") != ctx_b.get_var(
            "__go_ios_tunnel_info_port__"
        )
        assert ctx_a.get_var("__uia2_system_port__") != ctx_b.get_var("__uia2_system_port__")

        # 第二台设备的镜像 MJPEG URL 使用隔离端口（如 9101 而非硬编码 9100）
        host_b._inspect_ctx = ctx_b
        host_b._inspect_udid = "IOS-DEV-B"
        monkeypatch.setattr(
            "autopilot.mobile.ios_mirror_bootstrap.ensure_mjpeg_ready",
            lambda *_a, **_k: None,
        )
        monkeypatch.setattr(
            "autopilot.mobile.ios_mirror_bootstrap.mjpeg_alive",
            lambda _port: True,
        )
        opts = host_b._build_ios_mjpeg_mirror_opts()
        assert opts["mjpeg_url"] == f"http://127.0.0.1:{rt_b.ports.mjpeg_port}"
        assert rt_b.ports.mjpeg_port != 9100
    finally:
        reset_device_runtimes_for_tests()


def test_local_runner_stop_escalates_to_terminate_and_kill(tmp_path: Path):
    from autopilot.mgmt.local_runner import LocalRunnerProcess

    runner = LocalRunnerProcess()
    fake_proc = MagicMock()
    fake_proc.pid = 43210
    # poll() 一直返回 None，模拟子进程忽略 stop 文件且挂死
    fake_proc.poll.return_value = None
    fake_proc.wait.side_effect = subprocess.TimeoutExpired(cmd="runner", timeout=0.1)

    runner._proc = fake_proc
    runner._stop_path = tmp_path / "stop-test"

    with patch("autopilot.mgmt.local_runner.subprocess.run") as run_kill:
        assert runner.stop(timeout=0.1) is True

    fake_proc.terminate.assert_called_once()
    fake_proc.kill.assert_called_once()
    if sys.platform == "win32":
        run_kill.assert_called_once()
        assert "taskkill" in run_kill.call_args[0][0][0].lower()
    assert not runner.running


# ===========================================================================
# 3. Chain 3 AI Authoring (T4.1, T4.2, T4.3 — P0-07, P0-08, P1-06, P2-05)
# ===========================================================================


def test_chat_local_supports_native_anthropic_messages_api_and_claude5_temp(monkeypatch):
    from autopilot.authoring import llm_client as lc

    for key in (
        "AUTOPILOT_VISION_API_KEY",
        "AP_AI_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "QWEN_API_KEY",
        "DASHSCOPE_API_KEY",
        "AP_AI_BASE_URL",
        "AUTOPILOT_VISION_BASE_URL",
        "AP_AI_MODEL",
        "AP_AI_PLANNING_MODEL",
        "AP_AI_LOCATE_MODEL",
        "AUTOPILOT_PLATFORM_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")

    calls: list[dict] = []

    class _FakeResp:
        @staticmethod
        def raise_for_status() -> None:
            return None

        @staticmethod
        def json() -> dict:
            return {
                "id": "msg_1",
                "content": [
                    {"type": "thinking", "thinking": "internal"},
                    {"type": "text", "text": '{"done": true, "steps": []}'},
                ],
            }

    class _FakeHttpxClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, url: str, *, headers: dict, json: dict):
            calls.append({"url": url, "headers": dict(headers), "json": dict(json)})
            return _FakeResp()

    monkeypatch.setattr("httpx.Client", _FakeHttpxClient)

    # 1) Claude 4.5：走 /v1/messages，带 x-api-key、anthropic-version、顶层 system 及 temperature
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-4-5")
    out1 = lc.chat_local("测试 prompt")
    assert out1 == '{"done": true, "steps": []}'
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.anthropic.com/v1/messages"
    assert calls[0]["headers"]["x-api-key"] == "sk-ant-test-key"
    assert calls[0]["headers"]["anthropic-version"] == "2023-06-01"
    assert isinstance(calls[0]["json"]["system"], str)
    assert calls[0]["json"]["messages"] == [{"role": "user", "content": "测试 prompt"}]
    assert "temperature" in calls[0]["json"]

    # 2) Claude 5.x + base_url 以 /v1 结尾：不拼双 /v1，且省略 temperature
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.anthropic.local/v1")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-sonnet-5-20260501")
    out2 = lc.chat_local("测试 claude 5")
    assert out2 == '{"done": true, "steps": []}'
    assert calls[1]["url"] == "https://proxy.anthropic.local/v1/messages"
    assert "temperature" not in calls[1]["json"]


def test_try_page_nl_is_read_only_dry_run_without_bootstrap_or_live_exec(monkeypatch):
    from autopilot.authoring import agent as ag
    from autopilot.authoring.contract import AuthoringRequest, GeneratedStep
    from autopilot.keywords.context import ExecutionContext

    ids = {"mobile_app_start", "mobile_element_click"}
    monkeypatch.setattr(
        ag, "build_keyword_catalog", lambda _p: [{"id": k, "params": []} for k in ids]
    )
    monkeypatch.setattr(
        "autopilot.authoring.codegen.allowed_keyword_ids", lambda _p: frozenset(ids)
    )
    page = '[{"t":"Button","tx":"WLAN","l":"name::WLAN","ck":1}]'
    monkeypatch.setattr(
        ag,
        "capture_ui_context",
        lambda *_a, **_k: {"element_count": 1, "elements_text": page, "screen": "390x844"},
    )
    monkeypatch.setattr(
        ag,
        "capture_settled_ui_context",
        lambda *_a, **_k: {"element_count": 1, "elements_text": page, "screen": "390x844"},
    )

    live_exec_calls: list[str] = []

    def _forbid_live_exec(step: GeneratedStep, _ctx):
        live_exec_calls.append(step.keyword_id)
        raise AssertionError("try_page_nl 默认 dry-run 严禁调用真实 execute_keyword_step")

    monkeypatch.setattr(ag, "execute_keyword_step", _forbid_live_exec)

    def _chat(_prompt: str) -> str:
        return json.dumps(
            {
                "done": False,
                "steps": [
                    {
                        "keyword_id": "mobile_element_click",
                        "params": {"locator": "name::WLAN"},
                        "comment": "点击 WLAN",
                    }
                ],
            },
            ensure_ascii=False,
        )

    req = AuthoringRequest(
        natural_language="点击 WLAN",
        platform="ios",
        package_name="com.apple.Preferences",
        start_url="https://should-not-open.test",
    )
    draft = ag.try_page_nl(req, ctx=ExecutionContext(), chat=_chat)
    assert live_exec_calls == []
    assert [s.keyword_id for s in draft.steps] == ["mobile_element_click"]
    assert "mobile_app_start" not in [s.keyword_id for s in draft.steps]
    assert draft.mode == "try_page"
    assert draft.session_verified is False

    # 显式传入自定义 executor 时尊重调用方，但仍不执行 _bootstrap_start_step
    custom_seen: list[str] = []
    draft2 = ag.try_page_nl(
        req,
        ctx=ExecutionContext(),
        chat=_chat,
        executor=lambda step, _ctx: custom_seen.append(step.keyword_id),
    )
    assert custom_seen == ["mobile_element_click"]
    assert [s.keyword_id for s in draft2.steps] == ["mobile_element_click"]


def test_four_secret_leak_paths_closed_end_to_end(tmp_path: Path, monkeypatch):
    from autopilot.authoring import agent as ag
    from autopilot.authoring.codegen import save_draft_tc
    from autopilot.authoring.contract import AuthoringRequest, GeneratedStep
    from autopilot.authoring.nl_bootstrap import extract_nl_hints_via_llm
    from autopilot.authoring.secrets import (
        SECRET_PLACEHOLDER_PREFIX,
        collect_secret_map,
        extract_secrets,
    )
    from autopilot.authoring.turn_trace import read_authoring_trace
    from autopilot.keywords.context import ExecutionContext

    # Path 1: 扩展标签与 Bearer / sk- 遮罩，且不误伤正常 UI 描述
    nl_rich = (
        "设置 api_key: sk-proj-SecretKey123456，Authorization: Bearer BearerTok998877，"
        "Cookie: sid=CookieVal5566，密钥 MasterKey7788，验证码 654321"
    )
    masked_nl, smap = extract_secrets(nl_rich)
    for secret in (
        "sk-proj-SecretKey123456",
        "BearerTok998877",
        "sid=CookieVal5566",
        "MasterKey7788",
        "654321",
    ):
        assert secret in smap
        assert secret not in masked_nl

    benign_map = collect_secret_map("用 Bearer 登录后检查 cookie 是否存在并点击提交")
    assert benign_map == {}

    # Path 2: nl_bootstrap 在发送给 LLM 前遮罩敏感值，本地还原回 NlHints
    nl_boot_prompts: list[str] = []

    def _boot_chat(prompt: str) -> str:
        nl_boot_prompts.append(prompt)
        return json.dumps(
            {
                "platform": "web",
                "start_url": "https://login.example.test",
                "input_texts": ["alice", "__AP_SECRET_1__"],
            },
            ensure_ascii=False,
        )

    hints = extract_nl_hints_via_llm(
        "打开 https://login.example.test 输入账号 alice 和密钥 MyTopSecret2026",
        chat=_boot_chat,
    )
    assert len(nl_boot_prompts) == 1
    assert "MyTopSecret2026" not in nl_boot_prompts[0]
    assert SECRET_PLACEHOLDER_PREFIX in nl_boot_prompts[0]
    assert "MyTopSecret2026" in hints.input_texts

    # Path 3 & Path 4: resolve_planned_locators 收到遮罩后 elements_text；
    # nav_ledger / pruned / pending_transition / trace sidecar 绝不含明文，仅 .tc.yaml 落盘还原
    ids = {"mobile_app_start", "mobile_element_text_input", "mobile_back", "mobile_verify_element_visible"}
    monkeypatch.setattr(
        ag, "build_keyword_catalog", lambda _p: [{"id": k, "params": []} for k in ids]
    )
    monkeypatch.setattr(
        "autopilot.authoring.codegen.allowed_keyword_ids", lambda _p: frozenset(ids)
    )
    monkeypatch.setenv("AUTOPILOT_AUTHORING_DEEP_THINK", "1")

    # 页面上回显了已输入的明文密钥，验证 deepThink 定位 LLM 不会收到该明文
    pages = [
        '[{"t":"TextField","tx":"密钥框 MyTopSecret2026","l":"id::key_box","ed":1}]',
        '[{"t":"TextField","tx":"错误页","l":"id::wrong","ed":1}]',
        '[{"t":"TextField","tx":"密钥框","l":"id::key_box","ed":1}]',
    ]
    turn_idx = {"i": 0}

    def _cap(*_a, **_k):
        p = pages[min(turn_idx["i"], len(pages) - 1)]
        return {"element_count": 1, "elements_text": p, "screen": "390x844"}

    monkeypatch.setattr(ag, "capture_ui_context", _cap)
    monkeypatch.setattr(ag, "capture_settled_ui_context", _cap)

    all_llm_prompts: list[str] = []
    plan_replies = [
        # Turn 1: 输入密钥（随后切到错误页再回退，验证 pruned / trace / ledger 均无明文）
        {
            "done": False,
            "steps": [
                {
                    "keyword_id": "mobile_element_text_input",
                    "params": {"target": "不存在的提示触发deepThink", "locator": "id::key_box", "text": "__AP_SECRET_1__"},
                    "action_role": "navigate",
                    "comment": "输入密钥",
                }
            ],
        },
        # Turn 2: 回退裁剪上一分支（产生 turn_rec.pruned！）
        {
            "done": False,
            "steps": [
                {
                    "keyword_id": "mobile_back",
                    "params": {},
                    "action_role": "backtrack",
                }
            ],
        },
        # Turn 3: 正确输入并断言完成
        {
            "done": True,
            "title": "密钥校验",
            "steps": [
                {
                    "keyword_id": "mobile_element_text_input",
                    "params": {"locator": "id::key_box", "text": "__AP_SECRET_1__"},
                    "action_role": "support",
                },
                {
                    "keyword_id": "mobile_verify_element_visible",
                    "params": {"locator": "id::key_box"},
                    "action_role": "assert",
                },
            ],
        },
    ]
    plan_i = {"n": 0}

    def _agent_chat(prompt: str) -> str:
        all_llm_prompts.append(prompt)
        if '"matches"' in prompt:
            return '{"matches":[{"index":0,"locator":"id::key_box"}]}'
        idx = min(plan_i["n"], len(plan_replies) - 1)
        plan_i["n"] += 1
        return json.dumps(plan_replies[idx], ensure_ascii=False)

    executed_texts: list[str] = []

    def _exec(step: GeneratedStep, _ctx) -> None:
        if "text" in step.params:
            executed_texts.append(step.params["text"])
        if step.keyword_id == "mobile_element_text_input" and turn_idx["i"] == 0:
            turn_idx["i"] = 1
        elif step.keyword_id == "mobile_back":
            turn_idx["i"] = 2

    draft = ag.run_session_authoring(
        AuthoringRequest(
            natural_language="启动应用，输入密钥 MyTopSecret2026 并验证可见",
            platform="android",
            package_name="com.demo.app",
            input_texts=("MyTopSecret2026",),
        ),
        ctx=ExecutionContext(),
        chat=_agent_chat,
        executor=_exec,
    )

    # 所有发往 LLM 的 prompt（含 deepThink 定位与导航回灌）0 明文泄露
    assert all("MyTopSecret2026" not in p for p in all_llm_prompts)
    # 执行器拿到的是独立还原副本
    assert "MyTopSecret2026" in executed_texts
    # Draft 内存步骤与 decision_trace（含 pending_transition / pruned）保持遮罩占位符
    trace_blob = json.dumps(draft.decision_trace, ensure_ascii=False)
    assert "MyTopSecret2026" not in trace_blob
    assert all("MyTopSecret2026" not in json.dumps(s.to_dict(), ensure_ascii=False) for s in draft.steps)

    # 落盘：trace sidecar 保持遮罩，最终 .tc.yaml 还原可执行值
    tc_path = save_draft_tc(draft, tmp_path)
    saved_trace = read_authoring_trace(tc_path)
    assert saved_trace is not None
    assert "MyTopSecret2026" not in json.dumps(saved_trace, ensure_ascii=False)
    assert "MyTopSecret2026" in tc_path.read_text(encoding="utf-8")


def test_authoring_blocks_destructive_and_external_keywords():
    from autopilot.authoring.contract import is_authoring_blocked_keyword
    from autopilot.authoring.registry_catalog import allowed_keyword_ids

    blocked_kids = (
        "database_non_query",
        "database_non_query_FromFile",
        "database_executeNoneQueSQL",
        "database_executeNoneQueSQL_HIVE",
        "ftp_ftpclient_uploadFile",
        "hbase_del",
        "produceKafkaMsg",
        "http_get_download",
        "common_excel_delRow",
        "web_browser_killAll",
        "installAdbkeyboard",
        "mobile_app_reset",
    )
    by_plat = {
        plat: allowed_keyword_ids(plat)
        for plat in ("android", "ios", "web", "http")
    }
    for blocked_kid in blocked_kids:
        assert is_authoring_blocked_keyword(blocked_kid) is True
        for plat, ids in by_plat.items():
            assert blocked_kid not in ids, f"{blocked_kid} leaked into {plat} catalog"


def test_ai_authoring_dialog_accepts_on_save_before_or_without_trial_run(
    tmp_path: Path, monkeypatch
):
    from tests._qt import get_qt_app
    from autopilot.authoring.contract import AuthoringDraft, GeneratedStep
    from autopilot.authoring.gate import GateResult
    from autopilot.ui.widgets import ai_authoring_dialog as dlg_mod

    get_qt_app()
    events: list[str] = []
    out = tmp_path / "authored" / "case.tc.yaml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("type: testcase\n", encoding="utf-8")

    monkeypatch.setattr(dlg_mod, "save_draft_tc", lambda *_a, **_k: out)
    monkeypatch.setattr(dlg_mod, "record_gate_result", lambda *_a, **_k: None)

    # 1) 已通过验证无需试跑：直接 accept 关闭模态框
    dlg1 = dlg_mod.AiAuthoringDialog(
        None,
        project_dir=str(tmp_path),
        on_request_run=lambda p: events.append(f"run:{p}"),
    )
    dlg1._committed_draft = AuthoringDraft(
        title="ok",
        platform="web",
        steps=[GeneratedStep(keyword_id="web_element_click", params={})],
        mode="session",
        session_verified=True,
        goal_completed=True,
    )
    monkeypatch.setattr(
        dlg_mod,
        "assert_local_dry_run_passed",
        lambda *_a, **_k: GateResult(ok=True, message="ok", allow_upload=True),
    )
    monkeypatch.setattr(dlg1, "accept", lambda: events.append("accept1"))
    dlg1._on_save()
    assert events == ["accept1"]

    # 2) 未验证草稿点 Yes 试跑：先 accept 关闭模态框，再触发 on_request_run（不挡 F5）
    events.clear()
    dlg2 = dlg_mod.AiAuthoringDialog(
        None,
        project_dir=str(tmp_path),
        on_request_run=lambda p: events.append(f"run:{p}"),
    )
    dlg2._committed_draft = SimpleNamespace(
        session_verified=False, goal_completed=False, steps=[]
    )
    monkeypatch.setattr(
        dlg_mod,
        "assert_local_dry_run_passed",
        lambda *_a, **_k: GateResult(ok=True, message="need run", allow_upload=False),
    )
    monkeypatch.setattr(
        dlg_mod.QMessageBox,
        "question",
        lambda *_a, **_k: dlg_mod.QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(dlg2, "accept", lambda: events.append("accept2"))
    dlg2._on_save()
    assert events == ["accept2", f"run:{out}"]


# ===========================================================================
# 4. Autocheck --check Read-Only Mode & Dual-Repo Safety (T5.3 — P2-01)
# ===========================================================================


def _load_autocheck_module():
    path = Path(__file__).resolve().parents[1] / "skills" / "autopilot-lint" / "autocheck.py"
    spec = importlib.util.spec_from_file_location("autocheck_audit_wave_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_autocheck_skips_dual_repo_synced_paths_and_honors_check_only(
    tmp_path: Path, monkeypatch
):
    mod = _load_autocheck_module()

    synced_file = tmp_path / "autopilot" / "intent" / "synced_sample.py"
    synced_file.parent.mkdir(parents=True)
    raw_src = (
        "def helper(ctx):\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        return 0\n"
    )
    synced_file.write_text(raw_src, encoding="utf-8")

    ide_file = tmp_path / "autopilot" / "ui" / "ide_only_sample.py"
    ide_file.parent.mkdir(parents=True)
    ide_file.write_text(raw_src, encoding="utf-8")

    xml_dir = tmp_path / "autopilot" / "metadata" / "keyword_defs"
    xml_dir.mkdir(parents=True)
    ide_xml = xml_dir / "mobile.xml"
    ide_xml.write_text("<root><tag></tag></root>\n", encoding="utf-8")
    synced_xml = xml_dir / "http.xml"
    synced_xml.write_text("<root><tag></tag></root>\n", encoding="utf-8")

    monkeypatch.setattr(mod, "ROOT", str(tmp_path))
    monkeypatch.setattr(mod, "SRC_GLOB", str(tmp_path / "autopilot" / "**" / "*.py"))
    monkeypatch.setattr(mod, "TEST_GLOB", str(tmp_path / "tests" / "*.py"))
    monkeypatch.setattr(mod, "XML_GLOB", str(xml_dir / "*.xml"))

    # 1) check_only=True（对应 --check）：任何文件都不写盘
    assert mod.fix_unused_ctx_and_except(check_only=True, fix_synced=False) == 1
    assert mod.fix_xml_empty_tags(check_only=True, fix_synced=False) == 1
    assert ide_file.read_text(encoding="utf-8") == raw_src
    assert synced_file.read_text(encoding="utf-8") == raw_src
    assert ide_xml.read_text(encoding="utf-8") == "<root><tag></tag></root>\n"

    # 2) 默认自修（fix_synced=False）：仅修 IDE 独占文件，严格跳过双仓同步路径
    assert mod.fix_unused_ctx_and_except(check_only=False, fix_synced=False) == 1
    assert mod.fix_xml_empty_tags(check_only=False, fix_synced=False) == 1
    assert "(_ctx)" in ide_file.read_text(encoding="utf-8")
    assert "PyBroadException" in ide_file.read_text(encoding="utf-8")
    assert "<tag/>" in ide_xml.read_text(encoding="utf-8")
    # 双仓字节同步文件一字未改！
    assert synced_file.read_text(encoding="utf-8") == raw_src
    assert synced_xml.read_text(encoding="utf-8") == "<root><tag></tag></root>\n"

    # 3) 显式 fix_synced=True 时才允许修改同步文件
    assert mod.fix_unused_ctx_and_except(check_only=False, fix_synced=True) == 1
    assert "(_ctx)" in synced_file.read_text(encoding="utf-8")
