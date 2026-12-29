"""阶段14.1 iOS 工具链代码化回归（离线纯逻辑：二进制定位 + 命令构造 + caps）。

真机端到端"跑通"需 iOS 设备 + 已装 WDA，由使用方在真机上验证；此处验证可离线的部分。
"""

import os
import socket
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, Mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from autopilot.mobile import ios_bootstrap as ib


def test_resolve_binary() -> None:
    # Windows 上内置 resources/re_go_ios/executable/win/ios.exe 应被定位到
    p = ib.resolve_go_ios()
    ok = ib.available() and p is not None and p.name.lower().startswith("ios")
    print("go-ios 二进制定位:", "✅" if ok else "❌", p)
    assert ok


def test_commands() -> None:
    t = " ".join(ib.tunnel_cmd(28100))
    img = " ".join(ib.image_cmd())
    wda = " ".join(ib.runwda_cmd("com.x.WDA", udid="UDID1", env={"USE_PORT": 8100}))
    fwd = ib.forward_cmd(8100, 8100, "UDID1")
    uninst = ib.uninstall_cmd("com.demo.ios", "UDID1")
    ok = ("tunnel start --userspace" in t and "--tunnel-info-port 28100" in t
          and "image auto" in img and "devimages" in img
          and "runwda" in wda and "--bundleid=com.x.WDA" in wda
          and "--udid UDID1" in wda and "USE_PORT=8100" in wda
          and fwd[:3] == ["pymobiledevice3", "usbmux", "forward"] and "8100" in fwd
          and uninst[1:3] == ["uninstall", "com.demo.ios"]
          and uninst[-1] == "--udid=UDID1")
    print("命令构造(tunnel/image/runwda/forward):", "✅" if ok else "❌")
    assert ok


def test_caps() -> None:
    caps = ib.build_ios_caps("UDID1", 8100, extra={"appium:bundleId": "com.app"})
    ok = (caps["platformName"] == "iOS"
          and caps["appium:automationName"] == "XCUITest"
          and caps["appium:udid"] == "UDID1"
          and caps["appium:webDriverAgentUrl"] == "http://127.0.0.1:8100"
          # 纯外部直连不得带 usePreinstalledWDA，否则 xcuitest 驱动会卸载自定义 WDA
          and "appium:usePreinstalledWDA" not in caps
          and caps["appium:bundleId"] == "com.app")
    print("Appium iOS caps 构造:", "✅" if ok else "❌")
    assert ok


def test_managed_caps() -> None:
    # updatedWDABundleId 应去掉传入的 .xctrunner 后缀（Appium 自己补）
    c = ib.build_ios_caps_managed("UDID1", "com.x.WDA.test.xctrunner")
    ok = (c["appium:usePreinstalledWDA"] is True
          and c["appium:updatedWDABundleId"] == "com.x.WDA.test"
          and "tunneld" in " ".join(ib.tunneld_cmd()))
    print("managed caps + tunneld 命令:", "✅" if ok else "❌")
    assert ok


def test_prep_offline(monkeypatch) -> None:
    prep = ib.IosDevicePrep("UDID1", "com.x.WDA", log=lambda _m: None)
    probe = Mock(return_value=False)
    kill_port = Mock()
    kill_tunnel = Mock()
    monkeypatch.setattr(ib, "is_port_listening", probe)
    monkeypatch.setattr(ib, "kill_listeners", kill_port)
    monkeypatch.setattr(ib, "kill_goios_tunnel_agents", kill_tunnel)
    prep.reclaim()
    assert prep.udid == "UDID1" and prep.wda_port == 8100
    assert {args[0] for args, _ in probe.call_args_list} == {prep.info_port, 60105}
    kill_port.assert_not_called()
    kill_tunnel.assert_not_called()


@contextmanager
def _probe_endpoint(path, status, content_type, body):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path != path:
                self.send_error(404)
                return
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


def test_wda_alive_gate() -> None:
    with socket.socket() as idle:
        idle.bind(("127.0.0.1", 0))
        assert not ib.wda_alive(idle.getsockname()[1])
    with _probe_endpoint("/status", 500, "text/plain", b"") as port:
        assert ib.is_port_listening(port) and not ib.wda_alive(port)
    with _probe_endpoint("/status", 200, "application/json", b'{"value":{"ready":true}}') as port:
        assert ib.wda_alive(port)


def test_mjpeg_alive_gate() -> None:
    with socket.socket() as idle:
        idle.bind(("127.0.0.1", 0))
        assert not ib.mjpeg_alive(idle.getsockname()[1])
    with _probe_endpoint("/", 500, "text/plain", b"") as port:
        assert ib.is_port_listening(port) and not ib.mjpeg_alive(port)
    with _probe_endpoint("/", 200, "multipart/x-mixed-replace; boundary=frame", b"\xff\xd8\xff") as port:
        assert ib.mjpeg_alive(port)


