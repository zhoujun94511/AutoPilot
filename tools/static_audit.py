#!/usr/bin/env python3
"""AutoPilot IDE 静态代码检查与架构走查（参照 Peregrine static_audit 设计）。

检查仓库根下的 IDE 桌面壳、执行编排核、关键字栈、无头 Runner、工具脚本与公开契约：
- 语法与死代码：Python AST 语法、return/raise/break/continue 后的不可达代码、错误相对导入
- 双仓软耦合禁区：禁止直接静态 import autopilot_platform / managementconsole
- 分层边界：无 GUI 执行层（engine/keywords/runtime/model/runner/intent/report/metadata）禁止引入 autopilot.ui 或 PyQt6
- 安全防线：禁止业务代码裸调 ZipFile.extractall（须走 safe_extractall）、禁止 subprocess shell=True、禁止 adb kill-server、疑似硬编码密钥扫描
- 主机兼容：Unix 进程组 API（os.killpg / os.getpgid）调用附近须有 Windows 分支保护
- 关键字与制品契约：keyword_defs/*.xml 合法性、重复关键字 ID、高危关键字 irreversible 标记、Android/iOS 专属关键字平台声明、制品打包排除敏感 trace/.env
- 公开契约与双仓同构：contracts/VERSION 与 runtime_contract.json canonical semver、JSON Schema 合法性；兄弟仓存在时联动校验双仓契约门禁

默认不把已知存量观察项当成 --strict 失败：超长文件、受保护符号导入、未使用局部变量、外层遮蔽、宽泛 except。
这些仍会打印出来，便于提交前查阅。

Usage:
  .venv/Scripts/python.exe tools/static_audit.py
  .venv/Scripts/python.exe tools/static_audit.py --strict
  .venv/Scripts/python.exe tools/static_audit.py --include-tests --show-broad-except
  .venv/Scripts/python.exe tools/static_audit.py --json
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
SKIP_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".local",
    ".run",
    "build",
    "dist",
    "referencedata",
    "reverse",
    ".agents",
    ".cursor",
    ".idea",
    ".pytest_cache",
    ".ruff_cache",
}
SKIP_REL_PREFIXES = (
    "docs/provenance/",
    "resources/",
)

LINE_WARN_THRESHOLD = 800
LINE_LONG_THRESHOLD = 1000

# 无 GUI 执行核与无头 Runner 层：严禁依赖 PyQt6 或桌面 UI 包
HEADLESS_PACKAGES = frozenset(
    {
        "engine",
        "keywords",
        "runtime",
        "model",
        "runner",
        "intent",
        "report",
        "metadata",
    }
)

HOST_UNIX_MARKERS = (
    'os.name == "nt"',
    "os.name == 'nt'",
    'os.name != "nt"',
    "os.name != 'nt'",
    "sys.platform",
    "platform.system()",
    "IS_WINDOWS",
    "def _posix_",
    'hasattr(os, "killpg")',
    "hasattr(os, 'killpg')",
    'hasattr(os, "getpgid")',
    "hasattr(os, 'getpgid')",
)

REQUIRED_IRREVERSIBLE_KEYWORDS = frozenset(
    {
        "http_delete",
        "json_delete_json_value",
        "mobile_app_adb_uninstall",
        "mobile_app_reset_saveinfo",
        "mobile_monkey",
        "redis_del_RedisKey",
        "redis_del_RedisKey_withResult",
        "redis_del_RedisScoredSet",
        "redis_del_RedisKeyFromFile",
        "linux_ssh_runCmd_WithoutResult",
        "linux_ssh_runCmd_WithResult",
        "linux_ssh_sftp_fileUpload",
        "linux_ssh_sftp_fileDownload",
        "web_browser_deleteAllCookies",
    }
)

_REDUNDANT_PAREN_RE = re.compile(r"^\s*(?:if|elif|while)\s+\([^()]*\)\s*:\s*$")
_CANONICAL_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_ADB_KILL_SERVER_RE = re.compile(r"""['"]kill-server['"]|\badb(?:\.exe)?\s+kill-server\b""")
_SECRET_RES = (
    re.compile(r"BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bsk-ant-api03-[A-Za-z0-9_-]{20,}\b"),
)

