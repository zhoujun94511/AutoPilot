"""Round-2 audit low-severity hardening unit tests."""

from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from autopilot.engine.executor import Executor
from autopilot.engine.suite import SuiteResult
from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.http.client import _redact_url
from autopilot.keywords.http.mock_server import MAX_CONTENT_LENGTH, MockServer
from autopilot.keywords.http.session import proxy_to_url
from autopilot.mgmt import auth_api, logical_import
from autopilot.mgmt.client import MgmtClientError
from autopilot.mgmt.local_runner import LocalRunnerProcess, _sanitize_runner_filename
from autopilot.model.testcase import ParamValue, Step
from autopilot.report.html_report import ReportMeta, write_report
from autopilot.runtime import crash_report, settings


# 1. HTTP URL redaction & proxy password percent-encoding
def test_redact_url_masks_sensitive_query_and_userinfo() -> None:
    raw = (
        "https://alice:s3cr3t@api.example.com:8443/v1/items"
        "?page=2&token=tok_123&api_key=key_456&password=pw789&sig=abc&keep=ok#frag"
    )
    redacted = _redact_url(raw)
    assert "s3cr3t" not in redacted
    assert "tok_123" not in redacted
    assert "key_456" not in redacted
    assert "pw789" not in redacted
    assert "sig=abc" not in redacted
    assert "alice:REDACTED@api.example.com:8443" in redacted
    assert "page=2" in redacted
    assert "keep=ok" in redacted
    assert "#frag" in redacted

    # Non-sensitive URL stays untouched
    clean = "https://api.example.com/v1/items?page=1&sort=asc"
    assert _redact_url(clean) == clean


def test_proxy_to_url_percent_encodes_credentials() -> None:
    url = proxy_to_url(
        {
            "host": "proxy.internal",
            "port": "8080",
            "user": "alice@corp",
            "password": "p@ss:w#rd%1/2",
        }
    )
    assert url == "http://alice%40corp:p%40ss%3Aw%23rd%251%2F2@proxy.internal:8080"


# 2. Crash report threading.excepthook & quoted/bearer KV redaction
def test_crash_report_redact_quoted_and_bearer_values() -> None:
    raw = (
        'password="my secret with spaces" '
        "api_key='Bearer tok.part.two' "
        'secret="basic dXNlcjpwYXNz" '
        "safe=hello"
    )
    redacted = crash_report.redact_secrets(raw)
    assert "my secret with spaces" not in redacted
    assert "tok.part.two" not in redacted
    assert "dXNlcjpwYXNz" not in redacted
    assert 'password="[REDACTED]"' in redacted
    assert "api_key='[REDACTED]'" in redacted
    assert 'secret="[REDACTED]"' in redacted
    assert "safe=hello" in redacted


def test_crash_handler_captures_worker_thread_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_thread_calls: list[threading.ExceptHookArgs] = []

    def fake_prev_thread_hook(args: threading.ExceptHookArgs) -> None:
        prev_thread_calls.append(args)

    monkeypatch.setattr(threading, "excepthook", fake_prev_thread_hook)
    try:
        crash_report.install_crash_handler(crash_dir=tmp_path, enable_faulthandler=False)
        assert threading.excepthook is not fake_prev_thread_hook

        def _boom() -> None:
            raise RuntimeError('worker failed token="secret worker token"')

        t = threading.Thread(target=_boom)
        t.start()
        t.join(timeout=5)

        assert len(prev_thread_calls) == 1
        reports = list(tmp_path.glob("crash_*.json"))
        assert len(reports) == 1
        payload = json.loads(reports[0].read_text(encoding="utf-8"))
        assert payload["exception_type"] == "RuntimeError"
        assert "secret worker token" not in payload["message"]
    finally:
        crash_report.uninstall_crash_handler()
        assert threading.excepthook is fake_prev_thread_hook