def test_wda_discovery() -> None:
    """parse_wda_bundles：双后缀命中 / 无 WDA→空 / 多个全列（自动发现纯逻辑）。"""
    single = ib.parse_wda_bundles(
        "com.x.app A 1.0\n"
        "com.facebook.WebDriverAgentRunner.crts.test.xctrunner.xctrunner Runner 1.0")
    none = ib.parse_wda_bundles("com.x.app A 1.0\ncn.y.b B 2.0")
    multi = ib.parse_wda_bundles("a.WebDriverAgentRunner.x.xctrunner R 1\n"
                                 "b.WebDriverAgentRunner.y.xctrunner R 1")
    ok = (single == ["com.facebook.WebDriverAgentRunner.crts.test.xctrunner.xctrunner"]
          and none == [] and len(multi) == 2)
    # pymobiledevice3 JSON：只取顶层 key；Entitlements 里的 team 前缀串不能误当包名
    import json
    pj = json.dumps({
        "com.x.app": {"CFBundleDisplayName": "X"},
        "com.facebook.WebDriverAgentRunner.crts.test.xctrunner.xctrunner": {
            "Entitlements": {"application-identifier":
                             "3Y478B6ZDD.com.facebook.WebDriverAgentRunner.crts.test.xctrunner.xctrunner"}},
    })
    pmd3 = ib.wda_bundles_from_pmd3_json(pj)
    pmd3_ok = pmd3 == ["com.facebook.WebDriverAgentRunner.crts.test.xctrunner.xctrunner"]
    # 自动发现不得改写包名（输入 key 与输出一致）
    raw_key = "com.team.WebDriverAgentRunner.foo.test.xctrunner"
    no_mutate = ib.wda_bundles_from_pmd3_json(json.dumps({raw_key: {}})) == [raw_key]
    print("WDA 自动发现解析(双后缀/无/多个/pmd3-JSON):", "✅" if ok and pmd3_ok and no_mutate else "❌")
    assert ok and pmd3_ok and no_mutate


def test_reclaim_stale_local_ios_prep(monkeypatch) -> None:
    kill_tunnel = Mock(return_value=[41])
    kill_port = Mock(side_effect=[[42], [], [43], []])
    monkeypatch.setattr(ib, "kill_goios_tunnel_agents", kill_tunnel)
    monkeypatch.setattr(ib, "kill_listeners", kill_port)
    tunnels, ports = ib.reclaim_stale_local_ios_prep(info_port=31001, wda_port=31002, mjpeg_port=31003)
    kill_tunnel.assert_called_once_with(info_port=31001)
    assert kill_port.call_args_list == [call(port, tool_only=True) for port in (31001, 31002, 31003, 60105)]
    assert tunnels == [41] and ports == [42, 43]


def test_reclaim_only_matching_tunnel_and_tool_listeners(monkeypatch) -> None:
    commands = {
        41: ["ios.exe", "tunnel", "start", "--tunnel-info-port=2810"],
        42: ["pymobiledevice3", "usbmux", "forward"],
        43: ["ios.exe", "tunnel", "start", "--tunnel-info-port", "28101"],
        44: ["python", "unrelated_web_server.py"],
        45: ["pymobiledevice3", "usbmux", "forward"],
        46: ["runwda", "forward"],
        47: ["ios.exe", "tunnel", "start", "--tunnel-info-port", "28102", "--udid", "2810"],
    }
    processes = {}
    for pid, args in commands.items():
        proc = Mock(info={"pid": pid, "name": args[0], "cmdline": args})
        proc.cmdline.return_value = args
        proc.name.return_value = args[0]
        processes[pid] = proc
    ports = [(42, 31002, "LISTEN"), (44, 31003, "LISTEN"),
             (45, 31009, "LISTEN"), (46, 31003, "ESTABLISHED")]
    connections = [SimpleNamespace(pid=pid, status=status, laddr=SimpleNamespace(port=port))
                   for pid, port, status in ports]
    fake_psutil = SimpleNamespace(
        CONN_LISTEN="LISTEN", Process=processes.__getitem__,
        process_iter=Mock(return_value=processes.values()), net_connections=Mock(return_value=connections),
    )
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)
    monkeypatch.setattr(ib, "resolve_go_ios", lambda: Path("ios.exe"))
    tunnels, listeners = ib.reclaim_stale_local_ios_prep(info_port=2810, wda_port=31002, mjpeg_port=31003)
    assert tunnels == [41] and listeners == [42]
    for pid in (41, 42):
        processes[pid].kill.assert_called_once_with()
    for pid in (43, 44, 45, 46, 47):
        processes[pid].kill.assert_not_called()


def test_preferred_ddi_restore_dirs(monkeypatch) -> None:
    """DDI 按芯片和主板匹配，离线回退到本地列表。"""
    monkeypatch.setattr(ib, "query_personalization_ids", lambda _serial: None)
    root = ib.DEVIMAGE_DIR
    dirs = ib.list_local_ddi_restore_dirs(root)
    names = [p.parent.name for p in dirs]
    ok_order = True
    if "ddi-17E5179g" in names and "ddi-15F31d" in names:
        ok_order = names.index("ddi-17E5179g") < names.index("ddi-15F31d")

    # iPhone 16 系：ChipID 0x8140 BoardId 4 → 仅新个性化 DDI 应命中；旧 15F31d 不得误匹配
    chip, board = 0x8140, 4
    hit = {p.parent.name for p in dirs if ib.ddi_identity_matches(p, chip, board)}
    if any(n.lower() == "ddi-17e5179g" for n in names):
        ok_match = "ddi-17E5179g" in hit and "ddi-15F31d" not in hit
    else:
        # 大体积 DDI 可不进仓库；此时 0x8140 不应命中旧镜像
        ok_match = "ddi-15F31d" not in hit

    mount = " ".join(ib.image_mount_cmd(r"D:\x\Restore", "UDID1"))
    ok_cmd = ("image mount" in mount and "--path" in mount
              and "Restore" in mount and "--udid UDID1" in mount)

    # 离线：无真机时 query 返回 None，应回退到本地列表
    ranked = ib.ddi_restore_dirs_for_device("00000000-0000000000000000")
    ok_fallback = ranked == dirs

    ok = ok_order and ok_match and ok_cmd and ok_fallback and all(
        p.name == "Restore" for p in dirs)
    print("DDI 身份匹配 + mount 命令:", "✅" if ok else "❌", names[:3], "hit", hit)
    assert ok


def main() -> int:
    return int(pytest.main([__file__]))


if __name__ == "__main__":
    raise SystemExit(main())
