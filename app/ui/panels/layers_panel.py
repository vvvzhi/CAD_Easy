"""图层管理器面板。

═══ 这个面板要解决的具体问题 ═══

CAD 里「图层」是用户最频繁操作的对象之一：开关看轮廓、冻结大底图、
锁定参考层、换颜色区分专业。没有面板时这些操作完全不可达 ——
`LayerTable` 有全部能力，但界面上一个入口都没有。

═══ 四个非显然的设计选择 ═══

**① 勾选框改完立刻提交，不做「确定/取消」**
AutoCAD 的图层管理器也是即时生效。用户点一下开关就想看到画面变化；
如果还要点「确定」，那中间的预览就是想当然 —— 画面根本没变。

**② 每个改动单独一步撤销**
「关了三个图层」应该是三步可撤销，而不是一步全撤。原因：用户常常
关错一个再关另一个，全撤会把手滑一起撤掉。

**③ 当前图层不可关闭**
AutoCAD 允许，但结果是「新画的线立刻看不见」。这里直接拒绝并提示，
比让用户困惑要好。

**④ 用 QTreeWidget 而不是 QTableWidget**
图层需要「名称 + 4 个开关 + 颜色 + 线型 + 线宽」多个列，但排序只在
名称上有意义。`QTreeWidget` 的层次结构（未来要支持图层过滤器/组）
比表格更合适，且不需要维护 model 的行列映射。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QColorDialog,
                               QComboBox, QDialog, QDialogButtonBox,
                               QHBoxLayout, QHeaderView, QInputDialog, QLabel,
                               QLineEdit, QMessageBox, QPushButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

from ... import config
from ...kernel.layers import aci_to_rgb

#: 列序：名字 / 开 / 冻结 / 锁定 / 打印 / 颜色 / 线型 / 线宽
COL_NAME, COL_ON, COL_FREEZE, COL_LOCK, COL_PLOT = 0, 1, 2, 3, 4
COL_COLOR, COL_LTYPE, COL_LW = 5, 6, 7

#: 面板列标题
HEADERS = ("图层", "开", "冻结", "锁定", "打印", "颜色", "线型", "线宽")

#: 线宽下拉的候选（毫米；-3 = 默认，-1 = 随层）
LW_CHOICES = (-3, -1, 0, 5, 9, 13, 15, 18, 20, 25, 30, 35, 40, 50,
              53, 60, 70, 80, 90, 100, 106, 120, 140, 158, 200, 211)

#: 常用线型（文件里可能更多；这里只提供最常用的，其余保持原值）
LTYPE_CHOICES = ("Continuous", "ByLayer", "ByBlock", "DASHED", "DOT",
                 "DASHDOT", "CENTER", "HIDDEN", "PHANTOM", "BORDER",
                 "DIVIDE", "ACAD_ISO02W100", "ACAD_ISO04W100")


def _lw_text(v: int) -> str:
    if v == -3:
        return "默认"
    if v == -1:
        return "随层"
    if v == 0:
        return "0.00"
    return f"{v / 100.0:.2f}"


class LayerPanel(QWidget):
    """图层管理器。所有修改都经 `Canvas` 的 editor（命令层）。"""

    #: 用户改了图层状态（参数是提示文字）
    changed = Signal(str)

    def __init__(self, canvas=None, parent=None) -> None:
        super().__init__(parent)
        self.canvas = canvas
        #: 防止「程序改勾选框」触发「用户改勾选框」的回环
        self._loading = False
        self._build()

    # ------------------------------------------------------------ 构建

    def _build(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)

        # ---- 工具栏 ----
        bar = QHBoxLayout()
        bar.setSpacing(4)
        self.btn_new = QPushButton("新建")
        self.btn_new.setToolTip("新建图层")
        self.btn_new.clicked.connect(self._new_layer)
        self.btn_del = QPushButton("删除")
        self.btn_del.setToolTip("删除选中图层（非空图层拒绝删除）")
        self.btn_del.clicked.connect(self._delete_layer)
        self.btn_current = QPushButton("设为当前")
        self.btn_current.setToolTip("把选中图层设为当前图层（$CLAYER）")
        self.btn_current.clicked.connect(self._set_current)
        bar.addWidget(self.btn_new)
        bar.addWidget(self.btn_del)
        bar.addWidget(self.btn_current)
        bar.addStretch(1)
        lay.addLayout(bar)

        # ---- 树 ----
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(list(HEADERS))
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.itemDoubleClicked.connect(self._on_double_clicked)
        hdr = self.tree.header()
        hdr.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        for c in (COL_ON, COL_FREEZE, COL_LOCK, COL_PLOT):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Fixed)
            self.tree.setColumnWidth(c, 38)
        hdr.setSectionResizeMode(COL_COLOR, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(COL_COLOR, 56)
        hdr.setSectionResizeMode(COL_LTYPE, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(COL_LTYPE, 96)
        hdr.setSectionResizeMode(COL_LW, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(COL_LW, 60)
        lay.addWidget(self.tree, 1)

        self.lbl_hint = QLabel("勾选框即时生效；双击颜色/线型/线宽可改")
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

    def reload(self) -> None:
        """从文档重建列表。文档切换、撤销、新建后调用。"""
        self._loading = True
        try:
            self.tree.clear()
            doc = self._doc
            if doc is None:
                return
            for name in doc.layers.names():
                st = doc.layers.get(name)
                it = QTreeWidgetItem(self.tree)
                it.setText(COL_NAME, name)
                it.setData(COL_NAME, Qt.ItemDataRole.UserRole, name)
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                for col, field_name in ((COL_ON, "on"),
                                        (COL_FREEZE, "frozen"),
                                        (COL_LOCK, "locked"),
                                        (COL_PLOT, "plot")):
                    it.setCheckState(
                        col,
                        Qt.CheckState.Checked if getattr(st, field_name)
                        else Qt.CheckState.Unchecked)
                it.setText(COL_COLOR, str(st.color))
                it.setForeground(COL_COLOR, QBrush(QColor(*_aci_rgb(st.color))))
                it.setText(COL_LTYPE, st.linetype)
                it.setText(COL_LW, _lw_text(st.lineweight))
                if name == doc.layers.current:
                    f = it.font(COL_NAME)
                    f.setBold(True)
                    it.setFont(COL_NAME, f)
                    it.setText(COL_NAME, f"{name}  ●")
            self.tree.resizeColumnToContents(COL_COLOR)
        finally:
            self._loading = False

    # ------------------------------------------------------------ 交互

    def _on_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        """勾选框 / 单元格编辑后提交。"""
        if self._loading:
            return
        name = item.data(COL_NAME, Qt.ItemDataRole.UserRole)
        doc = self._doc
        ed = self._editor
        if doc is None or ed is None or not name:
            self._say("没有可编辑的文档")
            self.reload()
            return

        checked = item.checkState(col) == Qt.CheckState.Checked
        field_map = {COL_ON: "on", COL_FREEZE: "frozen",
                     COL_LOCK: "locked", COL_PLOT: "plot"}
        field_name = field_map.get(col)
        if field_name is None:
            return

        # ═══ 当前图层不能关闭 ═══
        # AutoCAD 允许关闭当前图层（结果：新画的东西立刻不可见），
        # 这个行为对用户是纯粹的困惑来源。直接拒绝并解释。
        if field_name == "on" and not checked and doc.layers.current == name:
            self._say(f"「{name}」是当前图层，不能关闭；请先切换到别的图层")
            self.reload()
            return

        try:
            msg = ed.set_layer(name, **{field_name: checked})
        except Exception as ex:                        # noqa: BLE001
            self._say(f"修改失败：{ex}")
            self.reload()
            return
        self.changed.emit(msg)
        self.reload()

    def _on_double_clicked(self, item: QTreeWidgetItem, col: int) -> None:
        name = item.data(COL_NAME, Qt.ItemDataRole.UserRole)
        if not name:
            return
        if col == COL_COLOR:
            self._pick_color(name)
        elif col == COL_LTYPE:
            self._pick_linetype(name)
        elif col == COL_LW:
            self._pick_lineweight(name)
        elif col == COL_NAME:
            self._set_current(name)

    def _pick_color(self, name: str) -> None:
        doc = self._doc
        ed = self._editor
        st = doc.layers.get(name) if doc is not None else None
        if st is None or ed is None:
            return
        cur = QColor(*_aci_rgb(st.color))
        # ═══ 为什么先给 24 个 ACI 色块再开任意取色器 ═══
        # AutoCAD 的图层颜色以 **ACI 索引** 为准（真彩色是附加的 420
        # 组码）。给任意 RGB 会写出 420，而多数图纸交换仍按 ACI 比对，
        # 颜色看起来会不同。所以主入口是 ACI 色板，任意色作为次要选项。
        dlg = _AciColorDialog(cur, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        aci, rgb = dlg.result_color()
        try:
            if aci is not None:
                msg = ed.set_layer(name, color=aci, true_color=None)
            else:
                msg = ed.set_layer(name, true_color=rgb)
        except Exception as ex:                        # noqa: BLE001
            self._say(f"改颜色失败：{ex}")
            return
        self.changed.emit(msg)
        self.reload()

    def _pick_linetype(self, name: str) -> None:
        doc = self._doc
        ed = self._editor
        st = doc.layers.get(name) if doc is not None else None
        if st is None or ed is None:
            return
        choices = list(LTYPE_CHOICES)
        if st.linetype not in choices:
            choices.insert(0, st.linetype)
        cur = choices.index(st.linetype)
        val, ok = QInputDialog.getItem(self, "图层线型",
                                       f"「{name}」的线型：", choices, cur, False)
        if not ok or not val or val == st.linetype:
            return
        try:
            msg = ed.set_layer(name, linetype=val)
        except Exception as ex:                        # noqa: BLE001
            self._say(f"改线型失败：{ex}")
            return
        self.changed.emit(msg)
        self.reload()

    def _pick_lineweight(self, name: str) -> None:
        doc = self._doc
        ed = self._editor
        st = doc.layers.get(name) if doc is not None else None
        if st is None or ed is None:
            return
        texts = [_lw_text(v) for v in LW_CHOICES]
        cur = LW_CHOICES.index(st.lineweight) if st.lineweight in LW_CHOICES else 0
        val, ok = QInputDialog.getItem(self, "图层线宽",
                                       f"「{name}」的线宽（毫米）：",
                                       texts, cur, False)
        if not ok or not val:
            return
        lw = LW_CHOICES[texts.index(val)]
        if lw == st.lineweight:
            return
        try:
            msg = ed.set_layer(name, lineweight=lw)
        except Exception as ex:                        # noqa: BLE001
            self._say(f"改线宽失败：{ex}")
            return
        self.changed.emit(msg)
        self.reload()

    # ------------------------------------------------------------ 按钮

    def _selected_names(self) -> list[str]:
        out = []
        for it in self.tree.selectedItems():
            nm = it.data(COL_NAME, Qt.ItemDataRole.UserRole)
            if nm:
                out.append(nm)
        return out

    def _new_layer(self) -> None:
        ed = self._editor
        doc = self._doc
        if ed is None or doc is None:
            self._say("没有可编辑的文档")
            return
        existing = set(doc.layers.names())
        base = "图层"
        i = 1
        while f"{base}{i}" in existing:
            i += 1
        name, ok = QInputDialog.getText(self, "新建图层", "图层名：",
                                        QLineEdit.EchoMode.Normal, f"{base}{i}")
        if not ok:
            return
        name = (name or "").strip()
        if not name:
            return
        try:
            msg = ed.new_layer(name)
        except Exception as ex:                        # noqa: BLE001
            QMessageBox.warning(self, "新建图层失败", str(ex))
            self._say(f"新建图层失败：{ex}")
            return
        self.changed.emit(msg)
        self.reload()

    def _delete_layer(self) -> None:
        ed = self._editor
        names = self._selected_names()
        if ed is None or not names:
            self._say("请先选择要删除的图层")
            return
        if len(names) > 1:
            self._say("一次只能删除一个图层")
            return
        nm = names[0]
        if QMessageBox.question(
                self, "删除图层", f"确定删除图层「{nm}」？"
                ) != QMessageBox.StandardButton.Yes:
            return
        try:
            msg = ed.delete_layer(nm)
        except Exception as ex:                        # noqa: BLE001
            # 拒绝删除非空图层是**预期行为**，用提示而非错误弹窗
            self._say(f"{ex}")
            return
        self.changed.emit(msg)
        self.reload()

    def _set_current(self, name: str | None = None) -> None:
        ed = self._editor
        if name is None:
            sel = self._selected_names()
            if not sel:
                self._say("请先选择图层")
                return
            name = sel[0]
        if ed is None:
            self._say("没有可编辑的文档")
            return
        try:
            msg = ed.set_current_layer(name)
        except Exception as ex:                        # noqa: BLE001
            self._say(f"切换失败：{ex}")
            return
        self.changed.emit(msg)
        self.reload()

    def _say(self, msg: str) -> None:
        if self.canvas is not None and hasattr(self.canvas, "message"):
            self.canvas.message.emit(msg)
        self.lbl_hint.setText(msg)


# ---------------------------------------------------------------- 颜色对话框

#: ACI 前 24 色的常用近似值（与 `config.ACI_BASIC` 对齐的那一套）。
#: 只用于色板显示，真正的值仍以 ACI 索引写回文件。
_ACI_SWATCH = [
    (1, (255, 0, 0)), (2, (255, 255, 0)), (3, (0, 255, 0)),
    (4, (0, 255, 255)), (5, (0, 0, 255)), (6, (255, 0, 255)),
    (7, (255, 255, 255)), (8, (128, 128, 128)), (9, (192, 192, 192)),
    (10, (255, 0, 0)), (11, (255, 127, 127)), (12, (204, 0, 0)),
    (13, (204, 102, 102)), (14, (153, 0, 0)), (15, (153, 76, 76)),
    (16, (127, 0, 0)), (17, (127, 63, 63)), (18, (76, 0, 0)),
    (19, (76, 38, 38)), (20, (255, 63, 0)), (21, (255, 159, 127)),
    (30, (255, 127, 0)), (40, (255, 191, 0)), (50, (255, 255, 0)),
]


def _aci_rgb(aci: int) -> tuple[int, int, int]:
    # 走内核的同一张表：前 10 色手工、其余 ezdxf 换算。面板自己抄一份
    # 会在 ACI 12/30 这类颜色上与画布显示不一致 —— 用户改完颜色发现
    # 列表里是一个色、图上是另一个色，只能靠猜。
    return aci_to_rgb(aci)


class _AciColorDialog(QDialog):
    """ACI 色板 + 任意色。

    返回值有两种形态（见 `result_color`）：
        (aci, None)   选了标准索引色 —— 写组码 62，最兼容
        (None, rgb)   选了任意色 —— 写组码 420 真彩色
    """

    def __init__(self, current: QColor, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("图层颜色")
        self._aci: int | None = 7
        self._rgb: tuple[int, int, int] | None = None

        lay = QVBoxLayout(self)
        grid = QWidget()
        from PySide6.QtWidgets import QGridLayout

        g = QGridLayout(grid)
        g.setSpacing(2)
        for i, (aci, rgb) in enumerate(_ACI_SWATCH):
            btn = QPushButton()
            btn.setFixedSize(28, 24)
            btn.setStyleSheet(
                f"background:rgb({rgb[0]},{rgb[1]},{rgb[2]});"
                "border:1px solid #555;")
            btn.setToolTip(f"ACI {aci}")
            btn.clicked.connect(lambda _=False, a=aci: self._pick_aci(a))
            g.addWidget(btn, i // 8, i % 8)
        lay.addWidget(grid)

        row = QHBoxLayout()
        self.btn_any = QPushButton("任意颜色…")
        self.btn_any.clicked.connect(self._pick_any)
        row.addWidget(self.btn_any)
        row.addStretch(1)
        lay.addLayout(row)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _pick_aci(self, aci: int) -> None:
        self._aci = aci
        self._rgb = None
        self.accept()

    def _pick_any(self) -> None:
        c = QColorDialog.getColor(QColor(255, 255, 255), self, "任意颜色")
        if not c.isValid():
            return
        self._aci = None
        self._rgb = (c.red(), c.green(), c.blue())
        self.accept()

    def result_color(self):
        return self._aci, self._rgb
