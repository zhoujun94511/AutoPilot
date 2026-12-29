"""IDE 命令面板（Ctrl+Shift+P）：支持子串与模糊子序列过滤及键盘导航。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from PyQt6.QtCore import QEvent, QObject, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import (
    QDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..theme import apply_dialog_theme


@dataclass(frozen=True)
class CommandItem:
    """命令面板中的单条可执行命令。"""

    id: str
    title: str
    shortcut: str = ""
    category: str = ""
    callback: Callable[[], None] | None = None


def _fuzzy_subsequence_score(query: str, text: str) -> int | None:
    """若 ``query`` 是 ``text`` 的按序子序列，返回正分数；否则返回 ``None``。"""
    if not query:
        return 0
    qi = 0
    qlen = len(query)
    first_idx = -1
    last_idx = -1
    consecutive = 0
    max_consecutive = 0
    boundary_hits = 0

    for idx, ch in enumerate(text):
        if ch == query[qi]:
            if first_idx == -1:
                first_idx = idx
            if last_idx == idx - 1:
                consecutive += 1
            else:
                consecutive = 1
            if consecutive > max_consecutive:
                max_consecutive = consecutive
            if idx == 0 or text[idx - 1] in (" ", "_", "-", ":", "/"):
                boundary_hits += 1
            last_idx = idx
            qi += 1
            if qi == qlen:
                break

    if qi < qlen:
        return None

    span = max(1, (last_idx - first_idx + 1))
    # 紧凑度、连续匹配与词边界命中加分，起始位置越靠前越高分
    return 100 + max_consecutive * 20 + boundary_hits * 15 - (span - qlen) * 2 - first_idx


def _score_command(item: CommandItem, query_lower: str) -> int | None:
    title_lower = item.title.lower()
    cat_lower = item.category.lower()
    id_lower = item.id.lower()
    combined = f"{cat_lower} {title_lower} {id_lower}".strip()

    if title_lower == query_lower:
        return 10_000
    if title_lower.startswith(query_lower):
        return 5_000 - len(title_lower)
    pos = title_lower.find(query_lower)
    if pos >= 0:
        return 2_000 - pos * 10 - len(title_lower)
    cpos = combined.find(query_lower)
    if cpos >= 0:
        return 1_000 - cpos * 5

    title_fuzzy = _fuzzy_subsequence_score(query_lower, title_lower)
    if title_fuzzy is not None:
        return 500 + title_fuzzy

    combined_fuzzy = _fuzzy_subsequence_score(query_lower, combined)
    if combined_fuzzy is not None:
        return 200 + combined_fuzzy
    return None


def filter_commands(items: Sequence[CommandItem], query: str) -> list[CommandItem]:
    """按大小写无关的子串 + 模糊子序列打分过滤并排序命令列表。"""
    q = (query or "").strip().lower()
    if not q:
        return list(items)

    scored: list[tuple[int, int, CommandItem]] = []
    for idx, item in enumerate(items):
        score = _score_command(item, q)
        if score is not None:
            scored.append((score, -idx, item))

    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return [row[2] for row in scored]


def _format_command_label(item: CommandItem) -> str:
    prefix = f"[{item.category}] " if item.category else ""
    badge = f"    {item.shortcut}" if item.shortcut else ""
    return f"{prefix}{item.title}{badge}"


class CommandPaletteDialog(QDialog):
    """无边框紧凑模态命令面板对话框。"""

    def __init__(
        self,
        commands: Sequence[CommandItem],
        parent: Optional[QWidget] = None,
        *,
        placeholder: str = "输入命令名称搜索...",
        theme: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("command_palette_dialog")
        self.setWindowFlags(
            Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint
        )
        self.setModal(True)
        self.setMinimumWidth(520)
        self.resize(560, 380)

        self._all_commands: list[CommandItem] = list(commands)
        self._filtered: list[CommandItem] = []
        self._executed_command: CommandItem | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(6)

        self.search_input = QLineEdit(self)
        self.search_input.setObjectName("command_palette_input")
        self.search_input.setPlaceholderText(placeholder)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.installEventFilter(self)
        # noinspection PyUnresolvedReferences
        self.search_input.textChanged.connect(self._on_query_changed)
        layout.addWidget(self.search_input)

        self.list_widget = QListWidget(self)
        self.list_widget.setObjectName("command_palette_list")
        self.list_widget.setUniformItemSizes(True)
        # noinspection PyUnresolvedReferences
        self.list_widget.itemActivated.connect(self._on_item_activated)
        # noinspection PyUnresolvedReferences
        self.list_widget.itemDoubleClicked.connect(self._on_item_activated)
        layout.addWidget(self.list_widget)

        self._populate("")
        self.search_input.setFocus()
        self.apply_theme(theme)

    @property
    def executed_command(self) -> CommandItem | None:
        return self._executed_command

    def apply_theme(self, theme: str | None = None) -> None:
        apply_dialog_theme(self, "dialog_form", theme)

    def _populate(self, query: str) -> None:
        self._filtered = filter_commands(self._all_commands, query)
        self.list_widget.clear()
        for cmd in self._filtered:
            item = QListWidgetItem(_format_command_label(cmd))
            item.setData(Qt.ItemDataRole.UserRole, cmd)
            if cmd.shortcut:
                item.setToolTip(f"{cmd.title} ({cmd.shortcut})")
            self.list_widget.addItem(item)
        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)

    def _on_query_changed(self, text: str) -> None:
        self._populate(text)

    def selected_command(self) -> CommandItem | None:
        item = self.list_widget.currentItem()
        if item is None:
            return None
        cmd = item.data(Qt.ItemDataRole.UserRole)
        return cmd if isinstance(cmd, CommandItem) else None

    def execute_selected(self) -> bool:
        cmd = self.selected_command()
        if cmd is None:
            return False
        self._executed_command = cmd
        self.accept()
        if cmd.callback is not None:
            cmd.callback()
        return True

    def _on_item_activated(self, _item: QListWidgetItem) -> None:
        self.execute_selected()

    def _move_selection(self, delta: int) -> None:
        count = self.list_widget.count()
        if count <= 0:
            return
        cur = self.list_widget.currentRow()
        if cur < 0:
            next_row = 0 if delta >= 0 else count - 1
        else:
            next_row = (cur + delta) % count
        self.list_widget.setCurrentRow(next_row)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self.search_input and event.type() == QEvent.Type.KeyPress:
            key_event = event
            if isinstance(key_event, QKeyEvent):
                key = key_event.key()
                if key == Qt.Key.Key_Down:
                    self._move_selection(1)
                    return True
                if key == Qt.Key.Key_Up:
                    self._move_selection(-1)
                    return True
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    self.execute_selected()
                    return True
                if key == Qt.Key.Key_Escape:
                    self.reject()
                    return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.reject()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.execute_selected()
            return
        if key == Qt.Key.Key_Down:
            self._move_selection(1)
            return
        if key == Qt.Key.Key_Up:
            self._move_selection(-1)
            return
        super().keyPressEvent(event)
