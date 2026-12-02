"""属性面板：显示并编辑当前选中实体的属性。

═══ 只读 → 可编辑 ═══

旧版刻意只读，因为「只改内存里的 numpy 列」会得到假入口：画面不更新、
保存后回退。现在公共属性（图层/颜色/线型/线宽）经 `Editor.set_properties`
走命令层，同时写 `FastEntities` 的真值列与 `GeometryRegistry` 的渲染派生
列，并在 `_pending_patch` 里登记组码 8/62/6/370 —— 撤销、局部重画、增量
保存三条链路都成立。

文字内容/字高走 `Editor.set_text`（已有命令）。几何坐标仍只读：它们牵涉
夹点语义与顶点池，放在属性表里给个数字框反而容易误改；拖动夹点是更合适
的入口。

═══ 为什么仍用注册表而不是 ezdxf 实体 ═══

打开 200k 图纸时，注册表是 numpy 列式数组，句柄、图层、颜色、AABB
都已索引化。逐个取 ezdxf 实体（`doc.modelspace()` 遍历 20 万次）需要
几百毫秒 —— 用户点一下实体就卡住。这里只按句柄查一次 dict。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QLabel,
                               QStyledItemDelegate, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from ...kernel.layers import aci_to_rgb
from ...kernel.registry import GeometryRegistry

#: 组值的显示精度。世界坐标可能有 1e-6 量级的浮点尾数，全打出来
#: 只会让用户以为那是有效精度，固定 3 位足够 CAD 的绘图粒度。
_FMT = "{:.3f}"

#: 可编辑字段（存在 item 的 UserRole 里，供 itemChanged 分派）
_FIELD = Qt.ItemDataRole.UserRole

#: 线宽候选（1/100 mm）。-3=默认、-1=随层，与图层面板同一套枚举。
_LW_CHOICES = (-3, -1, 0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40, 50,
               53, 60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211)

#: 常用线型（文件里可能更多，当前值总会被插到最前面）
_LTYPE_CHOICES = ("BYLAYER", "BYBLOCK", "CONTINUOUS", "DASHED", "DOT",
                  "DASHDOT", "CENTER", "HIDDEN", "PHANTOM", "BORDER",
                  "DIVIDE", "ACAD_ISO02W100", "ACAD_ISO04W100")


class _PropertyDelegate(QStyledItemDelegate):
    """给可编辑属性行提供下拉候选，避免手输图层名/颜色索引。"""

    def __init__(self, panel, parent=None) -> None:
        super().__init__(parent)
        self._panel = panel

    def createEditor(self, parent, option, index):
        key = index.sibling(index.row(), 0).data(_FIELD)
        choices = self._panel._choices(key)
        if not choices:
            return None
        cb = QComboBox(parent)
        cb.addItems(choices)
        return cb

    def setEditorData(self, editor, index) -> None:
        text = str(index.data(Qt.ItemDataRole.EditRole) or "")
        i = editor.findText(text)
        if i >= 0:
            editor.setCurrentIndex(i)

    def setModelData(self, editor, model, index) -> None:
        model.setData(index, editor.currentText(),
                      Qt.ItemDataRole.EditRole)


class PropertiesPanel(QWidget):
    """选中实体的属性。跟随 `Canvas.selection_changed` 刷新。"""

    #: 一次属性修改已提交（参数是提示文字）
    changed = Signal(str)

    def __init__(self, canvas=None, parent=None) -> None:
        super().__init__(parent)
        self.canvas = canvas
        self._loading = False
        self._build()

    def _build(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)

        self.lbl_title = QLabel("未选中对象")
        self.lbl_title.setStyleSheet("font-weight:bold;")
        lay.addWidget(self.lbl_title)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["属性", "值"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.tree.setSelectionMode(
            QAbstractItemView.SelectionMode.NoSelection)
        self.tree.header().setStretchLastSection(True)
        self.tree.setItemDelegateForColumn(1, _PropertyDelegate(self, self.tree))
        self.tree.itemChanged.connect(self._on_item_changed)
        lay.addWidget(self.tree, 1)

        self.lbl_hint = QLabel("双击属性值编辑；几何坐标请拖动夹点")
        self.lbl_hint.setStyleSheet("color:#888;")
        lay.addWidget(self.lbl_hint)

    # ------------------------------------------------------------ 数据绑定

    def set_canvas(self, canvas) -> None:
        self.canvas = canvas
        self.reload()

    @property
    def _doc(self):
        return getattr(self.canvas, "document", None)

    @property
    def _editor(self):
        return getattr(self.canvas, "editor", None)

    def reload(self, n: int | None = None) -> None:
        """从画布当前选择重建属性列表。"""
        self._loading = True
        try:
            self.tree.clear()
            canvas = self.canvas
            doc = self._doc
            selection = getattr(canvas, "selection", None) if canvas else None
            handles = list(getattr(selection, "handles", ()) or ())
            if not handles or doc is None:
                self.lbl_title.setText("未选中对象")
                return
            if len(handles) > 1:
                self._show_many(handles)
                return
            self._show_one(handles[0])
        finally:
            self._loading = False

    # ------------------------------------------------------------ 单个实体

    def _show_one(self, handle: str) -> None:
        doc = self._doc
        reg = getattr(doc, "registry", None)
        if reg is None:
            self.lbl_title.setText(handle)
            return
        row = reg.row_of(handle)
        if row < 0:
            self.lbl_title.setText(f"句柄 {handle}（已删除）")
            return

        ty = self._dxftype(reg, row)
        self.lbl_title.setText(f"{ty}  ·  {handle}")
        self._row("类型", ty)
        self._row("句柄", handle)

        # 图层名从索引表取；列里存的是 int id，不查表会显示成一个数字。
        lid = int(reg.layer_ids[row])
        self._row("图层", reg.layer_name(lid), field="layer")
        color = int(reg.colors[row])
        self._row("颜色", self._color_text(color), field="color")
        ltid = int(reg.ltype_ids[row])
        self._row("线型", reg.ltype_name(ltid), field="ltype")
        lw = int(reg.lineweights[row])
        self._row("线宽", _lineweight_text(lw), field="lineweight")

        a = reg.aabb[row]
        x0, y0, x1, y1 = (float(a[0]), float(a[1]),
                          float(a[2]), float(a[3]))
        self._row("X 范围", f"{_FMT.format(x0)} … {_FMT.format(x1)}")
        self._row("Y 范围", f"{_FMT.format(y0)} … {_FMT.format(y1)}")
        self._row("宽度", _FMT.format(x1 - x0))
        self._row("高度", _FMT.format(y1 - y0))
        self._row("中心", (f"{_FMT.format((x0 + x1) / 2)}, "
                           f"{_FMT.format((y0 + y1) / 2)}"))

        # 实体自身的关键字段（圆心/半径/起点终点等）。几何列只读：
        # 精确修改要走夹点，不能让用户在属性表里把「起点 X」改成一个数
        # 却绕过顶点池/圆弧角度的语义。
        self._detail_rows(handle, ty)

    def _detail_rows(self, handle: str, ty: str) -> None:
        """从快速表的几何列补几行实体专有属性（只读）。"""
        doc = self._doc
        F = getattr(doc, "fast", None)
        if F is None:
            return
        reg = getattr(doc, "registry", None)
        row = reg.row_of(handle) if reg is not None else -1
        if row < 0:
            return

        def num(col_name: str, label: str, *, degrees: bool = False) -> None:
            arr = getattr(F, col_name, None)
            if arr is None or row >= len(arr):
                return
            try:
                v = float(arr[row])
            except (TypeError, ValueError):
                return
            if degrees:
                self._row(label, _FMT.format(v) + "°")
            else:
                self._row(label, _FMT.format(v))

        if ty == "LINE":
            num("p0x", "起点 X")
            num("p0y", "起点 Y")
            num("p1x", "终点 X")
            num("p1y", "终点 Y")
        elif ty in ("CIRCLE", "ARC"):
            num("p0x", "圆心 X")
            num("p0y", "圆心 Y")
            num("radius", "半径")
            if ty == "ARC":
                num("a0", "起始角", degrees=True)
                num("a1", "终止角", degrees=True)
        elif ty == "TEXT":
            num("p0x", "插入点 X")
            num("p0y", "插入点 Y")
            t = getattr(F, "text", None)
            h = getattr(F, "t_height", None)
            if t is not None and row < len(t):
                raw = t[row]
                try:
                    text = (raw.decode("utf-8", "replace")
                            if isinstance(raw, (bytes, bytearray)) else str(raw))
                except Exception:
                    text = ""
                if text:
                    self._row("内容", text[:120], field="text")
            if h is not None and row < len(h):
                self._row("字高", _FMT.format(float(h[row])), field="height")
        elif ty == "INSERT":
            num("p0x", "插入点 X")
            num("p0y", "插入点 Y")

    # ------------------------------------------------------------ 多个实体

    def _show_many(self, handles: list[str]) -> None:
        doc = self._doc
        reg = getattr(doc, "registry", None)
        self.lbl_title.setText(f"选中 {len(handles)} 个对象")
        self._row("类型", "多种" if reg is None else "见下方统计")
        if reg is None:
            return

        from collections import Counter

        types = Counter()
        layers = Counter()
        x0 = y0 = float("inf")
        x1 = y1 = float("-inf")
        for h in handles:
            row = reg.row_of(h)
            if row < 0:
                continue
            types[self._dxftype(reg, row)] += 1
            layers[reg.layer_name(int(reg.layer_ids[row]))] += 1
            a = reg.aabb[row]
            x0 = min(x0, float(a[0]))
            y0 = min(y0, float(a[1]))
            x1 = max(x1, float(a[2]))
            y1 = max(y1, float(a[3]))
        self._row("类型统计", "、".join(
            f"{k}×{v}" for k, v in types.most_common(6)))
        self._row("图层统计", "、".join(
            f"{k}×{v}" for k, v in layers.most_common(6)))
        if x0 <= x1:
            self._row("合计范围", (f"{_FMT.format(x0)}, {_FMT.format(y0)} – "
                                   f"{_FMT.format(x1)}, {_FMT.format(y1)}"))
            self._row("合计尺寸", (f"{_FMT.format(x1 - x0)} × "
                                   f"{_FMT.format(y1 - y0)}"))
        # 多选时只提供四个公共属性（批量改文字没有意义）。
        if reg is not None:
            self._row("图层", "（双击批量修改）", field="layer")
            self._row("颜色", "（双击批量修改）", field="color")
            self._row("线型", "（双击批量修改）", field="ltype")
            self._row("线宽", "（双击批量修改）", field="lineweight")

    # ------------------------------------------------------------ 编辑交互

    def _choices(self, field: str | None) -> list[str]:
        doc = self._doc
        if field == "layer" and doc is not None:
            return sorted(doc.layers.names())
        if field == "color":
            return [self._color_text(i) for i in (256, 0, *range(1, 256))]
        if field == "ltype" and doc is not None:
            reg = getattr(doc, "registry", None)
            names = list(getattr(reg, "_ltype_names", ()) or ())
            for nm in _LTYPE_CHOICES:
                if nm not in names:
                    names.append(nm)
            return names
        if field == "lineweight":
            return [_lineweight_text(v) for v in _LW_CHOICES]
        return []

    def _on_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._loading or col != 1:
            return
        field = item.data(0, _FIELD)
        if not field:
            return
        handles = list(getattr(getattr(self.canvas, "selection", None),
                               "handles", ()) or ())
        ed = self._editor
        if ed is None or not handles:
            self._say("没有可编辑的文档")
            self.reload()
            return
        value = str(item.text(1)).strip()
        try:
            if field == "layer":
                msg = ed.set_properties(handles, layer=value)
            elif field == "color":
                msg = ed.set_properties(handles, color=_parse_aci(value))
            elif field == "ltype":
                msg = ed.set_properties(handles, ltype=value)
            elif field == "lineweight":
                msg = ed.set_properties(handles,
                                        lineweight=_parse_lineweight(value))
            elif field in ("text", "height"):
                if len(handles) != 1:
                    raise ValueError("文字只能逐个编辑")
                if field == "text":
                    msg = ed.set_text(handles[0], text=value)
                else:
                    msg = ed.set_text(handles[0], height=float(value))
            else:
                return
        except Exception as ex:                          # noqa: BLE001
            self._say(f"修改属性失败：{ex}")
            self.reload()
            return
        self._say(msg)
        self.changed.emit(msg)
        self.reload()

    # ------------------------------------------------------------ 工具

    def _row(self, key: str, value, *, field: str | None = None) -> None:
        it = QTreeWidgetItem(self.tree)
        it.setText(0, key)
        it.setText(1, str(value))
        if field:
            it.setData(0, _FIELD, field)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEditable)
            if field == "color":
                try:
                    aci = _parse_aci(str(value))
                    it.setForeground(1, QBrush(QColor(*aci_to_rgb(aci))))
                except (ValueError, TypeError):
                    pass

    def _say(self, msg: str) -> None:
        if self.canvas is not None and hasattr(self.canvas, "message"):
            self.canvas.message.emit(msg)
        self.lbl_hint.setText(msg)

    @staticmethod
    def _dxftype(reg: GeometryRegistry, row: int) -> str:
        try:
            ids = reg.dxftypes
            if 0 <= row < len(ids):
                name = reg._dxftype_names[int(ids[row])]
                return name or "UNKNOWN"
        except (IndexError, ValueError):
            pass
        return "UNKNOWN"

    @staticmethod
    def _color_text(color: int) -> str:
        if color == 256:
            return "随层 (BYLAYER)"
        if color == 0:
            return "随块 (BYBLOCK)"
        return f"ACI {color}"

    @staticmethod
    def _dxftype_name(reg: GeometryRegistry, row: int) -> str:
        """兼容旧调用点。"""
        return PropertiesPanel._dxftype(reg, row)


def _parse_aci(text: str) -> int:
    if text.startswith("随层"):
        return 256
    if text.startswith("随块"):
        return 0
    if text.upper().startswith("ACI"):
        return int(text[3:].strip())
    return int(text)


def _parse_lineweight(text: str) -> int:
    for v in _LW_CHOICES:
        if text == _lineweight_text(v):
            return v
    raise ValueError(f"未知线宽：{text}")


def _lineweight_text(v: int) -> str:
    if v == -3:
        return "默认 (DEFAULT)"
    if v == -2:
        return "随块 (BYBLOCK)"
    if v == -1:
        return "随层 (BYLAYER)"
    return f"{v / 100.0:.2f} mm"
