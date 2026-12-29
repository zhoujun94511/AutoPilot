"""Tests for autopilot-core headless boundaries, meta_path alias shim, and wheel packaging."""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

from autopilot.keywords.mobile import driver as mobile_driver
from autopilot.runtime import settings as app_settings
from tools import build_core_wheel


def test_headless_ui_theme_fallback_without_ui_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "autopilot.ui", None)
    monkeypatch.setitem(sys.modules, "autopilot.ui.theme", None)
    monkeypatch.setattr(app_settings, "load", lambda: {"ui_theme": "DARK"})
    assert app_settings.ui_theme() == "dark"
    monkeypatch.setattr(app_settings, "load", lambda: {"ui_theme": "invalid-val"})
    assert app_settings.ui_theme() == "system"


def test_headless_mirror_control_sink_returns_none_without_inspector(monkeypatch):
    monkeypatch.setitem(sys.modules, "autopilot.inspector", None)
    monkeypatch.setitem(sys.modules, "autopilot.inspector.stream", None)
    monkeypatch.setitem(sys.modules, "autopilot.inspector.stream.control", None)

    mgr_appium = SimpleNamespace(platform="ios", backend="appium", optional_driver=lambda: None)
    assert mobile_driver.mirror_control_sink(mgr_appium, None) is None  # type: ignore[arg-type]

    mgr_wda = SimpleNamespace(platform="ios", backend="wda", optional_driver=lambda: None)
    fake_drv = SimpleNamespace(_client=object())
    assert mobile_driver.mirror_control_sink(mgr_wda, fake_drv) is None  # type: ignore[arg-type]


def test_meta_path_alias_shim_supports_deep_submodule_imports():
    """Verify the CORE_PACKAGE_MIGRATION.md sys.meta_path finder handles deep imports."""
    prefix = "_ap_shim_test_pkg."
    target_prefix = "autopilot."

    class _AliasLoader(importlib.abc.Loader):
        def __init__(self, target_name: str) -> None:
            self._target_name = target_name

        def create_module(self, spec):
            loaded_mod = importlib.import_module(self._target_name)
            sys.modules[spec.name] = loaded_mod
            return loaded_mod

        def exec_module(self, module) -> None:
            return None

    class _AliasFinder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname: str, path=None, target=None):
            if fullname == "_ap_shim_test_pkg":
                spec = importlib.machinery.ModuleSpec(fullname, _AliasLoader("autopilot"), is_package=True)
                spec.submodule_search_locations = []
                return spec
            if not fullname.startswith(prefix):
                return None
            target_name = target_prefix + fullname[len(prefix) :]
            real_spec = importlib.util.find_spec(target_name)
            if real_spec is None:
                return None
            is_pkg = real_spec.submodule_search_locations is not None
            spec = importlib.machinery.ModuleSpec(fullname, _AliasLoader(target_name), is_package=is_pkg)
            if is_pkg:
                spec.submodule_search_locations = list(real_spec.submodule_search_locations or ())
            return spec

    finder = _AliasFinder()
    sys.meta_path.insert(0, finder)
    try:
        mod = importlib.import_module("_ap_shim_test_pkg.engine.executor")
        from autopilot.engine.executor import Executor

        assert mod.Executor is Executor
    finally:
        sys.meta_path.remove(finder)
        for key in [k for k in sys.modules if k == "_ap_shim_test_pkg" or k.startswith(prefix)]:
            sys.modules.pop(key, None)


def test_build_audit_and_headless_smoke_core_wheel(tmp_path: Path):
    whl = build_core_wheel.build_wheel(outdir=tmp_path, offline=True)
    assert whl.is_file()
    summary = build_core_wheel.audit_wheel(whl)
    assert summary["forbidden"] == 0
    assert summary["missing"] == 0
    assert summary["file_count"] > 50
    build_core_wheel.smoke_test_wheel(whl)


def test_load_catalog_synthesizes_plugin_keyword_metadata():
    from autopilot.keywords.registry import REGISTRY, KeywordDef
    from autopilot.metadata.keyword_meta import load_catalog

    kid = "_test_pip_plugin_kw"

    def _sample_plugin(ctx, target: str, retries: int = 2) -> str:
        """示例插件关键字。"""
        _ = (ctx, retries)
        return target

    REGISTRY[kid] = KeywordDef(kid, _sample_plugin, name="示例插件动作", out_params=("target",))
    try:
        cat = load_catalog()
        meta = cat.get(kid)
        assert meta is not None
        assert meta.category == "Plugin"
        assert meta.name == "示例插件动作"
        assert meta.comment == "示例插件关键字。"
        assert [p.param_id for p in meta.params] == ["target", "retries"]
        assert meta.params[0].required is True and meta.params[0].is_output is True
        assert meta.params[1].required is False and meta.params[1].default == "2"
    finally:
        REGISTRY.pop(kid, None)


def test_resources_dir_and_contracts_dir_resolution(monkeypatch, tmp_path: Path):
    from autopilot.mobile import _paths as mobile_paths
    from autopilot.runtime import paths as runtime_paths

    monkeypatch.setenv("AUTOPILOT_RESOURCES_DIR", str(tmp_path))
    assert mobile_paths.resources_dir() == tmp_path
    monkeypatch.delenv("AUTOPILOT_RESOURCES_DIR", raising=False)
    assert mobile_paths.resources_dir() == mobile_paths.REPO_ROOT / "resources"

    cdir = runtime_paths.contracts_dir()
    assert cdir.is_dir() and (cdir / "VERSION").is_file()


def test_core_pyproject_keeps_heavy_mobile_deps_in_mobile_extra():
    meta = build_core_wheel.load_core_pyproject()
    deps = meta["project"]["dependencies"]
    mobile_extra = meta["project"]["optional-dependencies"]["mobile"]
    assert not any("pymobiledevice3" in d or "Appium" in d or "opencv" in d for d in deps)
    assert any("pymobiledevice3" in d for d in mobile_extra)
    assert any("Appium" in d for d in mobile_extra)
