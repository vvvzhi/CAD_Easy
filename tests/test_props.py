"""属性编辑验收：图层/颜色/线型/线宽走命令层，保存→重开闭环。

判据：
  1. Editor.set_properties 同时写 F 的真相列与 registry 的渲染列
  2. 撤销/重做精确还原两侧
  3. 增量保存把组码 8/62/6/370 写回；缺省属性（原本没有组码）也能插入
  4. 无实质变化不留撤销步
  5. 锁定图层被拦
  6. 全程不触发 ensure_ezdxf()
  7. GUI：属性面板双击「图层」→ 命令层；多选批量修改

"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QTreeWidgetItem

app = QApplication.instance() or QApplication([])

from app.command import CommandError, Editor
from app.kernel.document import Document
from app.ui.panels.properties_panel import PropertiesPanel, _FIELD, _parse_aci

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


def new_doc():
    import ezdxf

    path = Path(tempfile.mkdtemp(prefix="cad_easy_props_")) / "doc.dxf"
    d = ezdxf.new("R2018", setup=True)
    d.layers.add("TARGET")
    d.saveas(str(path), encoding="utf-8")
    doc = Document.open_fast(path)
    ed = Editor(doc)
    ed.draw_line((0, 0), (10, 10))
    return doc, ed


def handle_of(doc, typ="LINE"):
    F = doc.fast
    for i in range(len(F)):
        if F.types[i].decode("ascii", "replace").strip() == typ:
            return bytes(F.handles[i]).decode("ascii").rstrip("\0")
    raise KeyError(typ)


def row_values(doc, r):
    F, reg = doc.fast, doc.registry
    return (bytes(F.layers[r]).decode("utf-8").rstrip("\0 "),
            int(F.colors[r]),
            bytes(F.ltypes[r]).decode("utf-8").rstrip("\0 ").upper(),
            int(F.lineweights[r]),
            reg.layer_name(int(reg.layer_ids[r])),
            int(reg.colors[r]),
            reg.ltype_name(int(reg.ltype_ids[r])),
            int(reg.lineweights[r]))


def main() -> int:
    print("=" * 78)
    print("属性编辑：图层 / 颜色 / 线型 / 线宽")
    print("=" * 78)

    # ---------------------------------------------------------------- 1 命令层
    print()
    print("=" * 78)
    print("1. Editor.set_properties → 真相列 + 渲染列")
    print("=" * 78)
    doc, ed = new_doc()
    h = handle_of(doc)
    r = ed.table.row_of(h)
    before = row_values(doc, r)
    check("初始为 BYLAYER", before[1] == 256 and before[2] == "BYLAYER"
          and before[3] == -1, str(before[:4]))

    msg = ed.set_properties([h], layer="TARGET", color=1,
                            ltype="DASHED", lineweight=50)
    after = row_values(doc, r)
    check("F 真相列已更新", after[:4] == ("TARGET", 1, "DASHED", 50),
          str(after[:4]))
    check("registry 渲染列同步",
          after[4:] == ("TARGET", 1, "DASHED", 50), str(after[4:]))
    check("命令回执包含字段名", all(k in msg for k in
          ("图层", "颜色", "线型", "线宽")), msg)
    check("未触发 ensure_ezdxf", doc.doc is None)

    # undo / redo
    ed.undo()
    check("撤销还原两侧", row_values(doc, r) == before)
    ed.redo()
    check("重做再次生效", row_values(doc, r) == after)

    # 无实质变化
    n0 = len(ed.stack)
    ed.set_properties([h], layer="TARGET")
    check("同值不留撤销步", len(ed.stack) == n0)

    # 不存在的图层
    try:
        ed.set_properties([h], layer="NO_SUCH_LAYER")
        check("未知图层被拒绝", False)
    except CommandError:
        check("未知图层被拒绝", True)

    # 锁定图层拦编辑
    doc.layers.get("TARGET").locked = True
    try:
        ed.set_properties([h], color=3)
        check("锁定图层拦截", False)
    except CommandError:
        check("锁定图层拦截", True)
    doc.layers.get("TARGET").locked = False

    # ---------------------------------------------------------------- 2 保存闭环
    print()
    print("=" * 78)
    print("2. 保存 → 重开（缺省组码要插入）")
    print("=" * 78)
    out = Path(tempfile.mkdtemp(prefix="cad_easy_props_save_")) / "out.dxf"
    doc.save(out)
    doc.close()
    d2 = Document.open_fast(out)
    r2 = d2.registry.row_of(handle_of(d2))
    v2 = row_values(d2, r2)
    check("图层写回磁盘", v2[0] == "TARGET", str(v2[:4]))
    check("颜色写回磁盘（原本无组码 62）", v2[1] == 1, str(v2[:4]))
    check("线型写回磁盘（原本无组码 6）", v2[2] == "DASHED", str(v2[:4]))
    check("线宽写回磁盘（原本无组码 370）", v2[3] == 50, str(v2[:4]))

    # 撤销 + 保存：不能把已撤销的改动写回磁盘
    ed2 = Editor(d2)
    h2 = handle_of(d2)
    ed2.set_properties([h2], layer="0", color=7)
    ed2.undo()
    out2 = Path(tempfile.mkdtemp(prefix="cad_easy_props_undo_")) / "out.dxf"
    d2.save(out2)
    d2.close()
    d3 = Document.open_fast(out2)
    r3 = d3.registry.row_of(handle_of(d3))
    v3 = row_values(d3, r3)
    check("撤销后保存不回写旧改动", v3[:4] == ("TARGET", 1, "DASHED", 50),
          str(v3[:4]))
    d3.close()

    # ---------------------------------------------------------------- 3 GUI
    print()
    print("=" * 78)
    print("3. 属性面板可编辑")
    print("=" * 78)
    doc, ed = new_doc()
    from app.ui.canvas import Canvas
    from unittest.mock import MagicMock

    canvas = Canvas()
    canvas.set_document(doc)
    ed = canvas.editor                  # 面板提交到的是画布的 editor
    panel = PropertiesPanel(canvas)
    canvas.selection.set([h])
    panel.reload()
    labels = [panel.tree.topLevelItem(i).text(0)
              for i in range(panel.tree.topLevelItemCount())]
    check("面板列出四个公共属性",
          all(k in labels for k in ("图层", "颜色", "线型", "线宽")),
          str(labels))
    it = next(panel.tree.topLevelItem(i) for i in
              range(panel.tree.topLevelItemCount())
              if panel.tree.topLevelItem(i).text(0) == "图层")
    check("图层行可编辑",
          bool(it.flags() & Qt.ItemFlag.ItemIsEditable))

    panel._loading = True
    it.setText(1, "TARGET")
    panel._loading = False
    panel._on_item_changed(it, 1)
    check("面板改动走命令层", bytes(doc.fast.layers[r]).rstrip(b"\0 ")
          == b"TARGET")
    check("面板改动可撤销", len(ed.stack) == 1)
    ed.undo()
    panel.reload()

    # 多选批量
    ed.draw_line((1, 1), (2, 2))
    hs = [bytes(doc.fast.handles[i]).decode("ascii").rstrip("\0")
          for i in range(len(doc.fast))]
    canvas.selection.set(hs)
    panel.reload()
    it = next(panel.tree.topLevelItem(i) for i in
              range(panel.tree.topLevelItemCount())
              if panel.tree.topLevelItem(i).text(0) == "颜色")
    panel._loading = True
    it.setText(1, "ACI 5")
    panel._loading = False
    panel._on_item_changed(it, 1)
    colors = [int(doc.fast.colors[i]) for i in range(len(doc.fast))]
    check("多选批量改颜色", colors == [5, 5], str(colors))
    ed.undo()
    check("批量改动可撤销",
          all(int(doc.fast.colors[i]) == 256
              for i in range(len(doc.fast))))
    check("面板改动未触发 ezdxf", doc.doc is None)
    doc.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
