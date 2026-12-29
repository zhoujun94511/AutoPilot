"""F5 enables HTML reporting, while single-step debug opts out."""

from unittest.mock import Mock

from autopilot.model.testcase import Step, TestCase as Case
from autopilot.ui.main_window.run import RunMixin


def test_f5_run_current_case_enables_html_report():
    window = Mock()
    window.case_editor.case = Case(name="F5")
    window.case_editor.breakpoints.return_value = set()
    window._worker = None
    RunMixin.run_current_case(window)
    window._start_worker.assert_called_once()
    assert window._start_worker.call_args.kwargs["report"] is True


def test_single_step_debug_still_skips_report():
    window = Mock()
    window._worker = None
    window._parallel_running = False
    editor = window._current_case_editor.return_value
    editor.case = Case(name="debug")
    editor.selected_node.return_value = Step("web_common_sleep")
    RunMixin.run_selected_step(window)
    window._start_worker.assert_called_once()
    assert window._start_worker.call_args.kwargs["report"] is False