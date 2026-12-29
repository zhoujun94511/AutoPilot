# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller spec for AutoPilot Desktop IDE.

Build with:
    python deploy/pyinstaller/build.py
or directly:
    pyinstaller --noconfirm deploy/pyinstaller/autopilot.spec
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

block_cipher = None

REPO_ROOT = Path(SPECPATH).resolve().parents[1]
ENTRY_SCRIPT = str(REPO_ROOT / "run.py")
ONEFILE = os.environ.get("AUTOPILOT_ONEFILE", "").strip().lower() in {"1", "true", "yes"}


def _collect_datas() -> list[tuple[str, str]]:
    datas: list[tuple[str, str]] = []

    # Keyword definition XML metadata
    keyword_defs = REPO_ROOT / "autopilot" / "metadata" / "keyword_defs"
    if keyword_defs.is_dir():
        for xml_file in sorted(keyword_defs.glob("*.xml")):
            datas.append((str(xml_file), "autopilot/metadata/keyword_defs"))

    # Contract JSON schemas and metadata
    schema_dir = REPO_ROOT / "contracts" / "jsonschema"
    if schema_dir.is_dir():
        for schema_file in sorted(schema_dir.glob("*.json")):
            datas.append((str(schema_file), "contracts/jsonschema"))

    contracts_dir = REPO_ROOT / "contracts"
    for contract_name in ("runtime_contract.json", "mgmt_client_ops.json", "VERSION"):
        contract_file = contracts_dir / contract_name
        if contract_file.is_file():
            datas.append((str(contract_file), "contracts"))

    # QSS stylesheets / themes (if any exist under autopilot/ui)
    ui_dir = REPO_ROOT / "autopilot" / "ui"
    if ui_dir.is_dir():
        for qss_file in sorted(ui_dir.rglob("*.qss")):
            rel_parent = qss_file.relative_to(REPO_ROOT).parent.as_posix()
            datas.append((str(qss_file), rel_parent))

    # Branding icons (optional; exported by tools/export_icon.py)
    branding_dir = REPO_ROOT / "resources" / "branding"
    if branding_dir.is_dir():
        for asset in sorted(branding_dir.iterdir()):
            if asset.is_file():
                datas.append((str(asset), "resources/branding"))

    return datas


def _resolve_icon() -> str | None:
    branding_dir = REPO_ROOT / "resources" / "branding"
    if sys.platform == "win32":
        candidate = branding_dir / "autopilot.ico"
    elif sys.platform == "darwin":
        candidate = branding_dir / "autopilot.icns"
    else:
        candidate = branding_dir / "autopilot.png"
    return str(candidate) if candidate.is_file() else None


HIDDEN_IMPORTS = [
    # PyQt6 runtime modules
    "PyQt6.QtCore",
    "PyQt6.QtGui",
    "PyQt6.QtWidgets",
    "PyQt6.QtNetwork",
    "PyQt6.QtSvg",
    "PyQt6.sip",
    # AutoPilot entry & runtime modules
    "autopilot.app",
    "autopilot.app.application",
    "autopilot.runtime.crash_report",
    "autopilot.runtime.env_file",
    "autopilot.runtime.platform_url",
    # Dynamic / C-extension dependencies
    "lxml",
    "lxml._elementpath",
    "lxml.etree",
    "yaml",
    "httpx",
    "jsonpath_ng",
    "jinja2",
    "openpyxl",
    "cryptography",
    "jsonschema",
]

EXCLUDES = [
    "tkinter",
    "matplotlib",
    "scipy",
    "IPython",
    "notebook",
]

a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=_collect_datas(),
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
app_icon = _resolve_icon()

if ONEFILE:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="AutoPilot",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        icon=app_icon,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="AutoPilot",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        icon=app_icon,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="AutoPilot",
    )

if sys.platform == "darwin":
    app = BUNDLE(
        exe if ONEFILE else coll,
        name="AutoPilot.app",
        icon=app_icon,
        bundle_identifier="com.autopilot.ide",
    )
