"""阶段16.3/16.4 控件检视器面板（离屏 GUI）：渲染快照 + 点选联动 + 定位符动作信号。"""

import pytest

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import autopilot.keywords  # noqa: F401

_APP = None
_ANDROID = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
  <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
    <node class="android.widget.Button" resource-id="com.x:id/login"
          content-desc="登录" text="登录" bounds="[100,200][300,280]"/>
  </node>
</hierarchy>"""


def _app():
    global _APP
    from PyQt6.QtWidgets import QApplication
    _APP = QApplication.instance() or QApplication([])
    return _APP


def test_refresh_before_check_aborts() -> None:
    """before_refresh 返回 False 时不启动 worker、不进入「正在取快照」态。"""
    app = _app()
    from autopilot.ui.widgets.inspector_panel import InspectorPanel
    p = InspectorPanel()
    p.snapshot_provider = lambda: (_ for _ in ()).throw(AssertionError("不应调用"))
    p.before_refresh = lambda: False
    p.refresh()
    ok = p.lbl.text() == p._idle_lbl and not p._snap_running()
    _ = app
    print("检视器 refresh 前置校验中止:", "✅" if ok else "❌")
    assert ok


def test_android_device_picker_displays_adb_diagnosis(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    from PyQt6.QtWidgets import QMessageBox
    from autopilot.ui.main_window.device import DeviceMixin

    hint = "设备 A (unauthorized) · 请在手机上允许 USB 调试"
    target = SimpleNamespace(_devices_for_platform=lambda _plat: [], console=Mock(),
                             _dev_monitor=SimpleNamespace(android_hint=hint))
    warning = Mock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    assert not DeviceMixin._pick_udid(target, "Android")
    assert hint in warning.call_args.args[2] and "刷新快照" in warning.call_args.args[2]


def test_android_snapshot_driver_errors(caplog) -> None:
    """面板只显示故障原因，修复步骤写入现有日志。"""
    from types import SimpleNamespace
    from unittest.mock import Mock
    from autopilot.keywords.context import ExecutionContext
    from autopilot.keywords.mobile.driver import AppiumManager
    from autopilot.ui.main_window.device import DeviceMixin
    from autopilot.ui.widgets.inspector_panel import InspectorPanel, SnapshotWorker

    _app()
    panel = InspectorPanel()
    panel.show()
    manager = AppiumManager()
    ctx = ExecutionContext()
    ctx.appium = manager
    ctx.set_var("__appium_server__", "http://127.0.0.1:4735")
    target = SimpleNamespace(_inspect_ctx=ctx, _inspect_platform="Android", _inspect_udid="offline-test",
                             _guard_mobile_session_target=lambda _tag: True, _appium_startup_failure=lambda _tag: None,
                             _bind_sticky_mobile_ports=lambda *_a, **_k: None)
    target._inspector_mobile_snapshot = lambda plat: DeviceMixin._inspector_mobile_snapshot(target, plat)
    worker = SnapshotWorker(lambda: DeviceMixin._inspector_snapshot(target), panel)
    worker.done.connect(panel._on_snapshot)
    unavailable = RuntimeError("Message: Could not find a driver for automationName 'UIAutomator2' "
                               "and platformName 'Android'. Have you installed a driver that supports those capabilities?")
    manager.driver_factory = Mock(side_effect=unavailable)
    try:
        worker.run()
        manager.driver_factory.assert_called_once()
        title = panel._workspace_ph._title.text()
        assert title == "Appium 未加载 Android UiAutomator2 驱动"
        hint = panel._workspace_ph._hint.text()
        assert hint == "" and panel.lbl.text() == ""
        from PyQt6.QtWidgets import QAbstractButton
        assert not panel._workspace_ph.findChildren(QAbstractButton)
        diagnostic, = [rec.getMessage() for rec in caplog.records if rec.name == "autopilot.检视"]
        for private in ("127.0.0.1", "4735", "offline-test"):
            assert private not in title + hint + diagnostic + caplog.text
        assert "appium driver list --installed" in diagnostic and "重启" in diagnostic
        assert "appium driver install uiautomator2@8.7.3" in diagnostic

        driver = Mock(page_source=_ANDROID)
        driver.get_screenshot_as_png.return_value = b""
        manager.driver_factory = Mock(side_effect=[RuntimeError("session is either terminated or not started"), driver])
        worker.run()
        assert manager.driver_factory.call_count == 2
        assert panel.tree.topLevelItemCount() == 1
    finally:
        panel.close()


def test_appium_cli_failure_reaches_inspector() -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    from autopilot.ui.main_window.device import DeviceMixin
    from autopilot.ui.errors import SnapshotFailure

    target = SimpleNamespace(_inspect_platform="Android", _inspect_udid="offline-test", _inspect_ctx=Mock(),
                             _guard_mobile_session_target=lambda _tag: True, _appium_server=Mock(),
                             _bind_sticky_mobile_ports=lambda *_a, **_k: None)
    target._appium_server_for_inspect = lambda: DeviceMixin._appium_server_for_inspect(target)
    target._appium_startup_failure = lambda tag: DeviceMixin._appium_startup_failure(target, tag)
    target._inspector_mobile_snapshot = lambda plat: DeviceMixin._inspector_mobile_snapshot(target, plat)
    from autopilot.keywords.mobile.appium_server import AppiumCliMissing
    target._appium_server.ensure_running.side_effect = AppiumCliMissing("未找到 Appium CLI。请检查 appium --version。")
    result = DeviceMixin._inspector_snapshot(target)
    assert isinstance(result, SnapshotFailure)
    assert "Appium CLI" in result.title and "appium --version" in result.detail
    target._appium_server.ensure_running.assert_called_once_with()


@pytest.mark.parametrize(("problem", "hint"), [
    ("Could not find a driver for automationName 'XCUITest' and platformName 'iOS'", "appium driver list"),
    ("设备 X 上未找到 WDA 测试运行器", "已签名的 WDA"),
    ("设备 X 上存在多个 WDA 包", "wdaBundleId"),
    ("未找到 go-ios 二进制（resources/re_go_ios）", "resources/re_go_ios"),
    ("开发者镜像挂载失败：本地无匹配本机芯片的 DDI", "DDI"),
])
def test_ios_inspector_dependency_errors(monkeypatch, caplog, problem, hint):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from autopilot.keywords.mobile import driver
    from autopilot.ui.main_window.device import DeviceMixin
    from autopilot.ui.errors import SnapshotFailure

    mgr = Mock(server="http://admin:SENSITIVE@localhost:4735/wd/hub?token=SENSITIVE")
    mgr.driver.side_effect = RuntimeError("no session")
    mgr.create.side_effect = RuntimeError(problem + "\nSENSITIVE")
    monkeypatch.setattr(driver, "get_manager", lambda _ctx: mgr)
    target = SimpleNamespace(_inspect_platform="iOS", _inspect_udid="test", _inspect_ctx=Mock(),
                             _guard_mobile_session_target=lambda _tag: True, _appium_startup_failure=lambda _tag: None,
                             _bind_sticky_mobile_ports=lambda *_a, **_k: None,
                             _ios_inspector_uses_appium=lambda: "XCUITest" in problem)
    target._inspector_mobile_snapshot = lambda plat: DeviceMixin._inspector_mobile_snapshot(target, plat)
    result = DeviceMixin._inspector_snapshot(target)
    assert isinstance(result, SnapshotFailure) and hint in result.detail
    for private in ("localhost", "4735", "SENSITIVE"):
        assert private not in caplog.text + result.title + result.detail
    mgr.create.assert_called_once()


@pytest.mark.parametrize(("engine", "browser", "problem", "expected"), [
    ("selenium", "chrome", RuntimeError("Unable to obtain driver for chrome"), "匹配的驱动"),
    ("playwright", "firefox", RuntimeError("BrowserType.launch: Executable doesn't exist"), "install firefox"),
    ("playwright", "chrome", RuntimeError("web_engine=playwright 需要安装 playwright"), ".[web_playwright]"),
    ("selenium", "chrome", RuntimeError("navigation failed at https://user:SENSITIVE@host/?auth=SENSITIVE"), "打开目标页面失败"),
])
def test_web_inspector_reports_startup_error(monkeypatch, caplog, engine, browser, problem, expected):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from autopilot.keywords.web import driver
    from autopilot.ui.errors import SnapshotFailure
    from autopilot.ui.main_window.device import DeviceMixin

    mgr = Mock()
    mgr.driver.side_effect = RuntimeError("no session")
    mgr.open.side_effect = problem
    monkeypatch.setattr(driver, "get_manager", lambda _ctx: mgr)
    target = SimpleNamespace(_web_engine=engine, _inspect_browser=browser, _inspect_ctx=None)
    result = DeviceMixin._inspector_web_snapshot(target)
    assert isinstance(result, SnapshotFailure) and expected in result.detail
    assert "SENSITIVE" not in caplog.text + result.detail
    mgr.open.assert_called_once_with("", browser)


def test_web_inspector_reopens_after_initial_navigation_failure(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from autopilot.keywords.web import driver
    from autopilot.inspector import web_snapshot
    from autopilot.ui.errors import SnapshotFailure
    from autopilot.ui.main_window.device import DeviceMixin

    mgr = driver.BrowserManager()
    first, second = Mock(), Mock()
    first.get.side_effect = RuntimeError("navigation failed")
    mgr.driver_factory = Mock(side_effect=[first, second])
    monkeypatch.setattr(driver, "get_manager", lambda _ctx: mgr)
    monkeypatch.setattr(web_snapshot, "web_snapshot", lambda _drv: (b"", "document"))
    target = SimpleNamespace(_web_engine="selenium", _inspect_ctx=None, _inspect_url="http://example.test")
    try:
        assert isinstance(DeviceMixin._inspector_web_snapshot(target), SnapshotFailure)
        first.quit.assert_called_once_with()
        assert DeviceMixin._inspector_web_snapshot(target) == (b"", "document", "web")
        second.get.assert_called_once_with(target._inspect_url)
    finally:
        mgr.quit_all()


def test_render_and_select() -> None:
    _app()
    from autopilot.ui.widgets.inspector_panel import InspectorPanel
    p = InspectorPanel()
    p.render_snapshot(b"", _ANDROID, "android")     # 空截图也应正常解析/建树
    tree_ok = p.tree.topLevelItemCount() == 1
    # 点截图按钮中心 → 命中 Button → 出候选定位符
    p._on_view_click(200, 240)
    from PyQt6.QtCore import Qt
    locs = [p.loc_list.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(p.loc_list.count())]
    sel_ok = p.loc_list.count() > 0 and any("id::com.x:id/login" in t for t in locs)
    # 填入步骤信号
    captured = {}
    # noinspection PyUnresolvedReferences
    p.fillStep.connect(lambda s: captured.update(loc=s))
    p.loc_list.setCurrentRow(0)
    p._fill()
    fill_ok = captured.get("loc", "").startswith(("id::", "xpath::"))
    ok = tree_ok and sel_ok and fill_ok
    print("检视器 渲染+点选+定位符动作:", "✅" if ok else "❌")
    assert ok


def test_refresh_async() -> None:
    """refresh() 异步取快照：provider 在 worker 线程跑（慢设备不阻塞 GUI），完成后渲染。"""
    import time
    app = _app()
    from autopilot.ui.widgets.inspector_panel import InspectorPanel
    p = InspectorPanel()
    calls = {"thread": ""}

    import threading

    def slow_provider():
        calls["thread"] = threading.current_thread().name
        time.sleep(0.2)                      # 模拟慢设备（如装 uiautomator2）
        return b"", _ANDROID, "android"

    p.snapshot_provider = slow_provider
    p.refresh()
    # 立即返回、worker 在跑 → 主线程未阻塞、尚未渲染
    immediate_ok = p._snap_worker.isRunning() and p.tree.topLevelItemCount() == 0
    deadline = time.monotonic() + 5
    while p._snap_worker.isRunning() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    rendered_ok = p.tree.topLevelItemCount() == 1
    offthread_ok = calls["thread"] is not None and calls["thread"] != threading.main_thread().name
    ok = immediate_ok and rendered_ok and offthread_ok
    print("检视器异步取快照(不阻塞GUI/worker线程):", "✅" if ok else "❌")
    assert ok


def test_cancel_refresh() -> None:
    """终止快照：取快照中 btn_cancel 可用；终止→丢弃结果、不渲染；后台收尾后 btn_refresh 恢复。"""
    import time
    import threading
    app = _app()
    from autopilot.ui.widgets.inspector_panel import InspectorPanel
    p = InspectorPanel()
    release = threading.Event()
    entered = threading.Event()

    def held_provider():
        entered.set()
        release.wait(5)                       # 阻塞，模拟慢设备初始化
        return b"", _ANDROID, "android"

    released = {"n": 0}
    # noinspection PyUnresolvedReferences
    p.cancelled.connect(lambda: released.__setitem__("n", released["n"] + 1))

    p.snapshot_provider = held_provider
    p.refresh()
    worker = p._snap_worker
    joined = False
    try:
        assert entered.wait(2), "取快照线程未进入 provider"
        assert worker.isRunning() and not p.btn_refresh.isEnabled(), "取快照未进入运行态"
        assert p.btn_cancel.isEnabled(), "取快照进行中必须可以终止"
        p.cancel_refresh()
        assert p._snap_cancelled and p.cancel_event.is_set(), "终止未通知后台调用"
        assert not p.btn_cancel.isEnabled(), "后台收尾中不应重复终止"
        release.set()
        joined = worker.wait(2000)
        assert joined, "取快照线程未在放行后结束"
        deadline = time.monotonic() + 2
        while released["n"] == 0 and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert p.tree.topLevelItemCount() == 0, "被终止的快照仍然渲染"
        assert p.btn_refresh.isEnabled() and not p.btn_cancel.isEnabled(), "收尾后按钮状态异常"
        assert p._snap_worker is None and not p._snap_cancelled, "收尾后残留运行态"
        assert released["n"] == 1, f"释放会话信号应恰好一次，实际 {released['n']} 次"
        ok = True
    finally:
        release.set()
        if not joined:
            worker.wait(2000)
        p.close()
        p.deleteLater()
        app.processEvents()
    print("检视器终止快照(进行中可终止/丢弃结果/恢复刷新):", "✅" if ok else "❌")
    assert ok


def test_crop_image_locator() -> None:
    """框选图片定位：render 后 crop_region 按截图像素裁出正确尺寸的 PNG；空选区返回空。"""
    from PyQt6.QtCore import QRectF, QBuffer
    from PyQt6.QtGui import QImage
    app = _app()
    from autopilot.ui.widgets.inspector_panel import InspectorPanel
    # 造一张 1080x2400 的 PNG（与 _ANDROID 根 bounds 一致，scale≈1）
    img = QImage(1080, 2400, QImage.Format.Format_RGB32)
    img.fill(0x3366CC)
    buf = QBuffer(); buf.open(QBuffer.OpenModeFlag.WriteOnly); img.save(buf, "PNG")
    png = bytes(buf.data())
    p = InspectorPanel()
    p.render_snapshot(png, _ANDROID, "android")
    enabled_ok = p.btn_pick_img.isEnabled()           # 有快照后按钮可用
    out = p.crop_region(QRectF(100, 200, 200, 80))     # 裁 200x80
    crop = QImage.fromData(out)
    size_ok = (not crop.isNull()) and crop.width() == 200 and crop.height() == 80
    empty_ok = p.crop_region(QRectF(0, 0, 0, 0)) == b""  # 空选区
    # 框选信号 → cropRequested 携带 PNG 字节
    got = {}
    # noinspection PyUnresolvedReferences
    p.cropRequested.connect(lambda b: got.__setitem__("n", len(b)))
    p._on_region_selected(QRectF(10, 10, 50, 50))
    sig_ok = got.get("n", 0) > 0 and not p.btn_pick_img.isChecked()
    ok = enabled_ok and size_ok and empty_ok and sig_ok
    _ = app
    print("检视器框选图片定位(裁剪尺寸/空选区/信号):", "✅" if ok else "❌")
    assert ok


def test_in_mainwindow() -> None:
    import tempfile
    _app()
    from autopilot.ui.main_window import MainWindow
    with tempfile.TemporaryDirectory() as tmp:
        win = MainWindow(project_dir=tmp, config_dir="")
        has_panel = win.inspector is not None and win.inspector.snapshot_provider is not None
        # 用例里选中步骤 → 填入定位符
        win.new_case()
        win.case_editor.insert_step("mobile_element_click", win.catalog.get("mobile_element_click"))
        win.center.setCurrentWidget(win.case_editor)
        win.case_editor.selectRow(0)
        win._inspector_fill_step("id::loginBtn")
        step = win.case_editor.selected_node()
        filled = any(p.param_id in ("locator", "element") and p.value == "id::loginBtn"
                     for p in step.params)
        win.close()
    ok = has_panel and filled
    print("检视器接入主窗口(填步骤):", "✅" if ok else "❌")
    assert ok


_LONG_ANDROID = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
  <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
    <node class="android.widget.TextView"
          resource-id="com.mi.android.globallauncher:id/very_long_resource_identifier_for_scroll_test"
          text="GetApps" bounds="[100,200][300,280]"/>
  </node>
</hierarchy>"""