_STRICT_FAIL_CATEGORIES = frozenset(
    {
        "SYNTAX",
        "UNREACHABLE",
        "BAD_RELATIVE_IMPORT",
        "CROSS_REPO_IMPORT",
        "LAYER_BOUNDARY",
        "UNSAFE_ZIP_EXTRACT",
        "SUBPROCESS_SHELL",
        "ADB_KILL_SERVER",
        "HOST_UNIX",
        "KEYWORD_METADATA",
        "PACK_HYGIENE",
        "CONTRACT_IDENTITY",
        "DUAL_REPO_CONTRACT",
        "SECRET",
    }
)
_INFO_SUMMARY_CATEGORIES = frozenset({"BROAD_EXCEPT"})


def relpath(path: Path, root: Path) -> str:
    return str(path.relative_to(root)).replace("\\", "/")


def skip_path(path: Path, root: Path) -> bool:
    try:
        rel = path.relative_to(root)
        parts = rel.parts
        rel_str = str(rel).replace("\\", "/")
    except ValueError:
        parts = path.parts
        rel_str = str(path).replace("\\", "/")
    if any(part in SKIP_DIR_NAMES for part in parts):
        return True
    return any(rel_str.startswith(prefix) for prefix in SKIP_REL_PREFIXES)


def iter_files(root: Path, bases: list[Path], suffixes: set[str]) -> list[Path]:
    files: list[Path] = []
    for base in bases:
        if not base.exists():
            continue
        if base.is_file():
            if base.suffix in suffixes and not skip_path(base, root):
                files.append(base)
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file() and path.suffix in suffixes and not skip_path(path, root):
                files.append(path)
    return files


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


def repo_python_files(root: Path, include_tests: bool) -> list[Path]:
    bases = [
        root / "autopilot",
        root / "tools",
        root / "skills",
    ]
    if include_tests:
        bases.append(root / "tests")
    files = iter_files(root, bases, {".py"})
    if include_tests:
        return files
    return [p for p in files if not relpath(p, root).startswith("tests/") and "/tests/" not in relpath(p, root)]


def xml_files(root: Path) -> list[Path]:
    return iter_files(root, [root / "autopilot" / "metadata" / "keyword_defs"], {".xml"})


def schema_files(root: Path) -> list[Path]:
    return iter_files(root, [root / "contracts" / "jsonschema"], {".json"})


