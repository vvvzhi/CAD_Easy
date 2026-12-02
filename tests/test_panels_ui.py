"""面板界面接线：三块 dock 存在、图层面板真能改图层、属性跟随选择。

═══ 判据分层 ═══
    A. MainWindow 里有三块 QDockWidget，视图菜单能切
    B. 图层面板：勾选框改完走命令层（撤销栈 +1，图层状态变化）
    C. 属性面板：canvas.selection_changed 后显示实体类型/图层/AABB
    D. 命令行面板：监听 Canvas.message，历史条数有上限

不测真正的鼠标点击坐标：QDockWidget 的布局位置随屏幕分辨率变化，
点固定坐标会让测试在别的机器上失败。直接 send 勾选框状态变化即可 ——
那正是用户点击触发的同一个 Qt 信号。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HERE = Path(__file__).resolve().parent
SRC = HERE / "_probe_layer_probe.dxf"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def main() -> int:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDockWidget

    os_env = __import__("os").environ
    # 不设置 QT_QPA_PLATFORM：test_text 的断言依赖真实字体度量
    app = QApplication.instance() or QApplication([])

    from app.kernel.document import Document
    from app.ui.main_window import MainWindow

    win = MainWindow()
    doc = Document.open_fast(SRC)
    win.document = doc
    win.canvas.set_document(doc)
    win.layer_panel.reload()
    win.props.reload()

    print("=" * 76)
    print("A. Dock 与菜单")
    print("=" * 76)
    docks = {d.objectName(): d for d in win.findChildren(QDockWidget)}
    check("图层 dock 存在", "dock_layers" in docks)
    check("属性 dock 存在", "dock_props" in docks)
    check("命令行 dock 存在", "dock_cmd" in docks)
    # 图层/属性被 tabify 到同一个位置，只有当前 tab 可见 —— 这是
    # Qt 的正常行为，不该判失败。只看「三个 dock 都创建了、都挂在窗口上」。
    check("三块面板都已挂载", all(docks[k].parent() is win
                                  for k in ("dock_layers", "dock_props",
                                            "dock_cmd")))
    view = None
    for a in win.menuBar().actions():
        if a.text().startswith("视图"):
            view = a.menu()
            break
    texts = [a.text() for a in view.actions()] if view else []
    check("视图菜单有面板开关", any("图层" in t for t in texts), str(texts))

    print()
    print("=" * 76)
    print("B. 图层面板走命令层")
    print("=" * 76)
    panel = win.layer_panel
    tree = panel.tree
    names = [tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole)
             for i in range(tree.topLevelItemCount())]
    check("列出图层", "MYLAYER" in names and "0" in names, str(names))
    row = names.index("MYLAYER")
    item = tree.topLevelItem(row)
    check("MYLAYER 初始为开",
          item.checkState(1) == Qt.CheckState.Checked)

    ed = win.canvas.editor
    n0 = len(ed.stack) if ed and ed.stack else 0
    item.setCheckState(1, Qt.CheckState.Unchecked)   # 触发 itemChanged
    check("图层已关", doc.layers.get("MYLAYER").on is False)
    n1 = len(ed.stack) if ed and ed.stack else 0
    check("撤销栈 +1", n1 == n0 + 1, f"{n0} -> {n1}")
    check("文档标脏", doc.modified is True)
    check("字节补丁已挂上", doc._layer_dirty is True)

    # 撤销后界面要跟着刷新（MainWindow._undo 已接）
    win._undo()
    check("撤销后面板回显为开",
          panel.tree.topLevelItem(row).checkState(1)
          == Qt.CheckState.Checked)

    check("当前图层不可关闭：提示出现",
          _reject_current(panel, doc, win))

    # ---- 锁定勾选框真的锁住实体 ----
    from app.command.base import CommandError

    reg = doc.registry
    lrow = next(r for r in range(len(reg))
                if reg.layer_name(int(reg.layer_ids[r])) == "MYLAYER")
    lh = reg.handle_of(lrow)
    row = names.index("MYLAYER")
    item = panel.tree.topLevelItem(row)
    item.setCheckState(3, Qt.CheckState.Checked)     # 锁定列
    check("面板勾选后图层锁定", doc.layers.get("MYLAYER").locked is True)
    try:
        win.canvas.editor.move([lh], 1, 0)
        check("面板锁层后拖不动实体", False, "竟然移动成功")
    except CommandError as ex:
        check("面板锁层后拖不动实体", "锁定" in str(ex), str(ex))
    win._undo()
    check("撤销后图层解锁", doc.layers.get("MYLAYER").locked is False)

    print()
    print("=" * 76)
    print("C. 属性面板")
    print("=" * 76)
    reg = doc.registry
    check("有实体可选", len(reg) > 0, str(len(reg)))
    h = reg.handle_of(0)
    win.canvas.selection.set([h])
    win.canvas.selection_changed.emit(1)
    props = win.props
    check("标题含句柄", h in props.lbl_title.text(), props.lbl_title.text())
    vals = [props.tree.topLevelItem(i).text(1)
            for i in range(props.tree.topLevelItemCount())]
    check("显示图层", any(n in vals for n in doc.layers.names()), str(vals[:8]))
    # 这个夹具的实体颜色 = 256（随层），面板应显示 BYLAYER 而不是
    # 把 256 当 ACI 索引显示成一种奇怪的颜色。
    check("显示颜色（随层）", any("BYLAYER" in v for v in vals),
          str(vals[:8]))
    check("显示 X 范围", any("…" in v for v in vals), str(vals[:8]))

    win.canvas.selection.set([reg.handle_of(0),
                              reg.handle_of(min(1, len(reg) - 1))])
    win.canvas.selection_changed.emit(2)
    check("多选显示数量", "选中 2" in props.lbl_title.text(),
          props.lbl_title.text())

    print()
    print("=" * 76)
    print("D. 命令行面板")
    print("=" * 76)
    cmd = win.cmdline
    n_before = len(cmd.messages())
    win.canvas.message.emit("测试消息 42")
    check("收到 Canvas.message", cmd.messages()[-1] == "测试消息 42")
    check("消息数增长", len(cmd.messages()) == n_before + 1)
    import app.ui.panels.command_line as cl
    for _ in range(cl._MAX_LINES + 30):
        cmd.append(" floods")
    check("历史有上限", len(cmd.messages()) == cl._MAX_LINES,
          str(len(cmd.messages())))

    # ??????????????????????????
    # ????? test_close_guard.py ???
    win.document.modified = False
    doc.close()
    win.close()
    n = sum(1 for _, ok, _ in results if ok)
    print()
    print(f"通过 {n}/{len(results)}")
    return 0 if n == len(results) else 1


def _reject_current(panel, doc, win) -> bool:
    """把当前图层的「开」勾选框取消，应被拒绝并给出提示。"""
    from PySide6.QtCore import Qt

    names = [panel.tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole)
             for i in range(panel.tree.topLevelItemCount())]
    cur = doc.layers.current
    if cur not in names:
        return False
    it = panel.tree.topLevelItem(names.index(cur))
    before = doc.layers.get(cur).on
    it.setCheckState(1, Qt.CheckState.Unchecked)
    after = doc.layers.get(cur).on
    msg = panel.lbl_hint.text()
    return before is True and after is True and "当前图层" in msg


if __name__ == "__main__":
    raise SystemExit(main())
