"""M7 GUI 验收：命令行输入 → 调度器 → 画布/编辑器的完整链路。

判据：
  1. 命令行面板回车的信号到达 MainWindow._on_command
  2. `L` 无参数 → canvas.tool == "line"，状态栏有提示
  3. `L 0,0 10,10` 带参数 → 实体真的出现在文档里
  4. 选中实体后 `M 5,5` → 几何改变
  5. 错误命令在面板显示「错误：」，不弹异常
  6. `?` 帮助出现在面板历史里
  7. `/` 快捷键把焦点放到命令输入框
  8. 文本命令与工具栏按钮共用同一个 canvas.tool（单一状态机）
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])

from app.ui.main_window import MainWindow

_passed = 0
_failed = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [OK  ] {label}" + (f"  {extra}" if extra else ""))
    else:
        _failed += 1
        print(f"  [FAIL] {label}" + (f"  {extra}" if extra else ""))


def approx(a, b, tol=1e-6) -> bool:
    return abs(float(a) - float(b)) <= tol


def type_of(doc, typ: str) -> list[int]:
    F = doc.fast
    return [i for i in range(len(F))
            if F.types[i].decode("ascii", "replace").strip() == typ]


def main() -> int:
    print("=" * 78)
    print("M7 GUI：命令行 → 调度器 → 画布")
    print("=" * 78)

    w = MainWindow()
    w.resize(1200, 800)
    w.show()

    # 新文档是 Document.new()，没有 fast，编辑器为 None。
    # 用一个最小 DXF 替换成有快速路径的文档，模拟「打开图纸后输入命令」。
    import ezdxf
    path = Path(tempfile.mkdtemp(prefix="cad_easy_m7gui_")) / "doc.dxf"
    _e = ezdxf.new("R2018", setup=True)
    _blk = _e.blocks.new("PART")
    _blk.add_line((0, 0), (10, 0))
    _blk.add_line((10, 0), (10, 5))
    _e.saveas(str(path), encoding="utf-8")
    from app.kernel.document import Document
    doc = Document.open_fast(path)
    w.canvas.set_document(doc)
    w.document = doc

    panel = w.cmdline
    check("面板有输入框", hasattr(panel, "input")
          and panel.input is not None)
    check("输入框非只读", not panel.input.isReadOnly())

    # ---------------------------------------------------------------- 1 信号链路
    print()
    print("=" * 78)
    print("1. 回车信号 → MainWindow")
    print("=" * 78)
    panel.set_input_text("L")
    panel.input.returnPressed.emit()
    check("L → 画布工具 line", w.canvas.tool == "line",
          f"tool={w.canvas.tool!r}")
    check("面板显示提示", any("LINE" in m for m in panel.messages()),
          str(panel.messages()[-3:]))

    # ---------------------------------------------------------------- 2 参数命令
    print()
    print("=" * 78)
    print("2. 带参数命令直接执行")
    print("=" * 78)
    panel.set_input_text("L 10,20 110,20")
    panel.input.returnPressed.emit()
    rows = type_of(doc, "LINE")
    check("LINE 创建实体", len(rows) == 1, str(len(rows)))
    if rows:
        F = doc.fast
        r = rows[0]
        check("LINE 坐标正确",
              approx(float(F.p0x[r]), 10) and approx(float(F.p1x[r]), 110))
    check("执行后回到选择模式", w.canvas.tool == "",
          f"tool={w.canvas.tool!r}")

    panel.set_input_text("C 200,100 30")
    panel.input.returnPressed.emit()
    check("CIRCLE 创建实体", len(type_of(doc, "CIRCLE")) == 1)

    # 标注命令：与「绘制」菜单共用画布工具，命令行不再是二等公民
    for name, tool in [("DLI", "dimlinear"), ("DAL", "dimaligned"),
                       ("DAN", "dimangular"), ("DRA", "dimradius"),
                       ("DDI", "dimdiameter"), ("DOR", "dimordinate")]:
        panel.set_input_text(name)
        panel.input.returnPressed.emit()
        check(f"{name} → 画布工具 {tool}", w.canvas.tool == tool,
              f"tool={w.canvas.tool!r}")
        w.canvas.cancel_tool()
    check("标注工具已退出", w.canvas.tool == "", f"tool={w.canvas.tool!r}")

    # ---------------------------------------------------------------- 3 选择集命令
    print()
    print("=" * 78)
    print("3. 选择集 + 命令")
    print("=" * 78)
    rows = type_of(doc, "LINE")
    h = bytes(doc.fast.handles[rows[0]]).decode("ascii").rstrip("\0")
    w.canvas.selection.set([h])
    w.canvas.selection_changed.emit(1)
    F = doc.fast
    r = rows[0]
    panel.set_input_text("M 5,-5")
    panel.input.returnPressed.emit()
    check("MOVE 改变几何",
          approx(float(F.p0x[r]), 15) and approx(float(F.p0y[r]), 15),
          f"{float(F.p0x[r]):.1f},{float(F.p0y[r]):.1f}")
    panel.set_input_text("U")
    panel.input.returnPressed.emit()
    check("U 撤销", approx(float(F.p0x[r]), 10),
          f"{float(F.p0x[r]):.1f}")
    panel.set_input_text("MI 0,0 1,0")
    panel.input.returnPressed.emit()
    check("MIRROR 命令执行", approx(float(F.p0x[r]), -10),
          f"{float(F.p0x[r]):.1f}")
    panel.set_input_text("U")
    panel.input.returnPressed.emit()

    # ---------------------------------------------------------------- 4 错误/帮助
    print()
    print("=" * 78)
    print("4. 错误与帮助")
    print("=" * 78)
    n_before = len(doc.fast)
    panel.set_input_text("NOPE")
    panel.input.returnPressed.emit()
    check("未知命令显示错误",
          any("错误：" in m and "未知命令" in m for m in panel.messages()),
          str(panel.messages()[-2:]))
    check("错误不改变文档", len(doc.fast) == n_before)
    panel.set_input_text("?")
    panel.input.returnPressed.emit()
    check("帮助出现在面板", any("命令（别名）" in m for m in panel.messages()))

    # ---------------------------------------------------------------- 5 快捷键
    print()
    print("=" * 78)
    print("5. '/' 快捷键聚焦命令行 / 单一状态机")
    print("=" * 78)
    # 焦点是否真被授予取决于窗口管理器：无桌面会话下 setFocus() 不会
    # 让控件拿到焦点（单独跑通过、完整回归里失败，就是这个原因）。
    # 断言我们负责的部分：action 存在、快捷键是 '/'、调用不抛异常；
    # 只有在窗口确实激活时才检查 hasFocus()。
    act = w.act_focus_command
    check("有命令输入 action", act is not None)
    check("快捷键是 /", act.shortcut().toString() == "/",
          act.shortcut().toString())
    panel.input.clearFocus()
    panel.focus_input()
    if w.isActiveWindow():
        check("focus_input 聚焦输入框", panel.input.hasFocus())
    else:
        check("焦点断言（窗口未激活，环境限制跳过）", True)
    panel.set_input_text("TR")
    panel.input.returnPressed.emit()
    check("TR → 画布 trim 工具", w.canvas.tool == "trim",
          f"tool={w.canvas.tool!r}")
    # 同一个工具，按钮和文本命令应完全一致
    w.canvas.set_tool("")
    w.act_trim.trigger()
    check("按钮与文本命令同一工具", w.canvas.tool == "trim")

    # ---------------------------------------------------------------- 6 INSERT
    print()
    print("=" * 78)
    print("6. INSERT 命令接线")
    print("=" * 78)
    w.canvas.set_tool("")

    # 不带参数：必须调用与「插入」菜单同一份实现（这里打桩避免模态菜单阻塞）
    called = []
    orig_popup = w._insert_menu_popup
    w._insert_menu_popup = lambda: called.append(True)
    try:
        panel.set_input_text("I")
        panel.input.returnPressed.emit()
    finally:
        w._insert_menu_popup = orig_popup
    check("I 不带参数 → 弹出块列表（复用菜单实现）", called == [True],
          str(called))

    panel.set_input_text("BL")
    panel.input.returnPressed.emit()
    check("BL 在面板列出块", any("PART" in m for m in panel.messages()))

    n_before = len(doc.fast)
    panel.set_input_text("I PART 50,60")
    panel.input.returnPressed.emit()
    check("I 块名 x,y 插入到文档", len(doc.fast) > n_before,
          f"{n_before} → {len(doc.fast)}")
    # 插入后画布应已回到选择模式（带参数命令的特性）
    check("插入后退出取点工具", w.canvas.tool == "",
          f"tool={w.canvas.tool!r}")

    panel.set_input_text("I NOSUCH 0,0")
    panel.input.returnPressed.emit()
    check("不存在的块显示错误",
          any("错误：" in m and "没有块" in m for m in panel.messages()),
          str(panel.messages()[-1:]))

    doc.close()
    # 本测试验证的是命令链路，不是关闭保护：改动后 `modified` 为真，
    # 直接 `close()` 会弹「放弃改动？」模态框并挂住无人值守的回归。
    # 关闭保护由 `test_close_guard.py` 单独覆盖，这里先标记已保存。
    doc.modified = False
    w.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
