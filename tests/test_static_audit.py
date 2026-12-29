"""静态代码走查门禁 tools/static_audit.py 单元测试与全仓严格校验。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_static_audit():
    script = REPO_ROOT / "tools" / "static_audit.py"
    spec = importlib.util.spec_from_file_location("_ide_static_audit_test", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_minimal_valid_repo(root: Path) -> None:
    (root / "autopilot" / "engine").mkdir(parents=True)
    (root / "autopilot" / "ui").mkdir(parents=True)
    (root / "autopilot" / "mgmt").mkdir(parents=True)
    (root / "autopilot" / "keywords").mkdir(parents=True)
    (root / "autopilot" / "metadata" / "keyword_defs").mkdir(parents=True)
    (root / "contracts" / "jsonschema").mkdir(parents=True)

    (root / "autopilot" / "__init__.py").write_text('__version__ = "0.2.0"\n', encoding="utf-8")
    (root / "autopilot" / "engine" / "__init__.py").write_text("", encoding="utf-8")
    (root / "autopilot" / "ui" / "__init__.py").write_text("", encoding="utf-8")
    (root / "autopilot" / "mgmt" / "pack.py").write_text(
        '_EXCLUDED_FILENAMES = {"_authoring_release.json", "_authoring_trace.json"}\n'
        'def _ok(fn: str) -> bool:\n'
        '    return not (fn.startswith(".") or fn.endswith(".authoring.trace.json") or os.path.islink(fn))\n',
        encoding="utf-8",
    )
    (root / "autopilot" / "mgmt" / "manifest.py").write_text(
        'from .pack import _EXCLUDED_FILENAMES\n'
        'def _ok(fn: str) -> bool:\n'
        '    return not (fn.startswith(".") or fn.endswith(".authoring.trace.json") or os.path.islink(fn))\n',
        encoding="utf-8",
    )

    mod = _load_static_audit()
    kw_entries = "\n".join(
        f'  <keyword id="{kid}" risk_level="irreversible"><name>{kid}</name></keyword>'
        for kid in sorted(mod.REQUIRED_IRREVERSIBLE_KEYWORDS)
    )
    (root / "autopilot" / "metadata" / "keyword_defs" / "core.xml").write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<root>\n{kw_entries}\n</root>\n',
        encoding="utf-8",
    )
    (root / "contracts" / "VERSION").write_text("0.2.0\n", encoding="utf-8")
    (root / "contracts" / "runtime_contract.json").write_text(
        json.dumps({"runtime_version": "0.2.0", "capabilities": ["result_json_v1"]}),
        encoding="utf-8",
    )
    (root / "contracts" / "jsonschema" / "result.v1.json").write_text('{"type": "object"}\n', encoding="utf-8")


def test_live_repo_passes_strict_static_audit(capsys) -> None:
    mod = _load_static_audit()
    rc = mod.main(["--root", str(REPO_ROOT), "--strict", "--json"])
    out = capsys.readouterr().out
    report = json.loads(out)
    assert rc == 0, f"STRICT hits found: {report['findings']}"
    assert report["strict_hits"] == 0
    assert report["counts"]["python"] > 300


def test_static_audit_catches_ast_layer_security_and_contract_violations(tmp_path: Path) -> None:
    mod = _load_static_audit()
    _seed_minimal_valid_repo(tmp_path)

    # 1. 基线干净工程 0 STRICT
    by_cat, _ = mod.collect_findings(tmp_path, skip_dual_repo=True)
    strict_hits = sum(len(by_cat.get(c, [])) for c in mod._STRICT_FAIL_CATEGORIES)
    assert strict_hits == 0, f"Expected clean baseline, got: {dict(by_cat)}"

    # 2. 注入各类违规：跨仓导入、执行层引入 PyQt6/UI、越界相对导入、不可达代码、extractall、shell=True、kill-server、Unix killpg、密钥
    aws_key = "AKIA" + "1234567890ABCDEF"
    (tmp_path / "autopilot" / "engine" / "bad_mod.py").write_text(
        "import os\n"
        "import subprocess\n"
        "import zipfile\n"
        "import autopilot_platform\n"
        "from PyQt6 import QtWidgets\n"
        "from ....nowhere import missing\n"
        f"LEAKED = '{aws_key}'\n"
        "def run_bad(zf: zipfile.ZipFile, pid: int) -> None:\n"
        "    zf.extractall('/tmp/out')\n"
        "    subprocess.run('echo hi', shell=True)\n"
        "    subprocess.run(['adb', 'kill-server'])\n"
        "    os.killpg(pid, 9)\n"
        "    return\n"
        "    x = 1\n",
        encoding="utf-8",
    )
    # 3. 破坏公开契约 semver 与高危关键字 risk_level
    (tmp_path / "contracts" / "runtime_contract.json").write_text(
        json.dumps({"runtime_version": "0.2.0-vendored", "capabilities": ["x"]}),
        encoding="utf-8",
    )
    (tmp_path / "autopilot" / "metadata" / "keyword_defs" / "dup.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?><root><keyword id="http_delete"/></root>',
        encoding="utf-8",
    )

    by_cat, _ = mod.collect_findings(tmp_path, skip_dual_repo=True)
    expected_cats = {
        "CROSS_REPO_IMPORT",
        "LAYER_BOUNDARY",
        "BAD_RELATIVE_IMPORT",
        "UNSAFE_ZIP_EXTRACT",
        "SUBPROCESS_SHELL",
        "ADB_KILL_SERVER",
        "HOST_UNIX",
        "UNREACHABLE",
        "SECRET",
        "CONTRACT_IDENTITY",
        "KEYWORD_METADATA",
    }
    missing = expected_cats - set(by_cat.keys())
    assert not missing, f"Missed expected categories: {missing}; got {list(by_cat.keys())}"
    assert mod.main(["--root", str(tmp_path), "--skip-dual-repo", "--strict"]) == 1
