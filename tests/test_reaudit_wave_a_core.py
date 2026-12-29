"""Round-2 Wave A 共享执行核、关键字栈、移动包名防注入与 Intent 栈回归测试。"""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from autopilot.engine.executor import Executor
from autopilot.engine.run import run_project_directory
from autopilot.engine.suite import discover_cases, expand_testplan_members, run_cases
from autopilot.intent.bindings import intent_signature, upsert_step_binding
from autopilot.intent.keyword import intent_act
from autopilot.intent.manual_bind import apply_manual_binding
from autopilot.intent.solidify import solidify_intent_step
from autopilot.intent.watch import filter_new_cases, load_seen_revisions, save_seen_revisions
from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.data.ftp import _resolve_ftp_local_path
from autopilot.keywords.data.ssh import _resolve_transfer_path
from autopilot.keywords.http.xml_keywords import _to_root
from autopilot.keywords.mobile.session import app_adb_uninstall, performance_data_capture
from autopilot.keywords.mobile.wda_client import WdaClient, WdaDriver
from autopilot.keywords.web.driver import BrowserManager, _PW_TLS
from autopilot.mgmt.binding_coverage import binding_coverage
from autopilot.model.loader import load_keyword, load_mapfile, load_testplan
from autopilot.model.testcase import ParamValue as Param, Shell, Step, StepInnerCase, TestCase
from autopilot.model.testplan import TestPlan


def test_safe_xml_parser_blocks_xxe_in_ks_tp_map_and_xml_keywords(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_HOST_CONTENT", encoding="utf-8")
    secret_uri = secret.as_uri()

    ks_file = tmp_path / "evil.ks"
    ks_file.write_text(
        f'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "{secret_uri}">]>'
        "<keyword><id>&xxe;</id><steps/></keyword>",
        encoding="utf-8",
    )
    kd = load_keyword(str(ks_file))
    assert "TOP_SECRET_HOST_CONTENT" not in (kd.ks_id or "")

    tp_file = tmp_path / "evil.tp"
    tp_file.write_text(
        f'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "{secret_uri}">]>'
        "<testplan><name>&xxe;</name></testplan>",
        encoding="utf-8",
    )
    tp = load_testplan(str(tp_file))
    assert "TOP_SECRET_HOST_CONTENT" not in (tp.name or "")

    map_file = tmp_path / "evil.map"
    map_file.write_text(
        f'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "{secret_uri}">]>'
        '<map><element name="btn"><comment>&xxe;</comment></element></map>',
        encoding="utf-8",
    )
    mf = load_mapfile(str(map_file))
    assert "TOP_SECRET_HOST_CONTENT" not in (mf.elements[0].comment or "")

    root = _to_root(
        f'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "{secret_uri}">]><r>&xxe;</r>'
    )
    assert "TOP_SECRET_HOST_CONTENT" not in (root.text or "")


def test_path_containment_blocks_traversal_in_testplan_datatable_and_innercase(tmp_path: Path, monkeypatch) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    outside_csv = tmp_path / "outside.csv"
    outside_csv.write_text("user\nadmin\n", encoding="utf-8")
    outside_tc = tmp_path / "outside.tc.yaml"
    outside_tc.write_text("name: outside\nshells:\n  case: []\n", encoding="utf-8")

    tp = TestPlan(name="plan", members=["../outside.tc.yaml"])
    with pytest.raises(ValueError):
        expand_testplan_members(tp, str(proj))

    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(proj))
    ex = Executor(ctx)
    with pytest.raises(ValueError):
        ex._datatable_rows("DATATABLE(../outside.csv,false)")

    # Runner 沙箱模式下同样拒绝沙箱外绝对路径
    monkeypatch.setenv("MC_RUNNER_PROJECT_ROOT", str(proj))
    with pytest.raises(ValueError):
        ex._datatable_rows(f"DATATABLE({outside_csv},false)")

    tc = TestCase(name="main", source_path=str(proj / "main.tc.yaml"))
    tc.case = Shell("case", [StepInnerCase(relative_path="../outside.tc.yaml")])
    rr = Executor(ctx).run_testcase(tc)
    assert not rr.passed
    assert "路径越界" in rr.results[0].message


