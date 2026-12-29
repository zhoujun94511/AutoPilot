"""Tests for autopilot.runtime.crash_report."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import TracebackType

import pytest

from autopilot.runtime.crash_report import (
    MAX_CRASH_REPORTS,
    install_crash_handler,
    redact_secrets,
    uninstall_crash_handler,
    write_crash_report,
)


def _capture_exc(exc: BaseException) -> tuple[type[BaseException], BaseException, TracebackType | None]:
    try:
        raise exc
    except BaseException:
        exc_type, exc_value, exc_tb = sys.exc_info()
        assert exc_type is not None and exc_value is not None
        return exc_type, exc_value, exc_tb


def test_redact_secrets_masks_tokens_and_credentials() -> None:
    raw = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig\n"
        "token=ap_pat_demo1234567890_xyz\n"
        "url=https://example.test/login?password=superSecret99&api_key=key_abc123\n"
        'payload={"secret": "top-secret-val", "api_key": "k-987654"}\n'
        "safe_field=hello_world"
    )
    redacted = redact_secrets(raw)

    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "Bearer [REDACTED]" in redacted
    assert "ap_pat_demo1234567890_xyz" not in redacted
    assert "[REDACTED_PAT]" in redacted
    assert "superSecret99" not in redacted
    assert "key_abc123" not in redacted
    assert "top-secret-val" not in redacted
    assert "k-987654" not in redacted
    assert "password=[REDACTED]" in redacted
    assert "api_key=[REDACTED]" in redacted
    assert "safe_field=hello_world" in redacted


def test_write_crash_report_creates_redacted_json(tmp_path: Path) -> None:
    exc_type, exc_value, exc_tb = _capture_exc(
        RuntimeError("auth failed for Bearer tok_live_999 with password=my_pass and ap_pat_abc123")
    )
    report_path = write_crash_report(exc_type, exc_value, exc_tb, crash_dir=tmp_path)

    assert report_path.is_file()
    assert report_path.parent == tmp_path
    data = json.loads(report_path.read_text(encoding="utf-8"))

    for key in ("timestamp", "platform", "python_version", "exception_type", "message", "traceback"):
        assert key in data
        assert isinstance(data[key], str)
        assert data[key]

    assert data["exception_type"] == "RuntimeError"
    assert "tok_live_999" not in data["message"]
    assert "my_pass" not in data["message"]
    assert "ap_pat_abc123" not in data["message"]
    assert "tok_live_999" not in data["traceback"]
    assert "my_pass" not in data["traceback"]
    assert "ap_pat_abc123" not in data["traceback"]


def test_write_crash_report_prunes_beyond_limit(tmp_path: Path) -> None:
    created: list[Path] = []
    base_time = 1_700_000_000
    for idx in range(MAX_CRASH_REPORTS + 5):
        exc_type, exc_value, exc_tb = _capture_exc(ValueError(f"boom-{idx}"))
        report = write_crash_report(exc_type, exc_value, exc_tb, crash_dir=tmp_path)
        os.utime(report, (base_time + idx, base_time + idx))
        created.append(report)

    remaining = sorted(tmp_path.glob("crash_*.json"))
    assert len(remaining) == MAX_CRASH_REPORTS
    # Oldest 5 should have been pruned; newest 20 should remain
    for old_path in created[:5]:
        assert not old_path.exists()
    for kept_path in created[5:]:
        assert kept_path.exists()


def test_install_crash_handler_wraps_excepthook_nondestructively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prev_calls: list[tuple[type[BaseException], BaseException, TracebackType | None]] = []

    def fake_prev_hook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        prev_calls.append((exc_type, exc_value, exc_tb))

    monkeypatch.setattr(sys, "excepthook", fake_prev_hook)
    try:
        installed_dir = install_crash_handler(crash_dir=tmp_path, enable_faulthandler=True)
        assert installed_dir == tmp_path
        assert sys.excepthook is not fake_prev_hook

        exc_type, exc_value, exc_tb = _capture_exc(KeyError("secret=hidden_val"))
        sys.excepthook(exc_type, exc_value, exc_tb)

        assert len(prev_calls) == 1
        assert prev_calls[0][0] is KeyError

        reports = list(tmp_path.glob("crash_*.json"))
        assert len(reports) == 1
        payload = json.loads(reports[0].read_text(encoding="utf-8"))
        assert "hidden_val" not in payload["message"]

        # KeyboardInterrupt should delegate without creating an extra crash report
        kb_type, kb_val, kb_tb = _capture_exc(KeyboardInterrupt())
        sys.excepthook(kb_type, kb_val, kb_tb)
        assert len(prev_calls) == 2
        assert len(list(tmp_path.glob("crash_*.json"))) == 1
    finally:
        uninstall_crash_handler()
        assert sys.excepthook is fake_prev_hook
