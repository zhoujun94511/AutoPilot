""".tc.yaml 可视化 Unified Diff 对话框。"""

from __future__ import annotations

import difflib
from typing import Optional, Sequence

from PyQt6.QtGui import QColor, QFont, QSyntaxHighlighter, QTextCharFormat, QTextDocument
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from ..theme import apply_dialog_theme


def compute_unified_diff(
    old_text: str,
    new_text: str,
    *,
    from_label: str = "HEAD",
    to_label: str = "Working",
) -> list[str]:
    """计算两段文本的 unified diff 行列表（不含行尾换行符）。"""
    return list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=from_label,
            tofile=to_label,
            lineterm="",
        )
    )


def count_diff_stats(diff_lines: Sequence[str]) -> tuple[int, int]:
    """统计 unified diff 中的新增行数与删除行数 ``(added, removed)``。"""
    added = 0
    removed = 0
    for line in diff_lines:
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


class _UnifiedDiffHighlighter(QSyntaxHighlighter):
    """Unified Diff 语法着色器：+ 绿色、- 红色、@@ 青色（适配深浅色主题）。"""

    def __init__(self, document: QTextDocument, *, is_dark: bool = False) -> None:
        super().__init__(document)
        self._fmt_add = QTextCharFormat()
        self._fmt_add.setForeground(QColor(74, 222, 128) if is_dark else QColor(22, 163, 74))

        self._fmt_del = QTextCharFormat()
        self._fmt_del.setForeground(QColor(248, 113, 113) if is_dark else QColor(220, 38, 38))

        self._fmt_hunk = QTextCharFormat()
        self._fmt_hunk.setForeground(QColor(34, 211, 238) if is_dark else QColor(8, 145, 178))
        self._fmt_hunk.setFontWeight(QFont.Weight.Bold)

        self._fmt_header = QTextCharFormat()
        self._fmt_header.setForeground(QColor(148, 163, 184) if is_dark else QColor(100, 116, 139))
        self._fmt_header.setFontWeight(QFont.Weight.Bold)

    def highlightBlock(self, text: str) -> None:  # noqa: N802
        if not text:
            return
        if text.startswith("@@"):
            self.setFormat(0, len(text), self._fmt_hunk)
        elif text.startswith("+++") or text.startswith("---"):
            self.setFormat(0, len(text), self._fmt_header)
        elif text.startswith("+"):
            self.setFormat(0, len(text), self._fmt_add)
        elif text.startswith("-"):
            self.setFormat(0, len(text), self._fmt_del)


class YamlDiffDialog(QDialog):
    """只读等宽字体的 Unified Diff 对比对话框，顶部显示 ``+N / -M`` 统计。"""

    def __init__(
        self,
        old_text: str,
        new_text: str,
        *,
        title: str = "YAML Diff",
        from_label: str = "HEAD",
        to_label: str = "Working",
        parent: Optional[QWidget] = None,
        theme: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("yaml_diff_dialog")
        self.setWindowTitle(title)
        self.resize(780, 520)

        self.diff_lines: list[str] = compute_unified_diff(
            old_text,
            new_text,
            from_label=from_label,
            to_label=to_label,
        )
        self.added_count, self.removed_count = count_diff_stats(self.diff_lines)

        outer = QVBoxLayout(self)
        header = QHBoxLayout()
        self.header_label = QLabel(f"{from_label}  →  {to_label}", self)
        self.stats_label = QLabel(
            f"+{self.added_count} / -{self.removed_count}",
            self,
        )
        self.stats_label.setObjectName("yaml_diff_stats")
        header.addWidget(self.header_label)
        header.addStretch(1)
        header.addWidget(self.stats_label)
        outer.addLayout(header)

        self.diff_view = QPlainTextEdit(self)
        self.diff_view.setObjectName("yaml_diff_view")
        self.diff_view.setReadOnly(True)
        self.diff_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        mono = QFont("Consolas", 10)
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.diff_view.setFont(mono)
        self._highlighter = _UnifiedDiffHighlighter(self.diff_view.document())

        if self.diff_lines:
            self.diff_view.setPlainText("\n".join(self.diff_lines))
        else:
            self.diff_view.setPlainText("(无差异)")
        outer.addWidget(self.diff_view)

        buttons = QDialogButtonBox(self)
        buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
        # noinspection PyUnresolvedReferences
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

        self.apply_theme(theme)

    def apply_theme(self, theme: str | None = None) -> None:
        apply_dialog_theme(self, "dialog_form", theme)