def scan_line_limits(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    for path in repo_python_files(root, include_tests=False):
        line_count = len(read_text(path).splitlines())
        rel = relpath(path, root)
        if line_count > LINE_LONG_THRESHOLD:
            findings.append(("LINE_LIMIT_LONG", line_count, f"{rel}: {line_count} 行 (> {LINE_LONG_THRESHOLD})"))
        elif line_count >= LINE_WARN_THRESHOLD:
            findings.append(("LINE_LIMIT_WARN", line_count, f"{rel}: {line_count} 行 (>= {LINE_WARN_THRESHOLD})"))
    return findings


def _check_relative_import(path: Path, root: Path, node: ast.ImportFrom) -> str | None:
    if node.level <= 0:
        return None
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return None
    pkg_parts = list(rel_parts[:-1])
    up = node.level - 1
    if up >= len(pkg_parts):
        target_desc = f"{'.' * node.level}{node.module or ''}"
        return f"相对导入 '{target_desc}' 越过顶层包边界"
    base_parts = pkg_parts[: len(pkg_parts) - up]
    if node.module:
        mod_parts = base_parts + node.module.split(".")
        mod_file = root.joinpath(*mod_parts).with_suffix(".py")
        mod_dir = root.joinpath(*mod_parts)
        if not mod_file.is_file() and not mod_dir.is_dir():
            return f"相对导入 '{'.' * node.level}{node.module}' 目标模块不存在"
        return None
    base_dir = root.joinpath(*base_parts)
    init_py = base_dir / "__init__.py"
    init_src = read_text(init_py) if init_py.is_file() else ""
    for alias in node.names:
        if alias.name == "*":
            continue
        if (base_dir / f"{alias.name}.py").is_file() or (base_dir / alias.name).is_dir():
            continue
        if init_src and re.search(rf"\b{re.escape(alias.name)}\b", init_src):
            continue
        return f"相对导入 'from {'.' * node.level} import {alias.name}' 目标不存在"
    return None


def _is_forbidden_cross_repo_module(mod: str) -> bool:
    return mod in {"autopilot_platform", "managementconsole"} or mod.startswith(
        ("autopilot_platform.", "managementconsole.")
    )


def _is_allowed_headless_ui_bridge(rel: str, mod: str) -> bool:
    # DUAL_REPO_CONTRACT.md §3.1：IDE 侧 runtime/settings.py 允许在 ui_theme() 惰性委托 ui.theme 归一化
    return rel == "autopilot/runtime/settings.py" and (
        mod == "autopilot.ui.theme" or mod.startswith("autopilot.ui.theme.")
    )


def _is_ui_or_qt_module(mod: str) -> bool:
    return mod in {"PyQt6", "autopilot.ui"} or mod.startswith(("PyQt6.", "autopilot.ui."))


def _resolved_import_module(rel: str, node: ast.ImportFrom) -> str:
    if node.level <= 0:
        return node.module or ""
    parts = rel.split("/")[:-1]
    up = node.level - 1
    if up >= len(parts):
        return node.module or ""
    base = parts[: len(parts) - up]
    if node.module:
        base = base + node.module.split(".")
    return ".".join(base)


def scan_py_file(path: Path, root: Path) -> list[tuple[str, int, str]]:
    rel = relpath(path, root)
    is_test_file = rel.startswith("tests/") or "/tests/" in rel
    is_prod_pkg = rel.startswith("autopilot/")
    rel_parts = rel.split("/")
    in_headless_layer = is_prod_pkg and len(rel_parts) >= 2 and rel_parts[1] in HEADLESS_PACKAGES

    src = read_text(path)
    lines = src.splitlines()
    findings: list[tuple[str, int, str]] = []

    try:
        tree = ast.parse(src, filename=rel)
    except SyntaxError as exc:
        return [("SYNTAX", exc.lineno or 1, f"{rel}:{exc.lineno or 1} {exc.msg}")]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not is_test_file and rel != "tools/static_audit.py" and _is_forbidden_cross_repo_module(alias.name):
                    findings.append(
                        ("CROSS_REPO_IMPORT", node.lineno, f"{rel}:{node.lineno} 禁止直接导入跨仓/旧包 '{alias.name}'")
                    )
                if in_headless_layer and _is_ui_or_qt_module(alias.name):
                    findings.append(
                        ("LAYER_BOUNDARY", node.lineno, f"{rel}:{node.lineno} 无 GUI 执行层禁止导入 '{alias.name}'")
                    )
        elif isinstance(node, ast.ImportFrom):
            if is_prod_pkg and node.level > 0:
                bad_rel = _check_relative_import(path, root, node)
                if bad_rel:
                    findings.append(("BAD_RELATIVE_IMPORT", node.lineno, f"{rel}:{node.lineno} {bad_rel}"))

            resolved_mod = _resolved_import_module(rel, node)
            raw_mod = node.module or ""
            if not is_test_file and rel != "tools/static_audit.py":
                if _is_forbidden_cross_repo_module(raw_mod) or _is_forbidden_cross_repo_module(resolved_mod):
                    findings.append(
                        ("CROSS_REPO_IMPORT", node.lineno, f"{rel}:{node.lineno} 禁止直接导入跨仓/旧包 '{raw_mod or resolved_mod}'")
                    )
            if in_headless_layer:
                if (_is_ui_or_qt_module(raw_mod) or _is_ui_or_qt_module(resolved_mod)) and not _is_allowed_headless_ui_bridge(
                    rel, resolved_mod or raw_mod
                ):
                    findings.append(
                        ("LAYER_BOUNDARY", node.lineno, f"{rel}:{node.lineno} 无 GUI 执行层禁止导入 '{resolved_mod or raw_mod}'")
                    )
                for alias in node.names:
                    candidate = f"{resolved_mod}.{alias.name}" if resolved_mod else alias.name
                    if _is_ui_or_qt_module(candidate) and not _is_allowed_headless_ui_bridge(rel, candidate):
                        findings.append(
                            ("LAYER_BOUNDARY", node.lineno, f"{rel}:{node.lineno} 无 GUI 执行层禁止导入 '{candidate}'")
                        )

            if node.module:
                for alias in node.names:
                    if alias.name.startswith("_") and not alias.name.startswith("__"):
                        cat = "TEST_PROTECTED_IMPORT" if is_test_file else "PROTECTED_IMPORT"
                        findings.append(
                            (cat, node.lineno, f"{rel}:{node.lineno} 从 '{node.module}' 导入了受保护名 '{alias.name}'")
                        )

        elif isinstance(node, ast.Call) and not is_test_file and rel != "tools/static_audit.py":
            # 1) Zip-Slip 防护：业务代码禁止直接 .extractall(
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "extractall"
                and rel != "autopilot/runtime/safe_zip.py"
            ):
                findings.append(
                    ("UNSAFE_ZIP_EXTRACT", node.lineno, f"{rel}:{node.lineno} 禁止裸调 extractall()，须使用 safe_extractall()")
                )
            # 2) subprocess(..., shell=True) 注入风险
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    findings.append(
                        ("SUBPROCESS_SHELL", node.lineno, f"{rel}:{node.lineno} 禁止使用 shell=True 启动子进程")
                    )

    if not is_test_file and rel not in {"tools/static_audit.py", "autopilot/mobile/adb.py", "tools/check_dual_repo_contract.py"}:
        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if _ADB_KILL_SERVER_RE.search(line):
                findings.append(
                    ("ADB_KILL_SERVER", lineno, f"{rel}:{lineno} 禁止调用 adb kill-server（会中断同机其它设备会话）")
                )

    def check_stmts(stmts: list[ast.stmt]) -> None:
        terminated = False
        for stmt in stmts:
            if terminated:
                findings.append(("UNREACHABLE", stmt.lineno, f"{rel}:{stmt.lineno} 不可达 {type(stmt).__name__}"))
                break
            if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                terminated = True
        for stmt in stmts:
            for field in ("body", "orelse", "finalbody"):
                child_stmts = getattr(stmt, field, None)
                if isinstance(child_stmts, list) and child_stmts and isinstance(child_stmts[0], ast.stmt):
                    check_stmts(child_stmts)
            if isinstance(stmt, ast.Try):
                for handler in stmt.handlers:
                    check_stmts(handler.body)

    check_stmts(tree.body)

    for lineno, line in enumerate(lines, 1):
        if _REDUNDANT_PAREN_RE.match(line) and " and " not in line and " or " not in line:
            findings.append(("REDUNDANT_PAREN", lineno, f"{rel}:{lineno} {line.strip()}"))

    def check_function(fn: ast.FunctionDef | ast.AsyncFunctionDef, outer_names: set[str]) -> None:
        local_stores: dict[str, int] = {}
        declared_nonlocal_or_global: set[str] = set()
        param_names: set[str] = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs}
        if fn.args.vararg:
            param_names.add(fn.args.vararg.arg)
        if fn.args.kwarg:
            param_names.add(fn.args.kwarg.arg)

        def collect_direct_nodes(stmt_list: list[ast.stmt]) -> None:
            for stmt in stmt_list:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    check_function(stmt, outer_names | param_names | set(local_stores.keys()))
                    continue
                if isinstance(stmt, ast.ClassDef):
                    continue
                if isinstance(stmt, (ast.Nonlocal, ast.Global)):
                    declared_nonlocal_or_global.update(stmt.names)
                    continue

                stack: list[ast.AST] = [stmt]
                while stack:
                    cur = stack.pop()
                    if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and cur is not stmt:
                        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            check_function(cur, outer_names | param_names | set(local_stores.keys()))
                        continue
                    if isinstance(cur, (ast.Nonlocal, ast.Global)):
                        declared_nonlocal_or_global.update(cur.names)
                    elif isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Store):
                        if not cur.id.startswith("_"):
                            local_stores.setdefault(cur.id, cur.lineno)
                    elif isinstance(cur, ast.ExceptHandler) and cur.name:
                        if cur.name in outer_names:
                            findings.append(
                                ("SHADOW_OUTER", cur.lineno, f"{rel}:{cur.lineno} except '{cur.name}' 遮蔽了外层名字")
                            )
                        local_stores.setdefault(cur.name, cur.lineno)
                    stack.extend(ast.iter_child_nodes(cur))

        collect_direct_nodes(fn.body)

        all_loads_in_subtree = {
            load_node.id
            for load_node in ast.walk(fn)
            if isinstance(load_node, ast.Name) and isinstance(load_node.ctx, ast.Load)
        }
        for name, var_line in local_stores.items():
            if name in declared_nonlocal_or_global:
                continue
            if name not in all_loads_in_subtree and name not in param_names:
                findings.append(("UNUSED_LOCAL", var_line, f"{rel}:{var_line} {fn.name}() 未使用局部变量 '{name}'"))

        if outer_names:
            for name, var_line in local_stores.items():
                if name in outer_names and name not in param_names and name not in declared_nonlocal_or_global:
                    findings.append(
                        ("SHADOW_OUTER", var_line, f"{rel}:{var_line} {fn.name}() 中的 '{name}' 遮蔽了外层作用域")
                    )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            check_function(node, set())
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    check_function(item, set())

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception"):
                findings.append(("BROAD_EXCEPT", node.lineno, f"{rel}:{node.lineno} 宽泛 except"))

    return findings


