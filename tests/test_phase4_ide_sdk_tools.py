"""Phase 4 IDE SDK & Tools tests: Keyword Plugin SDK, Command Palette, Git Status & YAML Diff."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from autopilot.keywords import (
    PLUGIN_ENTRY_POINT_GROUP,
    REGISTRY,
    KeywordDef,
    PluginLoadResult,
    load_keyword_plugins,
)
from autopilot.keywords.plugin_loader import reset_loaded_plugins
from autopilot.runtime.git_status import (
    get_file_head_content,
    get_repo_status,
    parse_porcelain_status,
)
from autopilot.ui.widgets.command_palette import (
    CommandItem,
    CommandPaletteDialog,
    filter_commands,
)
from autopilot.ui.widgets.yaml_diff_dialog import (
    YamlDiffDialog,
    compute_unified_diff,
    count_diff_stats,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@dataclass
class _FakeEntryPoint:
    name: str
    loader: Any

    def load(self) -> Any:
        return self.loader()


class TestKeywordPluginLoader:
    def test_valid_and_crashing_plugin_isolation_and_idempotency(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        reset_loaded_plugins()
        test_group = "autopilot.keywords.test_phase4"
        call_counts = {"mod": 0, "fn": 0}
        kw_mod_id = "_test_phase4_plugin_mod_kw"
        kw_fn_id = "_test_phase4_plugin_fn_kw"

        def register_mod(reg: dict[str, KeywordDef]) -> None:
            call_counts["mod"] += 1
            reg[kw_mod_id] = KeywordDef(
                keyword_id=kw_mod_id,
                func=lambda ctx, **kw: "mod_ok",
                name="Test Mod Plugin KW",
                category="Plugin",
            )

        def register_fn(reg: dict[str, KeywordDef]) -> None:
            call_counts["fn"] += 1
            reg[kw_fn_id] = KeywordDef(
                keyword_id=kw_fn_id,
                func=lambda ctx, **kw: "fn_ok",
                name="Test Fn Plugin KW",
                category="Plugin",
            )

        def broken_load() -> Any:
            raise RuntimeError("import boom")

        def broken_register(_reg: dict[str, KeywordDef]) -> None:
            raise ValueError("register boom")

        fake_eps = [
            _FakeEntryPoint("good_mod", lambda: SimpleNamespace(register=register_mod)),
            _FakeEntryPoint("bad_load", broken_load),
            _FakeEntryPoint("bad_register", lambda: broken_register),
            _FakeEntryPoint("good_callable", lambda: register_fn),
        ]

        def fake_entry_points(*, group: str = PLUGIN_ENTRY_POINT_GROUP):
            assert group == test_group
            return fake_eps

        try:
            with caplog.at_level(logging.WARNING):
                res1 = load_keyword_plugins(
                    group=test_group,
                    entry_points_fn=fake_entry_points,
                )

            assert isinstance(res1, PluginLoadResult)
            assert res1.loaded == ["good_mod", "good_callable"]
            assert [name for name, _ in res1.failed] == ["bad_load", "bad_register"]
            assert "import boom" in res1.failed[0][1]
            assert "register boom" in res1.failed[1][1]
            assert kw_mod_id in REGISTRY
            assert kw_fn_id in REGISTRY
            assert call_counts == {"mod": 1, "fn": 1}

            # 再次加载：已成功插件应幂等跳过，不重复调用 register
            res2 = load_keyword_plugins(
                group=test_group,
                entry_points_fn=fake_entry_points,
            )
            assert res2.loaded == []
            assert call_counts == {"mod": 1, "fn": 1}
            assert len(res2.failed) == 2
        finally:
            REGISTRY.pop(kw_mod_id, None)
            REGISTRY.pop(kw_fn_id, None)
            reset_loaded_plugins()


class TestCommandPalette:
    def test_filter_commands_ranking_exact_prefix_substring_fuzzy(self) -> None:
        items = [
            CommandItem(id="fuzzy", title="Reopen Closed Case", category="File"),
            CommandItem(id="sub", title="Batch Run Case Suite", category="Run"),
            CommandItem(id="prefix", title="Run Case Current", category="Run"),
            CommandItem(id="exact", title="Run Case", shortcut="F5", category="Run"),
            CommandItem(id="other", title="Open Settings", category="Preferences"),
        ]

        assert [c.id for c in filter_commands(items, "")] == [c.id for c in items]

        ranked = filter_commands(items, "run case")
        assert [c.id for c in ranked[:3]] == ["exact", "prefix", "sub"]
        assert all(c.id != "other" for c in ranked)

        fuzzy = filter_commands(items, "rcc")
        assert any(c.id == "fuzzy" for c in fuzzy)
        assert filter_commands(items, "zzzz_no_match") == []

    def test_command_palette_dialog_headless(self, qapp) -> None:
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QKeyEvent

        triggered: list[str] = []
        cmds = [
            CommandItem(
                id="run",
                title="Run Current Case",
                shortcut="F5",
                category="Run",
                callback=lambda: triggered.append("run"),
            ),
            CommandItem(
                id="diff",
                title="Show YAML Diff",
                shortcut="Ctrl+D",
                category="Git",
                callback=lambda: triggered.append("diff"),
            ),
        ]

        dlg = CommandPaletteDialog(cmds)
        assert dlg.list_widget.count() == 2
        assert dlg.selected_command() is not None
        assert dlg.selected_command().id == "run"

        # 键盘向下移动选中第二项
        down_ev = QKeyEvent(
            QKeyEvent.Type.KeyPress,
            Qt.Key.Key_Down,
            Qt.KeyboardModifier.NoModifier,
        )
        dlg.keyPressEvent(down_ev)
        assert dlg.selected_command() is not None
        assert dlg.selected_command().id == "diff"

        # 搜索过滤并触发执行
        dlg.search_input.setText("yaml")
        assert dlg.list_widget.count() == 1
        assert dlg.execute_selected() is True
        assert triggered == ["diff"]
        assert dlg.executed_command is not None
        assert dlg.executed_command.id == "diff"
        dlg.close()


class TestGitStatusAndYamlDiff:
    def test_parse_porcelain_status(self) -> None:
        sample = "\n".join(
            [
                " M cases/login.tc.yaml",
                "A  cases/new_case.tc.yaml",
                "?? cases/untracked.tc.yaml",
                "MM cases/both.tc.yaml",
                "R  cases/old.tc.yaml -> cases/renamed.tc.yaml",
                ' M "cases/with space.tc.yaml"',
            ]
        )
        parsed = parse_porcelain_status(sample)
        assert parsed == {
            "cases/login.tc.yaml": "M",
            "cases/new_case.tc.yaml": "A",
            "cases/untracked.tc.yaml": "??",
            "cases/both.tc.yaml": "MM",
            "cases/renamed.tc.yaml": "R",
            "cases/with space.tc.yaml": "M",
        }
        assert parse_porcelain_status("") == {}

    def test_git_helpers_non_repo_graceful(self, tmp_path: Path) -> None:
        assert get_repo_status(tmp_path) == {}
        assert get_file_head_content(tmp_path, "cases/a.tc.yaml") is None

    def test_compute_unified_diff_and_dialog_headless(self, qapp) -> None:
        old_yaml = "name: Login\nsteps:\n  - id: s1\n    keyword: web_open\n"
        new_yaml = (
            "name: Login\nsteps:\n  - id: s1\n    keyword: web_open_url\n"
            "  - id: s2\n    keyword: web_click\n"
        )
        lines = compute_unified_diff(old_yaml, new_yaml, from_label="HEAD", to_label="Working")
        assert any(line.startswith("--- HEAD") for line in lines)
        assert any(line.startswith("+++ Working") for line in lines)
        assert any(line.startswith("@@") for line in lines)
        added, removed = count_diff_stats(lines)
        assert added == 3
        assert removed == 1
        assert compute_unified_diff(old_yaml, old_yaml) == []

        dlg = YamlDiffDialog(old_yaml, new_yaml, title="login.tc.yaml Diff")
        assert dlg.added_count == 3
        assert dlg.removed_count == 1
        assert dlg.stats_label.text() == "+3 / -1"
        assert dlg.diff_view.isReadOnly() is True
        assert "+    keyword: web_open_url" in dlg.diff_view.toPlainText()
        dlg.close()
