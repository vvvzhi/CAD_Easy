"""命令行面板：命令提示、历史消息与文本命令输入。

═══ 单一调度入口 ═══
输入框回车 → `command_entered` 信号 → MainWindow → `CommandDispatcher`。
命令名解析、取点状态机都归调度器管，面板只负责「把用户敲的字送出去」
和「把回执显示出来」。按钮、快捷键、文本命令因此共用同一个 `canvas.tool`，
不会出现两套状态机互相打架。

═══ 为什么只保留 200 条 ═══
长时间绘图会积累几万条重复消息；200 条足够回看最近操作，内存恒定。
"""

from __future__ import annotations

from collections import deque

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QTextCharFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import (QLineEdit, QPlainTextEdit, QVBoxLayout,
                               QWidget)

#: 环形缓冲上限（与撤销栈的步数上限同量级）
_MAX_LINES = 200

#: 这些消息是「提示」而不是「结果」，用不同颜色区分。
_HINT_PREFIXES = ("选择", "请", "点击", "拖动", "请先", "命令：")


class CommandLinePanel(QWidget):
    """命令提示 + 消息历史 + 文本输入。监听 `Canvas.message`。"""

    #: 用户按回车提交了一条命令（文本已 trim）
    command_entered = Signal(str)

    def __init__(self, canvas=None, parent=None) -> None:
        super().__init__(parent)
        self._canvas = None
        self._slot = self.append
        self._connected = False
        self._lines: deque[str] = deque(maxlen=_MAX_LINES)
        self._build()
        self.set_canvas(canvas)
        self.append("CAD_Easy 就绪。菜单/工具栏或下方输入框输入命令；"
                    "输入 ? 查看命令表；Ctrl+Z 撤销。")

    def _build(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(2)

        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setMaximumBlockCount(_MAX_LINES)
        self.view.setDocument(QTextDocument(self))
        self.view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        lay.addWidget(self.view, 1)

        self.input = QLineEdit()
        self.input.setPlaceholderText("输入命令，如 L / C / M / OF / ?（回车执行）")
        self.input.setToolTip("命令名与别名见 ? 帮助；空回车重复上一条命令")
        self.input.returnPressed.connect(self._on_return)
        lay.addWidget(self.input)

    # ------------------------------------------------------------ 数据绑定

    def set_canvas(self, canvas) -> None:
        # ═══ 为什么按名字记住连接方式 ═══
        # `Canvas.message.connect(self.append)` 每次都会生成一个**新的**
        # 绑定对象。用 `disconnect(self.append)` 断开时 PySide 要按函数
        # 对象匹配，匹配不上就甩 `RuntimeWarning`（实测：构造 MainWindow
        # 时控制台就有一条）。显式保存连接状态，重复 set_canvas 才安静。
        if self._connected:
            try:
                self._canvas.message.disconnect(self._slot)
            except (RuntimeError, TypeError):
                pass
            self._connected = False
        self._canvas = canvas
        if canvas is not None:
            canvas.message.connect(self._slot)
            self._connected = True

    # ------------------------------------------------------------ 输入

    def _on_return(self) -> None:
        """回车 → 发出命令；清空输入框。空输入也发（用于重复上一条）。"""
        text = self.input.text().strip()
        self.input.clear()
        self.command_entered.emit(text)

    def focus_input(self) -> None:
        """让输入框获得焦点（快捷键 '/' 用）。"""
        self.input.setFocus()

    def set_input_enabled(self, enabled: bool) -> None:
        """IO 期间禁用输入，防止命令在后台读写同一文档时并发改数据。"""
        self.input.setEnabled(bool(enabled))
        if not enabled:
            self.input.clear()

    def set_input_text(self, text: str) -> None:
        """给测试/自动补全用。"""
        self.input.setText(text)

    # ------------------------------------------------------------ 消息

    def append(self, text: str) -> None:
        """追加一条消息。线程安全：Canvas.message 只在主线程发。"""
        msg = str(text or "").strip()
        if not msg:
            return
        self._lines.append(msg)
        cur = self.view.textCursor()
        cur.movePosition(QTextCursor.MoveOperation.End)
        fmt = QTextCharFormat()
        if msg.startswith(_HINT_PREFIXES):
            fmt.setForeground(self.palette().mid())
        cur.setCharFormat(fmt)
        cur.insertText(msg + "\n")
        self.view.setTextCursor(cur)
        self.view.ensureCursorVisible()

    def clear(self) -> None:
        self._lines.clear()
        self.view.clear()

    def messages(self) -> list[str]:
        """给测试/日志用。"""
        return list(self._lines)
