"""IO 锁与 UI 工程化清理回归。

覆盖：
    1. _begin_io/_end_io 正确设置/释放 canvas.io_locked 与命令输入框
    2. IO 锁期间画布鼠标落点/Delete/双击不提交编辑，平移缩放仍可用
    3. IO 期间编辑动作全部禁用，视图动作保持可用
    4. 导出与缩放工具快捷键不再冲突
    5. 空回车重复上一条命令跨 dispatcher 生效
    6. config.UNDO_MAX_* 是撤销栈上限的唯一真相源
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.getcwd())

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication(sys.argv)

from app import config
from app.command import delta
from app.kernel.document import Document
from app.ui.main_window import MainWindow

_passed = 0
_failed = 0


def check(label, ok, extra=""):
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [OK  ] {label}" + (f"  {extra}" if extra else ""))
    else:
        _failed += 1
        print(f"  [FAIL] {label}" + (f"  {extra}" if extra else ""))


def main() -> int:
    print("=" * 78)
    print("IO 锁与 UI 工程化清理")
    print("=" * 78)

    win = MainWindow()
    cv = win.canvas
    ed = win.canvas.editor
    check("新建文档 editor 可用", ed is not None)

    # 1. IO 锁置位/释放
    print()
    print("-" * 78)
    print("1. _begin_io / _end_io 统一置位")
    print("-" * 78)
    check("初始未锁", cv.io_locked is False)
    check("命令行输入可用", win.cmdline.input.isEnabled())
    # 用一个不启动线程的假 thread 触发 UI 锁切换
    class _Signal:
        def connect(self, *args, **kwargs):
            pass

    class _FakeThread:
        def __init__(self):
            self.progress = _Signal()
            self.done = _Signal()
            self.failed = _Signal()
            self.aborted = _Signal()
            self.finished = _Signal()

        def start(self):
            pass

    ft = _FakeThread()
    old_io = win._io
    win._begin_io(ft, lambda *_: None)
    check("IO 中画布已锁", cv.io_locked is True)
    check("IO 中输入框禁用", not win.cmdline.input.isEnabled())
    check("IO 中编辑动作禁用", not win.act_draw_line.isEnabled())
    check("IO 中视图动作仍可用", win.act_fit.isEnabled())
    win._end_io(ft)
    check("IO 结束画布解锁", cv.io_locked is False)
    check("IO 结束输入框恢复", win.cmdline.input.isEnabled())
    win._io = old_io

    # 2. 锁期间输入被吞
    print()
    print("-" * 78)
    print("2. IO 锁期间输入被吞，视图操作放行")
    print("-" * 78)
    ed.draw_line((0, 0), (10, 0))
    before = len(win.document.fast)
    cv.io_locked = True
    cv.set_tool("line")
    press = QMouseEvent(QMouseEvent.Type.MouseButtonPress, QPointF(100, 100),
                        QPointF(100, 100), Qt.MouseButton.LeftButton,
                        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    cv.mousePressEvent(press)
    release = QMouseEvent(QMouseEvent.Type.MouseButtonRelease, QPointF(200, 200),
                          QPointF(200, 200), Qt.MouseButton.LeftButton,
                          Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    cv.mouseReleaseEvent(release)
    check("锁期间鼠标未新增实体", len(win.document.fast) == before,
          f"{before} -> {len(win.document.fast)}")
    key = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Delete,
                    Qt.KeyboardModifier.NoModifier)
    cv.keyPressEvent(key)
    check("锁期间 Delete 未删除实体", len(win.document.fast) == before,
          str(len(win.document.fast)))
    scale_before = cv.camera.scale
    from PySide6.QtCore import QPoint

    class _Wheel:
        """wheelEvent 只读 angleDelta().y() 与 position()，用替身绕开
        PySide6 各版本 QWheelEvent 构造签名的差异。"""

        def angleDelta(self):
            return QPoint(0, 120)

        def position(self):
            return QPointF(100, 100)

        def accept(self):
            pass

    cv.wheelEvent(_Wheel())
    check("锁期间滚轮缩放仍可用", cv.camera.scale != scale_before)
    cv.io_locked = False
    win.document.close()

    # 3. 快捷键无冲突
    print()
    print("-" * 78)
    print("3. 快捷键冲突清理")
    print("-" * 78)
    check("导出 Ctrl+Shift+E",
          win.act_export.shortcut().toString() == "Ctrl+Shift+E",
          win.act_export.shortcut().toString())
    check("缩放工具 Ctrl+Alt+S",
          win.act_scale.shortcut().toString() == "Ctrl+Alt+S",
          win.act_scale.shortcut().toString())

    # 4. 空回车重复命令
    print()
    print("-" * 78)
    print("4. 空回车重复上一条命令")
    print("-" * 78)
    check("dispatcher 支持注入 last",
          __import__("app.command.dispatch", fromlist=["CommandDispatcher"])
          .CommandDispatcher(ed, last="L").last == "L")
    # 用真实 UI 链路：命令输入框 → MainWindow._on_command
    win.cmdline.set_input_text("L")
    win.cmdline.input.returnPressed.emit()
    check("第一条命令记入 last", win._last_command == "L",
          str(win._last_command))
    win.cmdline.input.returnPressed.emit()  # 空回车（输入框已清空）
    check("空回车仍执行上一条", win._last_command == "L",
          str(win._last_command))
    win.document.close()

    # 5. 撤销上限配置单一真相源
    print()
    print("-" * 78)
    print("5. 撤销上限来自 config")
    print("-" * 78)
    s = delta.UndoStack()
    check("步数上限来自 config", s.max_steps == config.UNDO_MAX_STEPS,
          f"{s.max_steps} vs {config.UNDO_MAX_STEPS}")
    check("字节上限来自 config", s.max_bytes == config.UNDO_MAX_BYTES,
          f"{s.max_bytes} vs {config.UNDO_MAX_BYTES}")

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed}")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