_DEEP_ANDROID = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
  <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
    <node class="android.widget.LinearLayout" bounds="[0,0][1080,2400]">
      <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
        <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]">
          <node class="android.widget.TextView"
                resource-id="com.mi.android.globallauncher:id/very_long_resource_identifier_for_scroll_test"
                text="GetApps" bounds="[100,200][300,280]"/>
        </node>
      </node>
    </node>
  </node>
</hierarchy>"""


def test_tree_horizontal_scroll() -> None:
    """深层嵌套 + 长 resource-id：列宽计入缩进，文本不省略。"""
    _app()
    from PyQt6.QtCore import Qt
    from autopilot.ui.widgets.inspector_panel import InspectorPanel
    p = InspectorPanel()
    p.render_snapshot(b"", _DEEP_ANDROID, "android")
    p.tree.expandAll()
    p._sync_tree_horizontal_extent()
    scroll_ok = p.tree.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    wide_ok = p.tree.columnWidth(0) > p.tree.viewport().width()
    # 最深子节点文本应完整保留（无 …）
    it = p.tree.topLevelItem(0)
    while it is not None and it.childCount() > 0:
        it = it.child(0)
    leaf = it
    text_ok = leaf is not None and "…" not in leaf.text(0) and "very_long_resource" in leaf.text(0)
    ok = scroll_ok and wide_ok and text_ok
    print("控件树/属性横向滚动:", "✅" if ok else "❌")
    assert ok


def test_pane_empties() -> None:
    """无快照→整区主空态；有树未选中→三栏+右侧紧凑空态；点选后→属性内容。"""
    _app()
    from autopilot.ui.widgets.inspector_panel import (
        InspectorPanel, _WORKSPACE_IDLE, _DETAIL_NO_SEL,
    )
    p = InspectorPanel()
    idle_ok = (
        p._body_stack.currentIndex() == 0
        and _WORKSPACE_IDLE.split("\n")[0] in p._workspace_ph._title.text()
    )
    p.render_snapshot(b"", _ANDROID, "android")
    after_snap = (
        p._body_stack.currentIndex() == 1
        and p._detail_pages.currentIndex() == 1
        and _DETAIL_NO_SEL.split("\n")[0] in p._detail_ph._title.text()
    )
    p._on_view_click(200, 240)
    after_sel = (
        p._body_stack.currentIndex() == 1
        and p._detail_pages.currentIndex() == 0
        and p.attrs.rowCount() > 0
    )
    p._clear_inspector_content("cleared\nhint")
    after_clear = (
        p._body_stack.currentIndex() == 0
        and "cleared" in p._workspace_ph._title.text()
    )
    ok = idle_ok and after_snap and after_sel and after_clear
    print("检视器 整区主空态切换:", "✅" if ok else "❌")
    assert ok


def main() -> int:
    return int(pytest.main([__file__]))


if __name__ == "__main__":
    raise SystemExit(main())
