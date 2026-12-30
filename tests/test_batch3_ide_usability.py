"""Batch 3 IDE usability & sync fixes: IDE-M7 (dirty-tab save prompt + load isolation) & IDE-M10."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from PyQt6.QtWidgets import QMessageBox

from autopilot.mgmt.save_sync import (
    build_logical_case_patch,
    push_logical_case_update,
)
from autopilot.model import serializer
from autopilot.model.testcase import Desc, ParamValue, Shell, Step, TestCase
from autopilot.ui.main_window.files import FilesMixin
from autopilot.ui.main_window.mgmt_delivery import MgmtDeliveryMixin
from autopilot.ui.main_window.run import RunMixin


def _make_files_host(docs: list[dict], *, active: int = 0):
    selected: list[int] = []
    shown: list[dict] = []
    saved_calls: list[str] = []

    class _TabBar:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        def currentIndex(self) -> int:
            return self._idx

    tab_bar = _TabBar(active)

    def _select_tab(idx: int) -> None:
        tab_bar._idx = idx
        selected.append(idx)

    def _show_doc(doc: dict) -> None:
        shown.append(doc)

    host = SimpleNamespace(
        _open_docs=docs,
        _tab_bar=tab_bar,
        _select_tab=_select_tab,
        _show_doc=_show_doc,
        console=Mock(),
        save_current=Mock(side_effect=lambda: (saved_calls.append("save"), True)[1]),
        save_as_dialog=Mock(side_effect=lambda: (saved_calls.append("save_as"), True)[1]),
    )
    host._dirty_doc_indexes = lambda: FilesMixin._dirty_doc_indexes(host)
    return host, selected, shown, saved_calls


def test_ensure_saved_before_action_clean_returns_true_without_prompt(monkeypatch) -> None:
    docs = [{"path": "/tmp/a.tc.yaml", "title": "a", "model": {"x": 1}, "saved_model": {"x": 1}}]
    host, _, _, _ = _make_files_host(docs)
    ask = Mock()
    monkeypatch.setattr(QMessageBox, "question", ask)
    assert FilesMixin._ensure_saved_before_action(host, "批量运行") is True
    ask.assert_not_called()


def test_ensure_saved_before_action_save_all_saves_and_restores_tab(monkeypatch) -> None:
    docs = [
        {"path": "/tmp/a.tc.yaml", "title": "a", "model": {"x": 2}, "saved_model": {"x": 1}},
        {"path": "/tmp/b.tc.yaml", "title": "b", "model": {"x": 1}, "saved_model": {"x": 1}},
        {"path": "", "title": "未命名用例", "model": {"x": 3}, "saved_model": {"x": 3}},
    ]
    host, selected, _shown, saved_calls = _make_files_host(docs, active=1)
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.SaveAll)
    )
    assert FilesMixin._ensure_saved_before_action(host, "批量运行") is True
    assert saved_calls == ["save", "save_as"]
    assert selected == [0, 2, 1]


def test_ensure_saved_before_action_aborts_if_save_fails(monkeypatch) -> None:
    docs = [{"path": "/tmp/a.tc.yaml", "title": "a", "model": {"x": 2}, "saved_model": {"x": 1}}]
    host, _, _, _ = _make_files_host(docs, active=0)
    host.save_current = Mock(return_value=False)
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.SaveAll)
    )
    assert FilesMixin._ensure_saved_before_action(host, "上传工程制品") is False


def test_ensure_saved_before_action_discard_and_cancel_and_unattended(monkeypatch) -> None:
    docs = [{"path": "/tmp/a.tc.yaml", "title": "a", "model": {"x": 2}, "saved_model": {"x": 1}}]
    host, _, _, _ = _make_files_host(docs)
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Discard)
    )
    assert FilesMixin._ensure_saved_before_action(host, "批量运行") is True
    host.save_current.assert_not_called()

    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Cancel)
    )
    assert FilesMixin._ensure_saved_before_action(host, "批量运行") is False

    ask = Mock()
    monkeypatch.setattr(QMessageBox, "question", ask)
    assert FilesMixin._ensure_saved_before_action(host, "批量运行", unattended=True) is True
    ask.assert_not_called()


def test_run_suite_and_checked_isolate_corrupt_files_and_respect_save_guard(tmp_path) -> None:
    good = tmp_path / "good.tc.yaml"
    serializer.save_testcase(TestCase(name="GoodCase"), str(good))
    bad = tmp_path / "bad.tc.yaml"
    bad.write_text(":::not valid yaml::: [", encoding="utf-8")

    started: list[list[TestCase]] = []
    host = SimpleNamespace(
        project_dir=str(tmp_path),
        _worker=None,
        console=Mock(),
        _ensure_saved_before_action=Mock(return_value=False),
        _platform_guard=Mock(return_value=True),
        _project_maps=Mock(return_value=[]),
        _start_worker=Mock(side_effect=lambda cases, *a, **k: (started.append(cases), True)[1]),
    )
    host._load_cases_safely = lambda paths, *, filter_execute=False: RunMixin._load_cases_safely(
        host, paths, filter_execute=filter_execute
    )

    # Guard cancels run_suite & run_checked
    assert RunMixin.run_suite(host) is False
    RunMixin.run_checked(host, [str(good), str(bad)])
    assert not started

    # Guard allows -> corrupt file is skipped with error log, valid case runs
    host._ensure_saved_before_action = Mock(return_value=True)
    assert RunMixin.run_suite(host) is True
    assert len(started) == 1 and [c.name for c in started[0]] == ["GoodCase"]
    assert any("加载用例失败" in str(call.args[0]) for call in host.console.log.call_args_list)

    # run_checked with only corrupt file logs error and does not crash
    started.clear()
    host.console.log.reset_mock()
    RunMixin.run_checked(host, [str(bad)])
    assert not started
    assert any("加载失败" in str(call.args[0]) for call in host.console.log.call_args_list)


def test_mgmt_upload_and_submit_abort_when_unsaved_guard_cancels(tmp_path) -> None:
    host = SimpleNamespace(
        project_dir=str(tmp_path),
        _mgmt_require_user_session=Mock(return_value=True),
        _mgmt_require_project=Mock(return_value=str(tmp_path)),
        _ensure_saved_before_action=Mock(return_value=False),
        _authoring_release_approval=Mock(),
        _mgmt_require_project_id=Mock(),
    )
    MgmtDeliveryMixin.mgmt_upload_project(host)
    MgmtDeliveryMixin.mgmt_submit_remote_job(host)
    MgmtDeliveryMixin.mgmt_enqueue_approved_cases(host)
    assert host._ensure_saved_before_action.call_count == 3
    host._authoring_release_approval.assert_not_called()
    host._mgmt_require_project_id.assert_not_called()


def test_ide_m10_bound_logical_case_allows_clearing_fields() -> None:
    tc = TestCase(
        name="Cleared Case",
        logical_case_id="lc-clear",
        revision_id="rev-1",
        desc=Desc(description="", precondition=""),
    )
    tc.case = Shell("case", steps=[])
    patch = build_logical_case_patch(tc)
    assert patch["title"] == "Cleared Case"
    assert patch["description"] == ""
    assert patch["preconditions"] == []
    assert patch["intent_steps"] == []
    assert patch["logical_steps"] == []

    captured: dict = {}

    class _Client:
        def update_logical_case(self, cid: str, body: dict) -> dict:
            captured["cid"] = cid
            captured["body"] = body
            return {"logical_case_id": cid, "revision_id": "rev-2"}

    push_logical_case_update(_Client(), tc)
    assert captured["cid"] == "lc-clear"
    assert captured["body"]["expected_revision_id"] == "rev-1"
    assert captured["body"]["description"] == ""
    assert captured["body"]["preconditions"] == []
    assert captured["body"]["intent_steps"] == []


def test_ide_m10_solidified_bound_case_preserves_design_steps_but_clears_desc() -> None:
    tc = TestCase(
        name="Solidified",
        logical_case_id="lc-solid",
        desc=Desc(description="", precondition=""),
    )
    tc.case.steps = [
        Step(
            keyword_id="mobile_element_click",
            remark="intent:s1|click|solidified:intent:s1",
            params=[ParamValue("locator", "id::ok")],
        )
    ]
    patch = build_logical_case_patch(tc)
    assert patch["description"] == ""
    assert patch["preconditions"] == []
    assert "intent_steps" not in patch
    assert "logical_steps" not in patch


def test_ide_m10_unbound_case_omits_empty_fields() -> None:
    tc = TestCase(name="Local Only", logical_case_id="", desc=Desc(description="", precondition=""))
    patch = build_logical_case_patch(tc)
    assert patch == {"title": "Local Only"}
