"""关闭保护：未保存改动必须先询问，确认后释放临时文件。

覆盖：
    1. 无未保存改动 → 直接关闭
    2. 有未保存改动 + 用户取消 → 拒绝关闭
    3. 有未保存改动 + 用户放弃 → 关闭并调用 Document.close()
    4. 有未保存改动 + 用户选保存 → 同步保存到指定路径后关闭
    5. 新建文档时旧文档被 close()
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtGui import QCloseEvent

from app.kernel.document import Document
from app.ui.main_window import MainWindow

app = QApplication.instance() or QApplication(sys.argv)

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


class _FakeEvent:
    def __init__(self):
        self.accepted = True

    def accept(self):
        self.accepted = True

    def ignore(self):
        self.accepted = False


def main() -> int:
    print("=" * 78)
    print("关闭保护")
    print("=" * 78)

    # 1. 干净文档直接关闭
    print()
    print("-" * 78)
    print("1. 无改动直接关闭")
    print("-" * 78)
    win = MainWindow()
    win._confirm_discard = lambda doc: check("不应询问", False)
    ev = _FakeEvent()
    win.closeEvent(ev)
    check("干净文档关闭", ev.accepted)

    # 2. 用户取消
    print()
    print("-" * 78)
    print("2. 有未保存改动，用户取消")
    print("-" * 78)
    win = MainWindow()
    win.document.modified = True
    win._confirm_discard = lambda doc: False
    ev = _FakeEvent()
    win.closeEvent(ev)
    check("取消时拒绝关闭", not ev.accepted)

    # 3. 用户放弃
    print()
    print("-" * 78)
    print("3. 有未保存改动，用户放弃")
    print("-" * 78)
    win = MainWindow()
    doc = win.document
    doc.modified = True
    closed = []
    doc.close = lambda: closed.append(True)
    win._confirm_discard = lambda d: True
    ev = _FakeEvent()
    win.closeEvent(ev)
    check("放弃时关闭并释放文档", ev.accepted and closed == [True])

    # 4. 用户保存
    print()
    print("-" * 78)
    print("4. 有未保存改动，用户选择保存")
    print("-" * 78)
    win = MainWindow()
    doc = win.document
    doc.modified = True
    doc._new_template = None                 # 模拟已另存过的普通 DXF 文档
    out = Path(tempfile.mkdtemp(prefix="cad_easy_close_")) / "saved.dxf"
    doc.path = out
    win._confirm_discard = lambda d: (d.save(d.path), True)[1]
    ev = _FakeEvent()
    win.closeEvent(ev)
    check("保存后关闭", ev.accepted)
    check("文件确实写出", out.exists(), str(out))

    # 5. 新建未另存过时，保存分支必须走「另存为」而不是临时模板
    print()
    print("-" * 78)
    print("5. 新建未另存文档：保存必须弹另存为")
    print("-" * 78)
    win = MainWindow()
    doc = win.document
    doc.modified = True
    template = getattr(doc, "_new_template", None)
    check("新建文档带临时模板标记", template is not None, str(template))
    out = Path(tempfile.mkdtemp(prefix="cad_easy_close_")) / "new_saved.dxf"
    from app.ui import main_window as MW

    asked = []
    orig_dialog = MW.QFileDialog.getSaveFileName

    def fake_dialog(*args, **kwargs):
        asked.append(True)
        return str(out), ""

    win._exec_confirm = lambda box: QMessageBox.StandardButton.Save
    MW.QFileDialog.getSaveFileName = staticmethod(fake_dialog)
    try:
        ok = win._confirm_discard(doc)
    finally:
        MW.QFileDialog.getSaveFileName = orig_dialog
    check("保存确认可通过", ok)
    check("触发另存为", bool(asked))
    check("另存文件存在", out.exists(), str(out))
    check("未写回临时模板", doc.path.resolve() != Path(template).resolve(),
          str(doc.path))

    # 6. 新建时旧文档被 close
    print()
    print("-" * 78)
    print("6. 新建文档时旧文档被释放")
    print("-" * 78)
    win = MainWindow()
    old = win.document
    closed = []
    old.close = lambda: closed.append(True)
    win._new_document()
    check("新建时关闭旧文档", closed == [True])
    check("新文档可编辑", win.canvas.editor is not None)
    win.document.close()

    # 7. 有改动时新建必须先确认；取消则保留原文档
    print()
    print("-" * 78)
    print("7. 有改动时新建：取消保留原文档")
    print("-" * 78)
    win = MainWindow()
    old = win.document
    old.modified = True
    win._confirm_discard = lambda d: False
    win._new_document()
    check("取消新建后仍是原文档", win.document is old)
    old.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed}")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
