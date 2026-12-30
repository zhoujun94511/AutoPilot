"""主窗口 · AI 辅助编写 Mixin（链路 3）。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from ...model import serializer
from ...runtime import settings
from ..platform_labels import default_authoring_platform

if TYPE_CHECKING:
    from .window import MainWindow
    from ...keywords.context import ExecutionContext

    _Base = MainWindow
else:
    _Base = object


class AuthoringMixin(_Base):
    # 下列实例属性由 MainWindow.__init__ 拥有；此处仅注解声明以满足静态检查（运行时不建属性）
    _inspect_ctx: ExecutionContext | None
    _inspect_platform: str
    _inspect_chosen: bool
    _inspect_udid: str

    def authoring_ai_assist(self) -> None:
        from ..widgets.ai_authoring_dialog import AiAuthoringDialog  # 延迟：仅 AI 编写弹窗

        proj = getattr(self, "project_dir", "") or ""
        default_plat = "auto"
        if proj:
            try:
                default_plat = default_authoring_platform(
                    settings.project_platform(proj) or ""
                )
            except (ImportError, OSError, AttributeError, TypeError, RuntimeError):
                default_plat = "auto"

        def ensure_appium() -> bool:
            # 复用检视器同款 Appium 拉起；iOS 也可能走 WDA-direct
            if hasattr(self, "_ensure_appium_server"):
                return bool(self._ensure_appium_server("AI编写"))
            return True

        def get_ctx():
            return getattr(self, "_inspect_ctx", None)

        def open_project(directory: str) -> None:
            if directory and hasattr(self, "open_project"):
                self.open_project(directory)

        def create_project() -> str:
            # 复用主窗口新建工程对话框（含平台设置与打开工程）
            before = getattr(self, "project_dir", "") or ""
            if hasattr(self, "new_project_dialog"):
                self.new_project_dialog()
            return getattr(self, "project_dir", "") or before

        dlg = AiAuthoringDialog(
            self,
            project_dir=proj,
            default_platform=default_plat,
            get_ctx=get_ctx,
            ensure_appium=ensure_appium,
            on_request_run=self._authoring_open_and_run,
            open_project_fn=open_project,
            create_project_fn=create_project,
        )
        if dlg.exec():
            path = dlg.saved_path()
            if path and hasattr(self, "console") and self.console is not None:
                self.console.log(f"[authoring] 已生成：{path}", source="authoring")
            # 编写会话在对话框关闭时已回收（自建关 driver；复用检视器只软清理），
            # 不再把临时 ctx 挂到 _inspect_ctx，避免占住设备端口影响后续 F5/检视。
            tree = getattr(self, "project_tree", None)
            if tree is not None and hasattr(tree, "refresh"):
                try:
                    tree.refresh()
                except (OSError, RuntimeError, AttributeError, TypeError):
                    pass

    def authoring_ai_refine(self) -> None:
        """一键精修当前打开的测试用例，支持本地规则秒级精修或后台异步 AI 增强精修。"""
        import copy
        import threading

        from PyQt6.QtCore import QObject, Qt, pyqtSignal
        from PyQt6.QtWidgets import QMessageBox

        from ...authoring.case_refiner import refine_testcase_model
        from ..confirm import confirm_tri

        cur_widget = self.center.currentWidget() if hasattr(self, "center") else None
        case = getattr(self.case_editor, "case", None) if hasattr(self, "case_editor") else None
        if cur_widget is not self.case_editor or case is None:
            QMessageBox.information(
                self,
                "AI 精修当前用例",
                "请先打开一个测试用例（.tc.yaml）后再执行精修。",
            )
            return

        if getattr(self, "_ai_refine_running", False):
            QMessageBox.information(
                self,
                "AI 精修当前用例",
                "当前已有后台 AI 精修任务正在执行，请稍候完成后再试。",
            )
            return

        choice = confirm_tri(
            self,
            "AI 精修当前用例",
            (
                "请选择精修模式：\n"
                "• 规则快速精修（本地秒级）：合并冗余等待/截屏、提取凭据与变量、补全说明与断言\n"
                "• AI 增强精修（调用模型）：在规则精修基础上调用模型进一步优化步骤与断言（后台运行不卡顿）"
            ),
            yes_text="规则快速精修（本地秒级）",
            no_text="AI 增强精修（调用模型）",
            cancel_text="取消",
            default="yes",
        )
        if choice == "cancel":
            return

        if choice == "yes":
            refined_tc, result = refine_testcase_model(case, use_llm=False)
            self._authoring_apply_refine_result(case, refined_tc, result)
            return

        # 后台线程执行 AI 增强精修，完成后通过 Qt 队列信号切回 UI 线程
        class _RefineBridge(QObject):
            done = pyqtSignal(object, object, object)

        bridge = _RefineBridge(self)
        self._ai_refine_running = True
        self._ai_refine_bridge = bridge
        case_snapshot = copy.deepcopy(case)

        def _on_done(done_tc, done_result, err) -> None:
            try:
                self._ai_refine_running = False
                self._ai_refine_bridge = None
                bridge.deleteLater()
                if err is not None:
                    QMessageBox.warning(
                        self,
                        "AI 精修当前用例",
                        f"AI 增强精修失败：{err}",
                    )
                    return
                current_case = (
                    getattr(self.case_editor, "case", None)
                    if hasattr(self, "case_editor")
                    else None
                )
                if current_case is not case:
                    if hasattr(self, "console") and self.console is not None:
                        self.console.log(
                            "[authoring] 后台 AI 精修已完成，但当前编辑器已切换用例，已取消应用。",
                            source="authoring",
                        )
                    return
                self._authoring_apply_refine_result(case, done_tc, done_result)
            finally:
                self._ai_refine_running = False

        # noinspection PyUnresolvedReferences
        bridge.done.connect(_on_done, Qt.ConnectionType.QueuedConnection)
        if hasattr(self, "console") and self.console is not None:
            self.console.log(
                "[authoring] 正在后台执行 AI 增强精修，请稍候…",
                source="authoring",
            )

        def _worker() -> None:
            try:
                ai_tc, ai_result = refine_testcase_model(case_snapshot, use_llm=True)
            except Exception as exc:  # noqa: BLE001
                # noinspection PyUnresolvedReferences
                bridge.done.emit(None, None, str(exc))
                return
            # noinspection PyUnresolvedReferences
            bridge.done.emit(ai_tc, ai_result, None)

        threading.Thread(target=_worker, daemon=True, name="ai-case-refine").start()

    def _authoring_apply_refine_result(self, case, refined_tc, result) -> None:
        """在 UI 线程展示精修摘要，经用户确认后应用到当前编辑器。"""
        from PyQt6.QtWidgets import QMessageBox

        from ...authoring.case_refiner import format_refine_summary
        from ..confirm import confirm

        summary = format_refine_summary(result)
        if not result.changes and not result.extracted_vars:
            QMessageBox.information(
                self,
                "AI 精修当前用例",
                f"{summary}\n\n当前用例无需自动修改。",
            )
            return

        if not confirm(
            self,
            "AI 精修当前用例",
            f"{summary}\n\n确认应用以上精修到当前编辑器？（应用后可 Ctrl+Z 撤销或 Ctrl+S 保存）",
            yes_text="应用精修",
            no_text="取消",
        ):
            return

        if hasattr(self.case_editor, "_push_undo"):
            # noinspection PyProtectedMember
            self.case_editor._push_undo()
        case.before.steps = list(refined_tc.before.steps)
        case.case.steps = list(refined_tc.case.steps)
        case.after.steps = list(refined_tc.after.steps)
        case.fault.steps = list(refined_tc.fault.steps)
        self.case_editor.rerender()
        if hasattr(self, "console") and self.console is not None:
            self.console.log(
                f"[authoring] 已精修当前用例：{result.original_count} → {result.refined_count} 步"
                + (f"，提取变量 {len(result.extracted_vars)} 项" if result.extracted_vars else ""),
                source="authoring",
            )

    def _authoring_open_and_run(self, path: str) -> None:
        """草稿未过门禁时的收尾：打开用例并按 F5 同一条路径异步试跑。

        试跑结束后若通过，回写 ``authored/_authoring.json``，否则上传仍会提示未验证。
        """
        target = (path or "").strip()
        if not target:
            return
        tree = getattr(self, "project_tree", None)
        if tree is not None and hasattr(tree, "refresh"):
            try:
                tree.refresh()
            except (OSError, RuntimeError, AttributeError, TypeError):
                pass
        if hasattr(self, "_on_file_activated"):
            self._on_file_activated(target)
        case = self.case_editor.case
        target_path = Path(target).resolve()
        if case is None or not case.source_path or Path(case.source_path).resolve() != target_path:
            return
        self.run_current_case(on_finished=self._authoring_trial_callback(case, target_path))

    def _authoring_trial_callback(self, case, target_path: Path):
        # F5 executes the editor buffer. Only certify the saved version that can be uploaded.
        snapshot = serializer.testcase_to_dict(case)

        def record_trial(suite):
            self._authoring_record_verify_after_run(suite, target_path, snapshot)

        return record_trial

    def _authoring_record_verify_after_run(self, suite, pending: Path, snapshot: dict) -> None:
        """回写发起这次试跑的已保存用例及其实际执行结果。"""
        from ...authoring.gate import GateResult, record_gate_result

        try:
            result = suite.results[0] if len(suite.results) == 1 else None
            if result is None or not result.source_path or Path(result.source_path).resolve() != pending:
                return
            content = pending.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            model = serializer.yaml.safe_load(content)
            if not isinstance(model, dict) or model.get("type") != "testcase":
                return
            saved_case = serializer.dict_to_testcase(model)
            if serializer.testcase_to_dict(saved_case) != snapshot:
                self.console.log("草稿与试跑版本不同，请保存后重新试跑", source="authoring")
                return
            if suite.status != "succeeded" or not result.passed:
                record_gate_result(pending, GateResult(ok=False, message="本地试跑未通过"), digest=digest)
                self.console.log(
                    f"[authoring] 试跑未通过，仍禁止直接上传：{pending}",
                    source="authoring",
                )
                return
            gate = GateResult(
                ok=True,
                message="本地试跑通过，可以上传或远程批跑",
                allow_upload=True,
                details=["dry_run"],
                verified_by="dry_run",
            )
            record_gate_result(pending, gate, digest=digest)
            if hasattr(self, "console") and self.console is not None:
                self.console.log(
                    f"[authoring] 试跑通过，已更新验证状态：{pending}",
                    source="authoring",
                )
        except (OSError, TypeError, ValueError, AttributeError, RuntimeError, serializer.yaml.YAMLError) as exc:
            if hasattr(self, "console") and self.console is not None:
                self.console.log(
                    f"[authoring] 验证状态回写失败：{exc}",
                    source="authoring",
                )