def test_testplan_merges_dataconfig_and_fault_times_and_discover_dedups(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "config").mkdir(parents=True)
    (proj / ".git").mkdir()
    (proj / "config" / "DataConfig.properties").write_text("GREETING=hello_plan\n", encoding="utf-8")

    # 同名 .tc 与 .tc.yaml 共存：应只发现 .tc.yaml；隐藏目录与 is_execute=False 被过滤
    (proj / ".git" / "hidden.tc.yaml").write_text("name: hidden\nshells:\n  case: []\n", encoding="utf-8")
    (proj / "dup.tc").write_text('<?xml version="1.0"?><testcase is_run="true"><case/></testcase>', encoding="utf-8")
    (proj / "dup.tc.yaml").write_text(
        yaml.safe_dump(
            {
                "type": "testcase",
                "name": "dup_yaml",
                "shells": {
                    "case": [
                        {
                            "step": "xml_verify_xml_value",
                            "params": {
                                "xml": "<r>${GREETING}</r>",
                                "xpath": "/r",
                                "text": "hello_plan",
                            },
                        }
                    ]
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (proj / "skip_me.tc.yaml").write_text(
        yaml.safe_dump({"type": "testcase", "name": "skip_me", "is_execute": False, "shells": {"case": []}}),
        encoding="utf-8",
    )
    found = discover_cases(str(proj))
    assert [Path(p).name for p in found] == ["dup.tc.yaml", "skip_me.tc.yaml"]

    # 目录跑自动跳过 is_execute=False（未加载计划 DataConfig 时 GREETING 未展开）
    sr_dir = run_project_directory(str(proj))
    assert [r.case_name for r in sr_dir.results] == ["dup_yaml"]
    assert not sr_dir.results[0].passed

    # 计划跑：注入 dataconfig 变量并透传 fault_times，校验断言通过
    (proj / "plan.tp.yaml").write_text(
        yaml.safe_dump(
            {
                "type": "testplan",
                "name": "p1",
                "dataconfig": "DataConfig.properties",
                "fault_times": 1,
                "members": ["dup.tc.yaml"],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    sr_plan = run_project_directory(
        str(proj),
        entry_paths=["plan.tp.yaml"],
    )
    assert len(sr_plan.results) == 1 and sr_plan.results[0].passed


def test_xml_and_json_inplace_keywords_work_with_varname_and_dollar_var() -> None:
    ctx = ExecutionContext()
    ctx.set_var("var_xml", "<root><item a='1'>old</item></root>")
    ctx.set_var("var_json", '{"user": {"name": "alice", "age": 18}}')

    tc = TestCase(name="inplace_test")
    tc.case = Shell(
        "case",
        [
            Step("xml_set_xml_value", params=[Param("xml", "var_xml"), Param("xpath", "/root/item"), Param("value", "new1")]),
            Step("xml_set_xml_attr_value", params=[Param("xml", "${var_xml}"), Param("xpath", "/root/item"), Param("name", "a"), Param("value", "2")]),
            Step("json_set_json_value_byjsonpath", params=[Param("json", "var_json"), Param("jsonpath", "#.user.name"), Param("value", '"bob"')]),
            Step("json_add_json_value", params=[Param("json", "${var_json}"), Param("jsonpath", "#.user"), Param("key", "role"), Param("value", '"admin"')]),
            Step("json_delete_json_value", params=[Param("json", "var_json"), Param("jsonpath", "#.user.age")]),
        ],
    )
    rr = Executor(ctx).run_testcase(tc)
    assert rr.passed, [f"{s.keyword_id}: {s.message}" for s in rr.results]
    assert 'a="2"' in str(ctx.get_var("var_xml")) and ">new1<" in str(ctx.get_var("var_xml"))
    j_after = str(ctx.get_var("var_json"))
    assert '"bob"' in j_after and '"admin"' in j_after and '"age"' not in j_after
    # 确保没有把整段旧报文当作变量名污染进 ctx.variables
    assert not any(k.startswith(("<root", "{")) for k in ctx.variables)


def test_sftp_ftp_project_path_resolution_and_suite_pool_teardown(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    data_f = proj / "payload.txt"
    data_f.write_text("ok", encoding="utf-8")

    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(proj))
    assert Path(_resolve_transfer_path(ctx, "工程", "payload.txt")) == data_f
    assert Path(_resolve_ftp_local_path(ctx, "工程", "payload.txt")) == data_f
    with pytest.raises(ValueError):
        _resolve_transfer_path(ctx, "工程", "../escape.txt")

    closed: list[str] = []

    def _inject(c: ExecutionContext) -> None:
        ssh_mock = MagicMock()
        ssh_mock.close.side_effect = lambda: closed.append("ssh")
        db_mock = MagicMock()
        db_mock.close.side_effect = lambda: closed.append("db")
        ftp_mock = MagicMock()
        ftp_mock.quit.side_effect = lambda: closed.append("ftp")
        c.ssh = {"default": ssh_mock}  # type: ignore[attr-defined]
        c.db = {"default": db_mock}  # type: ignore[attr-defined]
        c.ftp = {"default": ftp_mock}  # type: ignore[attr-defined]

    tc = TestCase(name="noop")
    tc.case = Shell("case", [])
    run_cases([tc], on_context=_inject)
    assert sorted(closed) == ["db", "ftp", "ssh"]


def test_browser_manager_reopen_quits_previous_and_pw_tls_isolated() -> None:
    created: list[MagicMock] = []

    def _factory(_bt: str, _ua: str = ""):
        m = MagicMock()
        created.append(m)
        return m

    mgr = BrowserManager()
    mgr.driver_factory = _factory
    d1 = mgr.open("main", "chrome")
    d2 = mgr.open("main", "chrome")
    assert d1 is not d2
    d1.quit.assert_called_once()

    _PW_TLS.runtime = "main_thread_pw"
    other_val: list[object] = []

    def _worker() -> None:
        other_val.append(getattr(_PW_TLS, "runtime", None))

    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    _PW_TLS.runtime = None
    assert other_val == [None]


def test_ios_hyphenated_bundle_uninstall_and_perf_package_validation() -> None:
    ctx = ExecutionContext()
    with patch("autopilot.keywords.mobile.session._ios_uninstall_app", return_value="pmd3") as m_uninst:
        app_adb_uninstall(ctx, type="ios", packageName="com.my-corp.demo-app", udid="00008110-001122")
        m_uninst.assert_called_once()
        assert m_uninst.call_args[0][0] == "com.my-corp.demo-app"

    with pytest.raises(ValueError):
        app_adb_uninstall(ctx, type="ios", packageName="com.my-corp.app;rm -rf /")

    with pytest.raises(ValueError):
        performance_data_capture(ctx, package="com.demo;id")

    wda = WdaClient("http://127.0.0.1:8100")
    wda._http = MagicMock()
    drv = WdaDriver(wda)
    drv.quit()
    wda._http.close.assert_called_once()


def test_intent_revision_watch_risk_gate_nested_solidify_and_manual_expectation(tmp_path: Path) -> None:
    # 1. watch 感知 revision_id 变更
    save_seen_revisions(tmp_path, {"LC-1": "rev-1"})
    seen = load_seen_revisions(tmp_path)
    assert filter_new_cases([{"logical_case_id": "LC-1", "revision_id": "rev-1"}], seen) == []
    revised = filter_new_cases([{"logical_case_id": "LC-1", "revision_id": "rev-2"}], seen)
    assert len(revised) == 1

    # 2. manual_bind 拒绝 irreversible 高危关键字
    from autopilot.keywords.registry import KeywordError

    with pytest.raises(KeywordError):
        apply_manual_binding(tmp_path, "LC-2", "s1", locator="/x", keyword_id="http_delete")

    # 3. 嵌套 StepSet 内 intent_act 固化 + 风险门禁 + manual_expectation 已绑定覆盖
    tc_path = tmp_path / "nested.tc.yaml"
    sig = intent_signature("assert", "标题", "", "验证标题", "ui")
    tc_path.write_text(
        yaml.safe_dump(
            {
                "name": "nested",
                "logical_case_id": "LC-3",
                "revision_id": "r1",
                "platform": "web",
                "shells": {
                    "case": [
                        {
                            "group": "G1",
                            "children": [
                                {
                                    "step": "intent_act",
                                    "params": {
                                        "intent_id": "s1",
                                        "action": "assert",
                                        "target": "标题",
                                        "text": "验证标题",
                                        "channel": "UI",
                                        "manual_expectation": "标题应显示首页",
                                    },
                                }
                            ],
                        }
                    ]
                },
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    # 未绑定时 manual_expectation 覆盖率为 0/1 且执行抛 AssertionError
    tc_doc = yaml.safe_load(tc_path.read_text(encoding="utf-8"))
    assert binding_coverage(tmp_path, "LC-3", tc_doc) == (1, 0)
    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(tmp_path))
    ctx.set_var("__logical_case_id__", "LC-3")
    with pytest.raises(AssertionError):
        intent_act(ctx, intent_id="s1", action="assert", target="标题", text="验证标题", manual_expectation="标题应显示首页")

    # 手工绑定合法断言关键字后：覆盖率计为 1/1，且支持嵌套固化（若篡改为高危关键字则固化拒绝）
    apply_manual_binding(tmp_path, "LC-3", "s1", locator="css::h1", keyword_id="web_verify_elem_Existed", platform="web", action="assert")
    assert binding_coverage(tmp_path, "LC-3", tc_doc) == (1, 1)

    res = solidify_intent_step(tmp_path, "LC-3", "s1")
    assert res["ok"] is True
    after_doc = yaml.safe_load(tc_path.read_text(encoding="utf-8"))
    inner_step = after_doc["shells"]["case"][0]["children"][0]
    assert inner_step["step"] == "web_verify_elem_Existed"

    # 若篡改 binding 为 irreversible，solidify 拒绝
    upsert_step_binding(
        tmp_path,
        "LC-4",
        "s1",
        platform="http",
        keyword_id="http_delete",
        params={"url": "http://example.com"},
        candidates=[],
        revision_id="r1",
        signature=sig,
    )
    bad_res = solidify_intent_step(tmp_path, "LC-4", "s1")
    assert bad_res["ok"] is False
