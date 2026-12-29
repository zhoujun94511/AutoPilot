"""阶段6 Mobile 关键字测试（FakeMobileDriver，无需真机/Appium）。

验证：会话创建、点击、输入、清除、取文本/存在、滑动、locator→By、OUT 回写。
真机运行作为环境就绪后的额外验证。
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.mobile.driver import get_manager
from autopilot.model.testcase import TestCase, Step, ParamValue
from autopilot.engine import Executor, FaultStrategy


# noinspection PyMethodMayBeStatic,PyUnusedLocal
class FakeMobileElement:
    def __init__(self, text="移动文本"):
        self.text = text
        self.clicked = False
        self.cleared = False
        self.typed = ""
        self.rect = {"x": 100, "y": 200, "width": 300, "height": 400}

    def click(self): self.clicked = True
    def clear(self): self.cleared = True
    def send_keys(self, t): self.typed += str(t)


# noinspection PyMethodMayBeStatic,PyUnusedLocal
class FakeMobileDriver:
    def __init__(self):
        self._els = {}
        self.swiped = None
        self.quit_called = False

    def find_element(self, by, value):
        return self._els.setdefault((by, value), FakeMobileElement(text=f"txt@{value}"))

    def swipe(self, sx, sy, ex, ey, dur):
        self.swiped = (sx, sy, ex, ey, dur)

    def quit(self): self.quit_called = True


def test_mobile_keyword_flow() -> None:
    ctx = ExecutionContext()
    fake = FakeMobileDriver()
    get_manager(ctx).driver_factory = lambda *_a, **_k: fake

    tc = TestCase(name="mobile_demo")
    tc.case.steps = [
        Step("appium_start", "起服务"),
        Step("mobile_app_start", "启动App", params=[
            ParamValue("type", "Android"),
            ParamValue("packageName", "com.example.app"),
            ParamValue("activityName", ".MainActivity")]),
        Step("mobile_element_text_input", "输入", params=[
            ParamValue("locator", "id::search"), ParamValue("text", "手机")]),
        Step("mobile_element_click", "点击", params=[
            ParamValue("locator", "xpath:://*[@text='搜索']"), ParamValue("timeout", "30")]),
        Step("mobile_element_get_element_text", "取文本", params=[
            ParamValue("locator", "id::title"), ParamValue("outVar", "title")]),
        Step("mobile_element_get_element_exist", "判存在", params=[
            ParamValue("locator", "id::cart"), ParamValue("outVar", "hasCart")]),
        Step("mobile_element_swipe", "上滑", params=[
            ParamValue("locator", "id::list"), ParamValue("direction", "上")]),
        Step("mobile_element_text_clear", "清空", params=[
            ParamValue("locator", "id::search")]),
        Step("mobile_app_close", "关闭App"),
    ]

    res = Executor(ctx, fault_strategy=FaultStrategy.CONTINUE).run_testcase(tc)
    for r in res.results:
        print(f"  [{r.status:6}] {r.keyword_id:34} {r.comment} {r.message}")

    # noinspection PyProtectedMember
    checks = {
        "输入": fake._els[("id", "search")].typed == "手机",
        "点击": fake._els[("xpath", "//*[@text='搜索']")].clicked,
        "OUT title": ctx.get_var("title") == "txt@title",
        "OUT hasCart": ctx.get_var("hasCart") is True,
        "滑动已触发": fake.swiped is not None,
        "清空": fake._els[("id", "search")].cleared,
        "关闭App": fake.quit_called,
        "无FAIL": res.counts().get("FAIL", 0) == 0,
    }
    assert all(checks.values()), checks


def main() -> int:
    return int(pytest.main([__file__]))


if __name__ == "__main__":
    raise SystemExit(main())
