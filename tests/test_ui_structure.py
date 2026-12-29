"""阶段20 UI 体系化（离屏）：动作注册表完整性 + 菜单/工具栏/Dock 结构 + 作用域隔离。"""

import pytest

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

_APP = None


def _win():
    global _APP
    from _qt import get_qt_app
    _APP = get_qt_app()
    from autopilot.ui.main_window import MainWindow
    tmp = tempfile.mkdtemp()
    return MainWindow(project_dir=tmp, config_dir="")


def test_action_registry() -> None:
    """每个动作的 slot 必须是 MainWindow 上真实存在的方法（防 id/槽 漂移）。"""
    from autopilot.ui import actions
    w = _win()
    missing = [s.id for s in actions.ACTIONS if not callable(getattr(w, s.slot, None))]
    built = all(i in w._actions for i in actions.ACTIONS_BY_ID)
    ok = not missing and built and len(w._actions) == len(actions.ACTIONS)
    w.close()
    print("动作注册表(槽存在/全建):", "✅" if ok else f"❌ 缺槽 {missing}")
    assert ok


def test_menu_and_toolbar() -> None:
    """编辑器运行条与运行菜单共享动作，步骤编辑仍通过编辑菜单进入。"""
    from PyQt6.QtWidgets import QToolBar, QToolButton, QWidget

    w = _win()
    try:
        menus = {action.text(): action.menu() for action in w.menuBar().actions()}
        assert list(menus) == ["文件(&F)", "编辑(&E)", "运行(&R)", "设备(&D)",
                               "管理台(&M)", "AI(&A)", "视图(&V)", "帮助(&H)"]
        assert w._actions["edit.copy"] in menus["编辑(&E)"].actions()
        assert w._actions["mgmt.connect"] in menus["管理台(&M)"].actions()
        assert w._actions["authoring.ai_assist"] in menus["AI(&A)"].actions()

        assert w.findChild(QToolBar, "main_toolbar") is None
        run_bar = w.findChild(QWidget, "editor_run_toolbar")
        assert run_bar is not None
        run_actions = [w._actions[key] for key in ("run.case", "run.pause", "run.stop")]
        assert [button.defaultAction() for button in run_bar.findChildren(QToolButton)] == run_actions
        assert all(action in menus["运行(&R)"].actions() for action in run_actions)
    finally:
        w.close()


def test_docks_and_context() -> None:
    """从视图菜单切换右侧编辑页和设备页，验证两组页签彼此独立。"""
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QTabBar
    from _qt import get_qt_app

    w = _win()
    try:
        w.show()
        app = get_qt_app()
        app.processEvents()
        docks = w._docks
        assert set(docks) == {"侧栏", "右侧辅区", "执行控制台", "查找引用"}
        assert docks["侧栏"].widget() is w._left_sidebar
        assert docks["右侧辅区"].widget() is w._right_aux
        assert docks["执行控制台"] in w.tabifiedDockWidgets(docks["查找引用"])

        view_menu = next(action.menu() for action in w.menuBar().actions() if action.text() == "视图(&V)")
        right_menu = next(action.menu() for action in view_menu.actions() if action.text() == "右侧视图")
        right_actions = {action.text(): action for action in right_menu.actions()}
        tabs = w._right_aux.findChildren(QTabBar, "aux_view_tab_bar")
        assert {tuple(tab.tabText(i) for i in range(tab.count())) for tab in tabs} == {
            ("关键字库", "参数"), ("控件检视器", "实时镜像"),
        }
        right_actions["实时镜像"].trigger()
        right_actions["参数"].trigger()
        assert {tab.tabText(tab.currentIndex()) for tab in tabs} == {"参数", "实时镜像"}
        assert w.case_editor.contextMenuPolicy() == Qt.ContextMenuPolicy.CustomContextMenu
        assert w.suite_editor.contextMenuPolicy() == Qt.ContextMenuPolicy.CustomContextMenu

        w._apply_ui_theme(w._ui_theme_stored)
        app.processEvents()
        assert all(tab.isVisible() and tab.height() > 0 for tab in tabs)
        reset_layout = next(action for action in view_menu.actions() if action.text() == "重置窗口布局")
        reset_layout.trigger()
        assert "关键字库" in {tab.tabText(tab.currentIndex()) for tab in tabs}
    finally:
        w.close()


def main() -> int:
    return int(pytest.main([__file__]))


if __name__ == "__main__":
    raise SystemExit(main())
