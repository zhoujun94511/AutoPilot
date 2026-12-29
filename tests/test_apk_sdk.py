"""APK 解析(pyaxmlparser) + SDK 控件遍历 测试。"""

import plistlib
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.mobile.driver import get_manager
from autopilot.model.testcase import TestCase, Step, ParamValue
from autopilot.engine import Executor, FaultStrategy

ROOT = Path(__file__).resolve().parents[1]


def parse_package(path: Path) -> ExecutionContext:
    ctx = ExecutionContext()
    case = TestCase(name="解析安装包")
    case.case.steps = [Step("mobile_app_get_package_and_activity", params=[
        ParamValue("appFile", str(path)),
    ])]
    result = Executor(ctx, fault_strategy=FaultStrategy.STOP).run_testcase(case)
    assert result.counts().get("PASS") == 1, result.results
    return ctx


def test_ipa_parse(tmp_path):
    ipa = tmp_path / "checkout.ipa"
    bundle = "com.example.checkout"
    with zipfile.ZipFile(ipa, "w") as archive:
        archive.writestr("Payload/Checkout.app/Info.plist", plistlib.dumps({"CFBundleIdentifier": bundle}))
    ctx = parse_package(ipa)
    assert ctx.get_var("app_package") == bundle
    assert ctx.get_var("app_activity") == ""


def test_apk_parse():
    ctx = parse_package(ROOT / "resources" / "re_uiautomator" / "app-uiautomator.apk")
    assert ctx.get_var("app_package") == "com.github.uiautomator"
    assert ctx.get_var("app_activity") == "com.github.uiautomator.MainActivity"


PAGE_SOURCE = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy>
  <node clickable="false" bounds="[0,0][1080,200]">
    <node resource-id="a" text="按钮1" clickable="true" bounds="[10,210][200,300]"/>
    <node resource-id="b" text="按钮2" clickable="true" bounds="[10,310][200,400]"/>
    <node resource-id="c" text="文本" clickable="false" bounds="[10,410][200,500]"/>
  </node>
</hierarchy>"""


class FakeSDKDriver:
    def __init__(self): self.taps = []
    @property
    def page_source(self): return PAGE_SOURCE
    def tap(self, points, _dur=None): self.taps.append(points[0])
    def back(self): pass


def test_sdk_ergodic():
    ctx = ExecutionContext()
    fake = FakeSDKDriver()
    get_manager(ctx).driver_factory = lambda *_a, **_k: fake
    tc = TestCase(name="sdk")
    tc.case.steps = [
        Step("mobile_app_start", "启动", params=[ParamValue("type", "Android")]),
        Step("mobile_SDK_ergodic", "遍历", params=[
            ParamValue("type", "android"), ParamValue("depth", "1")]),
    ]
    res = Executor(ctx, fault_strategy=FaultStrategy.CONTINUE).run_testcase(tc)
    assert res.counts().get("PASS") == 2, res.results
    assert fake.taps == [(105, 255), (105, 355)]


def main() -> int:
    return pytest.main([__file__])


if __name__ == "__main__":
    raise SystemExit(main())