# 3. Loop cycle_times upper bound
def test_loop_cycle_times_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AP_MAX_CYCLE_TIMES", "50")
    ex = Executor(context=ExecutionContext())
    ok_step = Step(keyword_id="keyword_loop_start", params=[ParamValue("cycle_times", "50")])
    assert len(ex._iter_datapool(ok_step)) == 50

    bad_step = Step(keyword_id="keyword_loop_start", params=[ParamValue("cycle_times", "51")])
    with pytest.raises(ValueError, match="AP_MAX_CYCLE_TIMES"):
        ex._iter_datapool(bad_step)

    # Invalid env value falls back to default cap (100000)
    monkeypatch.setenv("AP_MAX_CYCLE_TIMES", "not-a-number")
    huge_step = Step(keyword_id="keyword_loop_start", params=[ParamValue("cycle_times", "100001")])
    with pytest.raises(ValueError, match="100000"):
        ex._iter_datapool(huge_step)


# 4. Mock server Content-Length validation
def _raw_http_status(port: int, raw_request: bytes) -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(raw_request)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    first_line = raw.split(b"\r\n", 1)[0].decode("ascii", "replace")
    status = int(first_line.split()[1])
    return status, raw


def test_mock_server_content_length_validation() -> None:
    srv = MockServer().start()
    try:
        srv.set_stub("/ping", 200, "pong")
        port = srv.port
        assert port is not None

        st_invalid, _ = _raw_http_status(
            port,
            b"POST /ping HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: abc\r\nConnection: close\r\n\r\n",
        )
        assert st_invalid == 400

        st_neg, _ = _raw_http_status(
            port,
            b"POST /ping HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -5\r\nConnection: close\r\n\r\n",
        )
        assert st_neg == 400

        too_big = MAX_CONTENT_LENGTH + 1
        st_large, _ = _raw_http_status(
            port,
            f"POST /ping HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {too_big}\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            ),
        )
        assert st_large == 413

        # Server still healthy for valid requests afterwards
        st_ok, body = _raw_http_status(
            port,
            b"POST /ping HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi",
        )
        assert st_ok == 200
        assert b"pong" in body
        assert srv.get_received("/ping") == "hi"
    finally:
        srv.stop()


# 5. Atomic HTML report write
def test_html_report_atomic_write_cleans_temp_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = SuiteResult(name="atomic-suite")
    target = tmp_path / "report.html"
    target.write_text("OLD_CONTENT", encoding="utf-8")

    def boom_replace(src: str, dst: str) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        write_report(suite, str(target), meta=ReportMeta(project_dir=str(tmp_path)), write_latest=False)

    # Original file untouched and no lingering temp files
    assert target.read_text(encoding="utf-8") == "OLD_CONTENT"
    assert list(tmp_path.glob(".report-*.tmp")) == []


def test_html_report_atomic_write_success(tmp_path: Path) -> None:
    suite = SuiteResult(name="atomic-ok")
    target = tmp_path / "reports" / "out.html"
    write_report(suite, str(target), meta=ReportMeta(project_dir=str(tmp_path)), write_latest=True)
    assert target.is_file()
    assert (tmp_path / "autopilot_report_latest.html").is_file()
    assert "atomic-ok" in target.read_text(encoding="utf-8")
    assert list(target.parent.glob(".report-*.tmp")) == []


# 6. auth_api._is_unauthorized precision & ensure_user_session cleanup
def test_auth_api_is_unauthorized_precision() -> None:
    assert auth_api._is_unauthorized(MgmtClientError("denied", status_code=401)) is True
    assert auth_api._is_unauthorized(MgmtClientError("HTTP 401 token expired")) is True
    assert auth_api._is_unauthorized(MgmtClientError("request failed: 401")) is True
    assert auth_api._is_unauthorized(MgmtClientError("Unauthorized")) is True
    assert auth_api._is_unauthorized(MgmtClientError("登录已失效")) is True

    # Must NOT match substrings like 4017 or non-401 structured status codes
    assert auth_api._is_unauthorized(MgmtClientError("port 4017 unreachable")) is False
    assert auth_api._is_unauthorized(MgmtClientError("trace 14019 failed")) is False
    assert auth_api._is_unauthorized(MgmtClientError("upstream 401", status_code=500)) is False