def scan_host_unix(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    for path in repo_python_files(root, include_tests=False):
        rel = relpath(path, root)
        if rel == "tools/static_audit.py":
            continue
        lines = read_text(path).splitlines()
        for index, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "os.killpg(" not in line and "os.getpgid(" not in line:
                continue
            start = max(0, index - 20)
            end = min(len(lines), index + 8)
            window = "\n".join(lines[start:end])
            if any(marker in window for marker in HOST_UNIX_MARKERS):
                continue
            findings.append(("HOST_UNIX", index + 1, f"{rel}:{index + 1} Unix 进程组调用附近没有 Windows 分支"))
    return findings


def scan_keyword_metadata(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    xml_paths = xml_files(root)
    if not xml_paths:
        findings.append(("KEYWORD_METADATA", 1, "找不到 autopilot/metadata/keyword_defs/*.xml"))
        return findings

    xml_kw_origins: dict[str, str] = {}
    xml_kw_risk: dict[str, str] = {}
    mobile_android_only_xml: set[str] = set()
    mobile_ios_only_xml: set[str] = set()

    for path in xml_paths:
        rel = relpath(path, root)
        try:
            root_el = ET.fromstring(read_text(path))
        except ET.ParseError as exc:
            findings.append(("KEYWORD_METADATA", 1, f"{rel} XML 解析失败: {exc}"))
            continue
        for kw_el in root_el.findall(".//keyword"):
            kid = (kw_el.attrib.get("id") or "").strip()
            if not kid:
                findings.append(("KEYWORD_METADATA", 1, f"{rel} 存在缺少 id 属性的 <keyword>"))
                continue
            if kid in xml_kw_origins:
                findings.append(
                    ("KEYWORD_METADATA", 1, f"{rel} 关键字 ID '{kid}' 与 {xml_kw_origins[kid]} 重复")
                )
            else:
                xml_kw_origins[kid] = rel
            xml_kw_risk[kid] = (kw_el.attrib.get("risk_level") or "").strip()
            if path.name == "mobile.xml":
                plats = (kw_el.attrib.get("platforms") or "").strip().lower()
                if plats == "android":
                    mobile_android_only_xml.add(kid)
                elif plats == "ios":
                    mobile_ios_only_xml.add(kid)

    for kid in sorted(REQUIRED_IRREVERSIBLE_KEYWORDS):
        if kid not in xml_kw_risk:
            findings.append(("KEYWORD_METADATA", 1, f"高危关键字 '{kid}' 未在 XML 中定义"))
        elif xml_kw_risk[kid] != "irreversible":
            findings.append(
                (
                    "KEYWORD_METADATA",
                    1,
                    f"高危关键字 '{kid}' 在 {xml_kw_origins[kid]} 中必须声明 risk_level=\"irreversible\"（当前: {xml_kw_risk[kid] or '未声明'}）",
                )
            )

    # 扫描 Python @keyword("...") 重复注册
    py_kw_origins: dict[str, str] = {}
    for path in iter_files(root, [root / "autopilot" / "keywords"], {".py"}):
        rel = relpath(path, root)
        try:
            tree = ast.parse(read_text(path), filename=rel)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Name)
                    and dec.func.id == "keyword"
                    and dec.args
                    and isinstance(dec.args[0], ast.Constant)
                    and isinstance(dec.args[0].value, str)
                ):
                    kid = dec.args[0].value
                    loc = f"{rel}:{node.lineno}"
                    if kid in py_kw_origins:
                        findings.append(
                            ("KEYWORD_METADATA", node.lineno, f"{loc} @keyword('{kid}') 与 {py_kw_origins[kid]} 重复注册")
                        )
                    else:
                        py_kw_origins[kid] = loc

    # 对照 case_platform_lint 中的 ANDROID_ONLY_KEYWORD_IDS / IOS_ONLY_KEYWORD_IDS 与 mobile.xml
    lint_py = root / "autopilot" / "metadata" / "case_platform_lint.py"
    if lint_py.is_file() and (mobile_android_only_xml or mobile_ios_only_xml):
        try:
            lint_tree = ast.parse(read_text(lint_py), filename=relpath(lint_py, root))
            consts: dict[str, set[str]] = {}
            for node in lint_tree.body:
                target_name = None
                val_node = None
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    target_name = node.targets[0].id
                    val_node = node.value
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    target_name = node.target.id
                    val_node = node.value
                if target_name in {"ANDROID_ONLY_KEYWORD_IDS", "IOS_ONLY_KEYWORD_IDS"} and val_node is not None:
                    strs = {
                        c.value
                        for c in ast.walk(val_node)
                        if isinstance(c, ast.Constant) and isinstance(c.value, str)
                    }
                    consts[target_name] = strs
            if "ANDROID_ONLY_KEYWORD_IDS" in consts and consts["ANDROID_ONLY_KEYWORD_IDS"] != mobile_android_only_xml:
                diff = sorted(consts["ANDROID_ONLY_KEYWORD_IDS"] ^ mobile_android_only_xml)
                findings.append(
                    ("KEYWORD_METADATA", 1, f"ANDROID_ONLY_KEYWORD_IDS 与 mobile.xml platforms='android' 不一致: {diff}")
                )
            if "IOS_ONLY_KEYWORD_IDS" in consts and consts["IOS_ONLY_KEYWORD_IDS"] != mobile_ios_only_xml:
                diff = sorted(consts["IOS_ONLY_KEYWORD_IDS"] ^ mobile_ios_only_xml)
                findings.append(
                    ("KEYWORD_METADATA", 1, f"IOS_ONLY_KEYWORD_IDS 与 mobile.xml platforms='ios' 不一致: {diff}")
                )
        except SyntaxError:
            pass

    return findings


