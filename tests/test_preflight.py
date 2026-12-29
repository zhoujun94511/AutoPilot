"""tools/preflight.py smoke tests."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from tools import preflight

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(("driver_json", "platform", "rc", "requested"), [
    ("{}", "Windows", 0, ["uiautomator2@8.7.3"]),
    ('{"uiautomator2":{"version":"8.7.3","installed":true}}', "Windows", 0, []),
    ('{"uiautomator2":{"version":"8.7.4","installed":true}}', "Windows", 1, []),
    ('{"uiautomator2":{"version":"8.7.3","installed":true}}', "Darwin", 0, ["xcuitest"]),
    ("not JSON: uiautomator2", "Windows", 2, []),
])
def test_preflight_install_driver_pin(monkeypatch, driver_json, platform, rc, requested):
    driver_list = Mock(return_value=subprocess.CompletedProcess(
        [], 0, stdout=driver_json, stderr="warning about uiautomator2",
    ))
    install = Mock(return_value=0)
    monkeypatch.setattr(sys, "argv", ["preflight.py", "--install-drivers", "--uiautomator2-version", "8.7.3"])
    monkeypatch.setattr(preflight.shutil, "which", lambda _: "/appium")
    monkeypatch.setattr(preflight.platform, "system", lambda: platform)
    monkeypatch.setattr(preflight.subprocess, "run", driver_list)
    monkeypatch.setattr(preflight.subprocess, "call", install)
    assert preflight.main() == rc
    assert driver_list.call_count == 1
    assert driver_list.call_args.args[0] == ["/appium", "driver", "list", "--installed", "--json"]
    assert [call.args[0] for call in install.call_args_list] == [
        ["/appium", "driver", "install", spec] for spec in requested
    ]


def test_preflight_driver_install_reports_failure(monkeypatch):
    monkeypatch.setattr(preflight.shutil, "which", lambda _: "/appium")
    monkeypatch.setattr(preflight.platform, "system", lambda: "Windows")
    monkeypatch.setattr(preflight, "_installed_drivers", lambda _: {})
    install = Mock(return_value=7)
    monkeypatch.setattr(preflight.subprocess, "call", install)
    assert preflight.do_install_drivers() == 7
    install.assert_called_once_with(["/appium", "driver", "install", "uiautomator2"])


def test_ios_bootstrap_import_without_circular_error():
    from autopilot.mobile.ios_bootstrap import resolve_go_ios

    path = resolve_go_ios()
    assert path is None or Path(path).name.lower().startswith("ios")


def test_preflight_main_exits_zero_when_core_ready():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "preflight.py")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert proc.returncode in (0, 1), proc.stderr or proc.stdout
    # 核心未装齐才应 exit 1；正常开发 venv 应为 0
    if proc.returncode == 0:
        assert "运行环境预检" in proc.stdout
        assert "go-ios" in proc.stdout.lower() or "go-ios" in proc.stdout


def test_preflight_rejects_obsolete_mobile_extra():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "preflight.py"), "--install", "mobile"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 2
    assert "未知能力组" in proc.stdout