def test_ensure_user_session_closes_client_on_non_mgmt_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUTOPILOT_CONFIG_DIR", str(tmp_path))
    settings.invalidate_secret_cache()
    monkeypatch.setattr(settings, "mc_server_url", lambda: "http://127.0.0.1:8000")
    monkeypatch.setattr(settings, "mc_jwt", lambda: "jwt-123")
    monkeypatch.setattr(settings, "mc_username", lambda: "alice")
    monkeypatch.setattr(settings, "mc_password", lambda: "")
    monkeypatch.setattr(settings, "mc_refresh", lambda: "")
    monkeypatch.setattr(settings, "mc_api_token", lambda: "")

    fake_client = MagicMock()
    fake_client.me.side_effect = RuntimeError("unexpected boom")

    monkeypatch.setattr(auth_api, "MgmtClient", lambda *_a, **_k: fake_client)
    with pytest.raises(RuntimeError, match="unexpected boom"):
        auth_api.ensure_user_session()

    fake_client.close.assert_called_once()


# 7. local_runner runner_id filename sanitization
def test_local_runner_id_filename_sanitization() -> None:
    assert _sanitize_runner_filename("ide-test_1.0") == "ide-test_1.0"
    assert _sanitize_runner_filename("host/a:b c") == "host_a_b_c"

    with pytest.raises(ValueError, match="runner_id"):
        _sanitize_runner_filename("../escape")
    with pytest.raises(ValueError, match="runner_id"):
        _sanitize_runner_filename("foo..bar")
    with pytest.raises(ValueError, match="runner_id"):
        _sanitize_runner_filename("///")

    proc = LocalRunnerProcess()
    with patch("builtins.__import__", return_value=MagicMock()):
        with pytest.raises(ValueError, match="runner_id"):
            proc.start("http://127.0.0.1:8000", "tok", runner_id="../evil")


# 8. settings.mc_is_logged_in() in-process cache
def test_settings_mc_is_logged_in_caches_and_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUTOPILOT_CONFIG_DIR", str(tmp_path))
    settings.invalidate_secret_cache()

    calls = 0

    def counting_keyring_get(kind: str) -> str | None:
        nonlocal calls
        calls += 1
        return "cached-jwt" if kind == "jwt" else None

    monkeypatch.setattr(settings, "_secret_keyring_get", counting_keyring_get)
    monkeypatch.setattr(settings, "_secret_keyring_store", lambda _k, _v: False)

    assert settings.mc_is_logged_in() is True
    assert settings.mc_is_logged_in() is True
    assert settings.mc_jwt() == "cached-jwt"
    assert calls == 1  # subsequent calls served from in-process cache

    # clear_mc_session invalidates cache and clears jwt
    monkeypatch.setattr(settings, "_secret_keyring_get", lambda _k: None)
    settings.clear_mc_session()
    assert settings.mc_is_logged_in() is False

    # set_mc_jwt writes through so mc_is_logged_in immediately reflects True
    settings.set_mc_jwt("fresh-jwt")
    assert settings.mc_is_logged_in() is True
    assert settings.mc_jwt() == "fresh-jwt"


# 9. logical_import._existing_drafts OSError resilience
def test_logical_import_existing_drafts_tolerates_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    good = tmp_path / "good.tc.yaml"
    good.write_text("project_id: p1\nlogical_case_id: lc-1\n", encoding="utf-8")
    bad = tmp_path / "bad.tc.yaml"
    bad.write_text("project_id: p1\nlogical_case_id: lc-2\n", encoding="utf-8")

    orig_read_text = Path.read_text

    def flaky_read_text(self: Path, *args, **kwargs) -> str:
        if self.name == "bad.tc.yaml":
            raise PermissionError("access denied")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)

    with caplog.at_level("WARNING", logger=logical_import.__name__):
        paths, duplicates = logical_import._existing_drafts(tmp_path)

    assert ("p1", "lc-1") in paths
    assert paths[("p1", "lc-1")] == good
    assert ("p1", "lc-2") not in paths
    assert duplicates == {}
    assert any("bad.tc.yaml" in rec.message for rec in caplog.records)