def scan_pack_hygiene(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    pack_py = root / "autopilot" / "mgmt" / "pack.py"
    manifest_py = root / "autopilot" / "mgmt" / "manifest.py"
    if not pack_py.is_file() or not manifest_py.is_file():
        findings.append(("PACK_HYGIENE", 1, "缺少 autopilot/mgmt/pack.py 或 manifest.py"))
        return findings

    pack_src = read_text(pack_py)
    for token in ("_authoring_release.json", "_authoring_trace.json", ".authoring.trace.json", 'startswith(".")', "os.path.islink"):
        if token not in pack_src:
            findings.append(("PACK_HYGIENE", 1, f"autopilot/mgmt/pack.py 缺少制品打包安全排除项 '{token}'"))

    manifest_src = read_text(manifest_py)
    for token in ("_EXCLUDED_FILENAMES", ".authoring.trace.json", 'startswith(".")', "os.path.islink"):
        if token not in manifest_src:
            findings.append(("PACK_HYGIENE", 1, f"autopilot/mgmt/manifest.py 缺少制品清单安全排除项 '{token}'"))
    return findings


def scan_contracts(
    root: Path,
    *,
    platform_root: Path | None,
    skip_dual_repo: bool,
) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    ver_file = root / "contracts" / "VERSION"
    rc_file = root / "contracts" / "runtime_contract.json"
    if not ver_file.is_file():
        findings.append(("CONTRACT_IDENTITY", 1, "缺少 contracts/VERSION"))
    else:
        ver_str = read_text(ver_file).strip()
        if not _CANONICAL_SEMVER_RE.fullmatch(ver_str):
            findings.append(("CONTRACT_IDENTITY", 1, f"contracts/VERSION 须为 canonical semver（当前: {ver_str!r}）"))

    if not rc_file.is_file():
        findings.append(("CONTRACT_IDENTITY", 1, "缺少 contracts/runtime_contract.json"))
    else:
        try:
            rc = json.loads(read_text(rc_file))
            rv = str(rc.get("runtime_version") or "").strip()
            if not _CANONICAL_SEMVER_RE.fullmatch(rv):
                findings.append(
                    ("CONTRACT_IDENTITY", 1, f"contracts/runtime_contract.json runtime_version 须为不带 -vendored 的 semver（当前: {rv!r}）")
                )
            caps = rc.get("capabilities")
            if not isinstance(caps, list) or not caps:
                findings.append(("CONTRACT_IDENTITY", 1, "contracts/runtime_contract.json capabilities 列表为空"))
        except json.JSONDecodeError as exc:
            findings.append(("CONTRACT_IDENTITY", 1, f"contracts/runtime_contract.json JSON 非法: {exc}"))

    schemas = schema_files(root)
    if not schemas:
        findings.append(("CONTRACT_IDENTITY", 1, "缺少 contracts/jsonschema/*.json"))
    for sp in schemas:
        try:
            json.loads(read_text(sp))
        except json.JSONDecodeError as exc:
            findings.append(("CONTRACT_IDENTITY", 1, f"{relpath(sp, root)} JSON Schema 非法: {exc}"))

    if not skip_dual_repo:
        plat = platform_root if platform_root is not None else (root.parent / "Autopilot-Platform")
        gate_script = root / "tools" / "check_dual_repo_contract.py"
        if plat.is_dir() and (plat / "autopilot_platform").is_dir() and gate_script.is_file():
            import importlib.util

            spec = importlib.util.spec_from_file_location("_ap_dual_repo_gate", gate_script)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                runner = getattr(mod, "run_all_checks", None)
                if callable(runner):
                    try:
                        runner(root, plat)
                    except Exception as exc:  # noqa: BLE001
                        findings.append(("DUAL_REPO_CONTRACT", 1, f"双仓契约门禁未通过: {exc}"))
    return findings


def scan_secrets(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    bases = [
        root / "autopilot",
        root / "tools",
        root / "skills",
        root / "contracts",
        root / "docs",
        root / "README.md",
    ]
    files = iter_files(root, bases, {".py", ".xml", ".json", ".yml", ".yaml", ".md", ".toml"})
    for path in files:
        rel = relpath(path, root)
        if "/tests/" in rel or "/fixtures/" in rel or rel == "tools/static_audit.py":
            continue
        for lineno, line in enumerate(read_text(path).splitlines(), 1):
            for pattern in _SECRET_RES:
                if pattern.search(line):
                    findings.append(("SECRET", lineno, f"{rel}:{lineno} 疑似写入了密钥或令牌"))
                    break
    return findings


def collect_findings(
    root: Path,
    *,
    include_tests: bool = False,
    platform_root: Path | None = None,
    skip_dual_repo: bool = False,
) -> tuple[dict[str, list[str]], dict[str, int]]:
    by_cat: dict[str, list[str]] = defaultdict(list)

    def add(items: list[tuple[str, int, str]]) -> None:
        for cat, _line, msg in items:
            by_cat[cat].append(msg)

    add(scan_line_limits(root))
    py_files = repo_python_files(root, include_tests=include_tests)
    for py_file in py_files:
        add(scan_py_file(py_file, root))
    add(scan_host_unix(root))
    add(scan_keyword_metadata(root))
    add(scan_pack_hygiene(root))
    add(scan_contracts(root, platform_root=platform_root, skip_dual_repo=skip_dual_repo))
    add(scan_secrets(root))

    counts = {
        "python": len(py_files),
        "xml": len(xml_files(root)),
        "schema": len(schema_files(root)),
    }
    return by_cat, counts


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="AutoPilot IDE 静态代码检查与架构走查")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="仓库根目录")
    parser.add_argument("--platform-root", type=Path, default=None, help="兄弟仓 Autopilot-Platform 根目录（可选）")
    parser.add_argument("--skip-dual-repo", action="store_true", help="跳过跨仓契约对账（单仓隔离检查用）")
    parser.add_argument("--include-tests", action="store_true", help="同时扫描 tests/ 下的 Python 文件")
    parser.add_argument("--show-broad-except", action="store_true", help="列出宽泛 except 的具体位置")
    parser.add_argument("--strict", action="store_true", help="出现高严重度（STRICT）问题时以退出码 1 失败")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出审计报告")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    plat_root = args.platform_root.resolve() if args.platform_root else None
    by_cat, counts = collect_findings(
        root,
        include_tests=args.include_tests,
        platform_root=plat_root,
        skip_dual_repo=args.skip_dual_repo,
    )

    strict_hits = sum(len(by_cat.get(cat, [])) for cat in _STRICT_FAIL_CATEGORIES)
    total = sum(len(items) for items in by_cat.values())

    if args.json:
        payload = {
            "repo": "AutoPilot",
            "root": str(root),
            "counts": counts,
            "strict_hits": strict_hits,
            "total_hits": total,
            "strict_categories": sorted(_STRICT_FAIL_CATEGORIES),
            "findings": {k: by_cat[k] for k in sorted(by_cat.keys())},
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1 if (args.strict and strict_hits > 0) else 0

    if not by_cat:
        print("未发现问题。")
    for cat in sorted(by_cat.keys()):
        items = by_cat[cat]
        if cat in _INFO_SUMMARY_CATEGORIES and not args.show_broad_except:
            print(f"\n=== {cat} ({len(items)}，加 --show-broad-except 列出) ===")
            continue
        tag = " [STRICT]" if cat in _STRICT_FAIL_CATEGORIES else ""
        print(f"\n=== {cat}{tag} ({len(items)}) ===")
        for item in items[:50]:
            print(" ", item)
        if len(items) > 50:
            print(f"  ... 另有 {len(items) - 50} 条")

    print(
        "\n扫描 Python {python} 个、XML {xml} 个、Schema {schema} 个 | STRICT {strict} | 合计 {total}".format(
            python=counts["python"],
            xml=counts["xml"],
            schema=counts["schema"],
            strict=strict_hits,
            total=total,
        )
    )
    return 1 if (args.strict and strict_hits > 0) else 0


if __name__ == "__main__":
    sys.exit(main())
