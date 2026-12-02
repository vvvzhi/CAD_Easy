"""主窗口：菜单、工具栏、状态栏、文件操作。M0 版本。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QCursor, QKeySequence
from PySide6.QtWidgets import (QApplication, QDockWidget, QFileDialog, QLabel,
                               QDialog, QDialogButtonBox, QFormLayout, QDoubleSpinBox,
                               QMainWindow, QMenu, QMessageBox, QProgressBar,
                               QPushButton, QStatusBar, QToolBar)

from .. import config
from ..io.async_io import IoThread, open_task, save_task
from ..command.dispatch import CommandDispatcher
from ..kernel.document import Document
from .canvas import _TOOL_HINT, Canvas
from .panels import CommandLinePanel, LayerPanel, PropertiesPanel


#: 状态栏提示 = 画布自带提示 + 选择模式说明。
#:
#: 这里早先复制了一份提示表，只抄了 5 条绘图工具 —— 结果标注 6 条、
#: 变换 4 条全都没有状态栏提示，界面看起来像「没实现」。改成直接复用
#: 画布那张表，单一数据源，加新工具时不会漏。
_TOOL_HINTS = {"": "选择模式：点选实体 / 空白处拖框选择；Delete 删除",
               **_TOOL_HINT}


def _hint_for(tool: str) -> str:
    return _TOOL_HINTS.get(tool, "")


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"{config.APP_NAME} {config.APP_VERSION}")
        self.resize(1400, 900)

        self.canvas = Canvas(self)
        self.setCentralWidget(self.canvas)

        self._build_panels()

        self._build_actions()
        self._build_menus()
        self._build_toolbar()
        self._build_statusbar()

        self.canvas.camera_changed.connect(self._update_view_info)
        self.canvas.cursor_moved.connect(self._update_cursor)
        self.canvas.stats_updated.connect(self._update_stats)
        self.canvas.selection_changed.connect(self._on_selection_changed)
        self.canvas.selection_changed.connect(self.props.reload)
        self.canvas.message.connect(self._say)
        self.cmdline.command_entered.connect(self._on_command)
        self.layer_panel.changed.connect(self._say)

        self.document: Document | None = None
        #: 当前 IO 任务（同一时刻只允许一个，避免两个线程抢同一文件）
        self._io: IoThread | None = None
        self._pending_path: Path | None = None
        #: 跨命令保存的「上一条命令」。每次回车新建 dispatcher（selection
        #: 必须是实时视图），但 last 必须留在这里，空回车重复才有效。
        self._last_command = ""
        self._new_document()

    # ------------------------------------------------------------ UI 构建

    def _build_panels(self) -> None:
        """三块侧边面板：图层 / 属性 / 命令行。

        ═══ 为什么用 QDockWidget 而不是 QSplitter ═══
        用户需要「关掉属性面板腾出画布」以及「把图层管理器拖到左边」。
        QSplitter 两者都做不到；QDockWidget 是 Qt 的标准方案，还自带
        视图菜单（Qt 自动在右键菜单里列出可停靠面板）。
        """
        self.layer_panel = LayerPanel(self.canvas, self)
        self.props = PropertiesPanel(self.canvas, self)
        self.cmdline = CommandLinePanel(self.canvas, self)

        self.dock_layers = QDockWidget("图层管理器", self)
        self.dock_layers.setObjectName("dock_layers")
        self.dock_layers.setWidget(self.layer_panel)
        self.dock_layers.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea
            | Qt.DockWidgetArea.RightDockWidgetArea)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea,
                           self.dock_layers)

        self.dock_props = QDockWidget("属性", self)
        self.dock_props.setObjectName("dock_props")
        self.dock_props.setWidget(self.props)
        self.dock_props.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea
            | Qt.DockWidgetArea.RightDockWidgetArea)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea,
                           self.dock_props)
        self.tabifyDockWidget(self.dock_layers, self.dock_props)

        self.dock_cmd = QDockWidget("命令行", self)
        self.dock_cmd.setObjectName("dock_cmd")
        self.dock_cmd.setWidget(self.cmdline)
        self.dock_cmd.setAllowedAreas(
            Qt.DockWidgetArea.BottomDockWidgetArea
            | Qt.DockWidgetArea.TopDockWidgetArea)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea,
                           self.dock_cmd)
        self.dock_cmd.setVisible(True)

    def _build_actions(self) -> None:
        self.act_new = QAction("新建(&N)", self, shortcut=QKeySequence.StandardKey.New,
                               triggered=self._new_document)
        self.act_open = QAction("打开(&O)…", self, shortcut=QKeySequence.StandardKey.Open,
                                triggered=self._open)
        self.act_save = QAction("保存(&S)", self, shortcut=QKeySequence.StandardKey.Save,
                                triggered=self._save)
        self.act_save_as = QAction("另存为(&A)…", self,
                                   shortcut=QKeySequence.StandardKey.SaveAs,
                                   triggered=self._save_as)
        self.act_exit = QAction("退出(&X)", self, shortcut="Ctrl+Q",
                                triggered=self.close)

        # ---------------- 导出（补功能空白） ----------------
        # 导出**不是另存为**：另存为写 DXF/DWG（可再编辑），导出写
        # PNG/PDF/SVG（给甲方、贴文档、打印）。用户对「另存为」的预期是
        # 「得到一个能再打开继续画的文件」，把两者混在一起会让人把
        # 导出的 PNG 当图纸再打开，然后发现什么都编辑不了。
        self.act_export = QAction("导出图片…(&E)", self,
                                  shortcut="Ctrl+Shift+E",
                                  triggered=self._do_export)

        self.act_fit = QAction("缩放至范围(&F)", self, shortcut="F",
                               triggered=self.canvas.zoom_extents)
        self.act_grid = QAction("显示栅格(&G)", self, shortcut="G", checkable=True,
                                checked=True, triggered=self._toggle_grid)
        self.act_stats = QAction("显示统计", self, shortcut="F12", checkable=True,
                                 checked=True, triggered=self._toggle_stats)

        # ---------------- 编辑（G3） ----------------
        self.act_undo = QAction("撤销(&U)", self,
                                shortcut=QKeySequence.StandardKey.Undo,
                                triggered=self._undo)
        self.act_redo = QAction("重做(&R)", self,
                                shortcut=QKeySequence.StandardKey.Redo,
                                triggered=self._redo)
        self.act_delete = QAction("删除(&D)", self, shortcut="Del",
                                  triggered=self._delete)
        self.act_select_all = QAction("全选(&A)", self,
                                      shortcut=QKeySequence.StandardKey.SelectAll,
                                      triggered=self._select_all)
        self.act_deselect = QAction("取消选择", self, shortcut="Esc",
                                    triggered=self._deselect)

        self.act_draw_line = QAction("直线(&L)", self, shortcut="L",
                                     triggered=lambda: self._set_tool("line"))
        self.act_draw_circle = QAction("圆(&C)", self, shortcut="C",
                                       triggered=lambda: self._set_tool("circle"))
        self.act_draw_arc = QAction("圆弧(&A)", self, shortcut="A",
                                    triggered=lambda: self._set_tool("arc"))
        self.act_draw_poly = QAction("多段线(&P)", self, shortcut="P",
                                     triggered=lambda: self._set_tool("polyline"))
        self.act_draw_hatch = QAction("实心填充(&H)", self, shortcut="Shift+H",
                                     triggered=lambda: self.canvas.set_hatch_pattern(""))
        self.act_hatch_pattern = QAction("图案填充…", self,
                                        triggered=self._hatch_pattern_popup)

        # ---------------- 标注（M3） ----------------
        # 快捷键避开已有字母：线 L / 圆 C / 弧 A / 多段线 P，
        # 标注取 D 系（Linear / Aligned / aNgle / Radius / Diameter / Ordinate）。
        self.act_dim_linear = QAction(
            "线性标注(&M)", self, shortcut="D",
            triggered=lambda: self._set_tool("dimlinear"))
        self.act_dim_aligned = QAction(
            "对齐标注(&A)", self, shortcut="Shift+A",
            triggered=lambda: self._set_tool("dimaligned"))
        self.act_dim_angular = QAction(
            "角度标注(&G)", self, shortcut="Shift+G",
            triggered=lambda: self._set_tool("dimangular"))
        self.act_dim_radius = QAction(
            "半径标注(&R)", self, shortcut="Shift+R",
            triggered=lambda: self._set_tool("dimradius"))
        self.act_dim_diameter = QAction(
            "直径标注(&D)", self, shortcut="Shift+D",
            triggered=lambda: self._set_tool("dimdiameter"))
        self.act_dim_ordinate = QAction(
            "坐标标注(&O)", self, shortcut="Shift+O",
            triggered=lambda: self._set_tool("dimordinate"))
        # ---------------- 修改（M3e 界面接线） ----------------
        # 这四条命令在命令层早就齐了（MOVE/COPY/ROTATE/SCALE 各有测试），
        # 但一直没有界面入口 —— 用户能画图却几乎不能改图。快捷键取
        # AutoCAD 习惯：M 移动、CO 复制、RO 旋转、SC 缩放。
        self.act_move = QAction("移动(&M)", self, shortcut="M",
                                triggered=lambda: self._set_tool("move"))
        self.act_copy = QAction("复制(&C)", self, shortcut="Ctrl+C",
                                triggered=lambda: self._set_tool("copy"))
        self.act_rotate = QAction("旋转(&O)", self, shortcut="Ctrl+R",
                                  triggered=lambda: self._set_tool("rotate"))
        # 与导出的 Ctrl+Shift+E 错开；Qt 不接受 "SC" 多字符字符串，
        # Ctrl+Shift+S 又是「另存为」，所以用 Ctrl+Alt+S。
        self.act_scale = QAction("缩放(&S)", self, shortcut="Ctrl+Alt+S",
                                 triggered=lambda: self._set_tool("scale"))

        # ---------------- 插入块（INSERT） ----------------
        # 菜单是**动态的**：块表随打开的图纸变化，在 `_build_menus` 时
        # 一次性展开会把上一个文档的块名留在菜单里。
        self.act_insert = QAction("插入块(&I)…", self,
                                  triggered=self._insert_menu_popup)
        self.menu_insert = QMenu("插入块(&I)", self)

        # ---------------- M6 高频编辑 ----------------
        self.act_mirror = QAction("镜像(&I)", self, shortcut="MI",
                                  triggered=lambda: self._set_tool("mirror"))
        self.act_offset = QAction("偏移(&O)", self, shortcut="OF",
                                  triggered=lambda: self._set_tool("offset"))
        self.act_trim = QAction("修剪(&T)", self, shortcut="TR",
                                triggered=lambda: self._set_tool("trim"))
        self.act_array_rect = QAction("矩形阵列…", self,
                                      triggered=self._array_rect_dialog)
        self.act_array_polar = QAction("环形阵列…", self,
                                       triggered=self._array_polar_dialog)

        self.act_edit_text = QAction("编辑文字(F2)", self, shortcut="F2",
                                     triggered=self._edit_selected_text)

        self.act_focus_command = QAction(
            "命令输入(&>)", self, shortcut="/",
            triggered=self.cmdline.focus_input)

        self.act_about = QAction("关于", self, triggered=self._about)

    def _build_menus(self) -> None:
        mb = self.menuBar()
        m_file = mb.addMenu("文件(&F)")
        m_file.addActions([self.act_new, self.act_open])
        m_file.addSeparator()
        m_file.addActions([self.act_save, self.act_save_as])
        m_file.addSeparator()
        m_file.addAction(self.act_export)
        m_file.addSeparator()
        m_file.addAction(self.act_exit)

        m_view = mb.addMenu("视图(&V)")
        m_view.addActions([self.dock_layers.toggleViewAction(),
                           self.dock_props.toggleViewAction(),
                           self.dock_cmd.toggleViewAction()])
        m_view.addSeparator()
        m_view.addAction(self.act_fit)
        m_view.addActions([self.act_grid, self.act_stats])
        m_view.addSeparator()
        m_view.addAction(self.act_focus_command)

        m_edit = mb.addMenu("编辑(&E)")
        m_edit.addActions([self.act_undo, self.act_redo])
        m_edit.addSeparator()
        m_edit.addActions([self.act_delete, self.act_select_all,
                           self.act_deselect])

        m_draw = mb.addMenu("绘制(&D)")
        m_draw.addActions([self.act_draw_line, self.act_draw_circle,
                           self.act_draw_arc, self.act_draw_poly,
                           self.act_draw_hatch, self.act_hatch_pattern])
        m_draw.addSeparator()
        m_draw.addAction(self.act_insert)
        m_draw.addSeparator()
        m_draw.addActions([self.act_dim_linear, self.act_dim_aligned,
                           self.act_dim_angular, self.act_dim_radius,
                           self.act_dim_diameter, self.act_dim_ordinate])
        m_edit.addSeparator()
        m_edit.addActions([self.act_move, self.act_copy,
                           self.act_rotate, self.act_scale])
        m_edit.addSeparator()
        m_edit.addActions([self.act_mirror, self.act_offset, self.act_trim,
                           self.act_array_rect, self.act_array_polar])
        m_edit.addSeparator()
        m_edit.addAction(self.act_edit_text)

        m_help = mb.addMenu("帮助(&H)")
        m_help.addAction(self.act_about)

    def _build_toolbar(self) -> None:
        tb = QToolBar("主工具栏", self)
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        tb.addActions([self.act_new, self.act_open, self.act_save])
        tb.addSeparator()
        tb.addActions([self.act_undo, self.act_redo])
        tb.addSeparator()
        tb.addActions([self.act_move, self.act_copy,
                       self.act_rotate, self.act_scale,
                       self.act_mirror, self.act_offset, self.act_trim])
        tb.addSeparator()
        tb.addActions([self.act_draw_line, self.act_draw_circle,
                       self.act_draw_arc, self.act_draw_poly,
                       self.act_draw_hatch, self.act_hatch_pattern])
        tb.addAction(self.act_insert)
        tb.addSeparator()
        tb.addActions([self.act_dim_linear, self.act_dim_aligned,
                       self.act_dim_angular, self.act_dim_radius,
                       self.act_dim_diameter, self.act_dim_ordinate])
        tb.addSeparator()
        tb.addAction(self.act_fit)
        tb.addSeparator()
        tb.addAction(self.act_grid)
        self.addToolBar(tb)

    def _build_statusbar(self) -> None:
        sb = QStatusBar(self)
        self.setStatusBar(sb)

        self.lbl_coord = QLabel("X 0.000  Y 0.000")
        self.lbl_view = QLabel("缩放 1.0")
        self.lbl_sel = QLabel("")
        self.lbl_stats = QLabel("")
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(180)
        self.progress.setVisible(False)
        # 取消按钮：只在有任务时出现。它让「ODA 6 秒」变成可打断的操作，
        # 而不是只能干等。
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.setMaximumWidth(60)
        self.btn_cancel.clicked.connect(self._cancel_io)

        sb.addWidget(self.lbl_coord)
        sb.addWidget(self.lbl_view)
        sb.addWidget(self.lbl_sel)
        sb.addPermanentWidget(self.progress)
        sb.addPermanentWidget(self.btn_cancel)
        sb.addPermanentWidget(self.lbl_stats)

    # ------------------------------------------------------------ 状态更新

    def _update_cursor(self, x: float, y: float) -> None:
        self.lbl_coord.setText(f"X {x:,.3f}  Y {y:,.3f}")

    def _update_view_info(self) -> None:
        self.lbl_view.setText(f"缩放 {self.canvas.camera.scale:.4g} px/u")

    def _update_stats(self, stats) -> None:
        self.lbl_stats.setText(
            f"{stats.fps:.0f} fps   可见 {stats.visible_entities}")

    def _toggle_grid(self, on: bool) -> None:
        self.canvas.show_grid = on
        self.canvas.update()

    def _toggle_stats(self, on: bool) -> None:
        self.canvas.show_stats = on
        self.canvas.update()

    # ------------------------------------------------------------ 编辑（G3）

    def _do_export(self) -> None:
        """导出当前图纸为 PNG / PDF / SVG。

        ═══ 默认值为什么这么定 ═══
        默认格式取 PDF：导出的常见用途是「发给别人看/打印」，PDF 不带
        额外设置就能打开。默认尺寸取 A4 横向（`ExportOptions` 的缺省），
        而不是「当前窗口大小」—— 后者本质是屏幕截图，缩放过的视图导出
        出来只有局部，用户会以为图纸坏了。

        ═══ 为什么扩展名以筛选器为准 ═══
        用户选了「PNG 图片」但文件名写成 `图.pdf`，或干脆不写扩展名。
        硬加 `.pdf` 会得到 `图.pdf.png` 或与筛选器不符的文件。以筛选器
        定格式，文件名的扩展名只在「已是我们支持的三种之一」时保留。
        """
        if self._busy():
            return
        doc = self.document
        if doc is None:
            self._say("导出：还没有打开图纸")
            return
        if len(doc.registry) == 0:
            self._say("导出：图纸是空的，没有可导出的内容")
            return

        # 默认文件名沿用当前图纸名（`Document.path` 在保存成功后更新）；
        # 新图纸还没有路径，用「图纸」作占位。
        src = getattr(doc, "path", None)
        base = (Path(src).stem if src else "图纸")
        filters = ("PDF 文档 (*.pdf);;PNG 图片 (*.png);;"
                   "SVG 矢量图 (*.svg)")
        fn, chosen = QFileDialog.getSaveFileName(
            self, "导出", str(Path(base).with_suffix(".pdf")), filters)
        if not fn:
            return
        dst = Path(fn)
        want = ".pdf"
        if "PNG" in chosen:
            want = ".png"
        elif "SVG" in chosen:
            want = ".svg"
        if dst.suffix.lower() not in (".pdf", ".png", ".svg"):
            dst = dst.with_suffix(want)

        from ..io import export as EX

        try:
            EX.export(doc, dst)
        except Exception as ex:                        # noqa: BLE001
            QMessageBox.warning(self, "导出失败",
                                f"{type(ex).__name__}: {ex}")
            self._say(f"导出失败：{ex}")
            return
        self._say(f"已导出 {dst.name}")
        self.statusBar().showMessage(f"已导出 {dst}", 8000)

    def _insert_menu_popup(self) -> None:
        """在工具栏按钮下方弹出「可用块」列表。

        ═══ 为什么用弹出菜单而不是对话框 ═══
        块列表通常只有几十项，且选完立刻要在图里点位置。对话框要
        「确定/取消」两次点击再回到画布；弹出菜单选完就进入放置状态，
        少两次操作，且不会遮挡视图（用户要看着图纸选位置）。

        ═══ 为什么不缓存 ═══
        块表随图纸变化（换文档、画一条标注就多一个 `*D` 块）。每次
        弹出时重建：读的是内存里的 `F.raw`，几十项实测 <5ms。
        """
        if self._busy():
            return
        doc = self.document
        if doc is None:
            self._say("插入块：还没有打开图纸")
            return
        from ..kernel.blocks import block_infos

        try:
            infos = [b for b in block_infos(doc) if b.n_entities > 0]
        except Exception as ex:                        # noqa: BLE001
            self._say(f"读取块表失败：{ex}")
            return

        menu = QMenu(self)
        self.menu_insert = menu
        if not infos:
            act = menu.addAction("（图纸里没有可插入的块）")
            act.setEnabled(False)
        else:
            for info in infos:
                act = menu.addAction(info.label)
                act.setToolTip(f"基点 ({info.base_x:g}, {info.base_y:g})")
                act.triggered.connect(
                    lambda _checked=False, nm=info.name:
                    self._start_insert(nm))
        # 弹出位置：工具栏按钮下方；没有按钮时（菜单触发）用光标处
        btn = self.toolBar.widgetForAction(self.act_insert)
        if btn is not None:
            menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        else:
            menu.exec(QCursor.pos())

    def _hatch_pattern_popup(self) -> None:
        """在工具栏按钮下方弹出「填充图案」列表。"""
        if self._busy():
            return
        from ..kernel.hatch_patterns import LABELS

        menu = QMenu(self)
        self.menu_hatch_pattern = menu
        for label, name in LABELS.items():
            act = menu.addAction(label)
            act.triggered.connect(
                lambda _checked=False, nm=name: self._start_hatch(nm))
        btn = self.toolBar.widgetForAction(self.act_hatch_pattern)
        if btn is not None:
            menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        else:
            menu.exec(QCursor.pos())

    def _start_hatch(self, name: str) -> None:
        """选定图案 → 进入填充取点状态。"""
        self.canvas.setFocus()
        self.canvas.set_hatch_pattern(name)
        self.statusBar().showMessage(
            f"图案填充 {name}：点边界顶点，右键完成", 6000)

    def _start_insert(self, name: str) -> None:
        """选定块 → 进入放置状态。"""
        self.canvas.setFocus()
        self.canvas.set_insert_block(name)
        self.statusBar().showMessage(f"插入块 {name}：点击放置位置", 6000)

    # ------------------------------------------------------------ 文本命令
    def _on_command(self, text: str) -> None:
        """命令行回车 → 统一调度器。按钮/快捷键/文本命令共用一条路。"""
        if self._busy():
            self.cmdline.append("正在读写文件，请稍候")
            return
        ed = self.canvas.editor
        if ed is None:
            self.cmdline.append("当前文档不支持编辑（新建文档尚未建立快速索引）")
            return
        # 每次命令新建调度器：selection 是实时视图，不能缓存。
        disp = CommandDispatcher(
            ed, selection=lambda: list(self.canvas.selection.handles)
            if self.canvas.selection else [], last=self._last_command)
        result = disp.execute(text)
        self._last_command = disp.last
        # 执行**带参数**的命令前先退出当前取点工具：否则用户先按了 L
        # 进入画线，再敲 `C 0,0 5`，画完圆却还停在 line 工具里，
        # 下一次点击又画一条线 —— 与 AutoCAD「新命令取消旧命令」不符。
        if result.kind in ("executed", "special") and self.canvas.tool:
            self.canvas.set_tool("")
        if result.kind == "tool":
            if result.tool == "hatch" and getattr(result, "params", None):
                p = result.params
                self.canvas.set_hatch_pattern(
                    p.get("pattern", ""), scale=p.get("scale", 1.0),
                    angle=p.get("angle", 0.0))
            elif result.tool == "hatch":
                # 命令行 `H` 不带参数 = 实心；必须清掉上次选的图案
                self.canvas.set_hatch_pattern("")
            else:
                self._set_tool(result.tool)
        elif result.kind == "special":
            if result.tool == "fit":
                self.canvas.zoom_extents()
            elif result.tool == "clear":
                self.cmdline.clear()
            elif result.tool == "insert_menu":
                # `I` 不带参数：弹出与「插入」菜单同一份块列表。
                # 复用同一个函数，避免命令行与菜单各维护一份块表。
                self._insert_menu_popup()
        if result.message:
            self.cmdline.append(
                ("命令： " if result.kind in ("tool", "help")
                 else "错误： " if result.kind == "error" else "") + result.message)
            self._say(result.message.splitlines()[0])
        self._refresh_edit_state()

    def _set_tool(self, tool: str) -> None:
        if self._busy():
            return
        self.canvas.setFocus()
        self.canvas.set_tool(tool)
        self.statusBar().showMessage(_hint_for(tool), 6000)

    # ------------------------------------------------------------ M6 阵列
    def _array_rect_dialog(self) -> None:
        """弹窗输入矩形阵列参数，对当前选择执行。"""
        if not self.canvas.selection:
            self.canvas.message.emit("矩形阵列：请先选中实体")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("矩形阵列")
        form = QFormLayout(dlg)
        rows = QDoubleSpinBox(dlg); rows.setDecimals(0)
        rows.setRange(1, 100); rows.setValue(2)
        cols = QDoubleSpinBox(dlg); cols.setDecimals(0)
        cols.setRange(1, 100); cols.setValue(2)
        rs = QDoubleSpinBox(dlg); rs.setRange(-1e6, 1e6); rs.setValue(10)
        cs = QDoubleSpinBox(dlg); cs.setRange(-1e6, 1e6); cs.setValue(10)
        form.addRow("行数", rows); form.addRow("列数", cols)
        form.addRow("行间距", rs); form.addRow("列间距", cs)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel, dlg)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            msg = self.canvas.editor.array_rect(
                list(self.canvas.selection.handles),
                rows=int(rows.value()), cols=int(cols.value()),
                row_spacing=rs.value(), col_spacing=cs.value())
            self.canvas.message.emit(msg)
        except Exception as ex:                      # noqa: BLE001
            self.canvas.message.emit(f"矩形阵列失败：{ex}")

    def _array_polar_dialog(self) -> None:
        """弹窗输入环形阵列参数，对当前选择执行。"""
        if not self.canvas.selection:
            self.canvas.message.emit("环形阵列：请先选中实体")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("环形阵列")
        form = QFormLayout(dlg)
        count = QDoubleSpinBox(dlg); count.setDecimals(0)
        count.setRange(2, 1000); count.setValue(4)
        angle = QDoubleSpinBox(dlg); angle.setRange(-720, 720)
        angle.setValue(360)
        form.addRow("副本总数（含源）", count)
        form.addRow("分布角度 (°)", angle)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel, dlg)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            F = self.canvas.editor.table.F
            rows = [self.canvas.editor.table.row_of(h)
                    for h in self.canvas.selection.handles]
            box = F.aabb[rows]
            cx = (float(box[:, 0].min()) + float(box[:, 2].max())) / 2.0
            cy = (float(box[:, 1].min()) + float(box[:, 3].max())) / 2.0
            msg = self.canvas.editor.array_polar(
                list(self.canvas.selection.handles), cx, cy,
                count=int(count.value()), angle=angle.value())
            self.canvas.message.emit(msg)
        except Exception as ex:                      # noqa: BLE001
            self.canvas.message.emit(f"环形阵列失败：{ex}")

    def _undo(self) -> None:
        if self._busy():
            return
        self.canvas.setFocus()
        msg = self.canvas.undo()
        self._say(msg)
        self.layer_panel.reload()
        self.props.reload()

    def _redo(self) -> None:
        if self._busy():
            return
        self.canvas.setFocus()
        msg = self.canvas.redo()
        self._say(msg)
        self.layer_panel.reload()
        self.props.reload()

    def _delete(self) -> None:
        if self._busy():
            return
        self._say(self.canvas.delete_selection())

    def _select_all(self) -> None:
        """全选可见实体（逻辑删除的不算）。"""
        doc = self.document
        if doc is None or self.canvas.editor is None:
            return
        reg = doc.registry
        dead = doc.dead_rows
        n = len(reg)
        handles = [reg.handle_of(r) for r in range(n) if r not in dead]
        self.canvas.selection.set(handles)
        self.canvas.selection_changed.emit(len(self.canvas.selection))
        self.canvas.update()
        self._say(f"选中 {len(handles)} 个实体")

    def _deselect(self) -> None:
        self.canvas.cancel_tool()

    def _edit_selected_text(self) -> None:
        """F2：编辑当前选中项的文字（TEXT / MTEXT / 标注尺寸）。"""
        if self._busy():
            return
        sel = self.canvas.selection
        if not sel or self.canvas.editor is None:
            self._say("请先选中一个文字或标注")
            return
        tbl = self.canvas.editor.table
        for h in sel.handles:
            try:
                r = tbl.row_of(h)
                ty = tbl.type_of(r)
            except Exception:
                continue
            if ty in ("TEXT", "MTEXT", "ATTRIB"):
                self.canvas._edit_text_dialog(h, ty, self.canvas._row_text(r))
                return
            if ty == "DIMENSION":
                self.canvas._edit_text_dialog(
                    h, ty, self.canvas._row_dim_text(r))
                return
        self._say("选中项不是可编辑的文字或标注")

    def _say(self, msg: str) -> None:
        """状态栏提示（并刷新撤销可用状态）。"""
        if msg:
            self.statusBar().showMessage(msg, 5000)
        self._refresh_edit_state()

    def _on_selection_changed(self, n: int) -> None:
        self.act_delete.setEnabled(n > 0)
        # 变换命令没有选择就没有意义。灰掉而不是「点了之后提示」：
        # 工具栏上五个按钮里四个是死的，用户一眼就能看懂要先选东西。
        for a in (self.act_move, self.act_copy, self.act_rotate,
                  self.act_scale):
            a.setEnabled(n > 0)
        if n:
            self.lbl_sel.setText(f"选中 {n}")
        else:
            self.lbl_sel.setText("")

    def _refresh_edit_state(self) -> None:
        """撤销/重做动作的可用性来自撤销栈，不是猜的。"""
        ed = self.canvas.editor
        st = ed.stack if ed is not None else None
        n_sel = len(self.canvas.selection) if self.canvas.selection else 0
        for a in (self.act_move, self.act_copy, self.act_rotate,
                  self.act_scale):
            a.setEnabled(n_sel > 0)
        self.act_undo.setEnabled(bool(st and st.can_undo))
        self.act_redo.setEnabled(bool(st and st.can_redo))
        if st is not None:
            name = st.undo_name()
            self.act_undo.setText(f"撤销 {name}" if name else "撤销(&U)")
            name = st.redo_name()
            self.act_redo.setText(f"重做 {name}" if name else "重做(&R)")

    # ------------------------------------------------------------ 文件操作

    def _new_document(self) -> None:
        old = self.document
        if old is not None and old.modified:
            if not self._confirm_discard(old):
                return
        self.document = Document.new()
        self._last_command = ""
        self.canvas.set_document(self.document)
        if old is not None and old is not self.document:
            old.close()
        self.layer_panel.reload()
        self.props.reload()
        self.cmdline.append("新建图纸")
        self.setWindowTitle(f"未命名 - {config.APP_NAME}")
        self._refresh_edit_state()
        # 早先这里用 QTimer 延时塞一批 M0 演示实体。它直接调
        # `modelspace().add_*()` + `rebuild_index()`，既违反「修改必经命令层」，
        # 又把新建文档的 fast/editor 冲成 None（抵消 P1-0），还有把演示
        # 实体写进随后打开的图纸的时序风险。新建图纸必须是真的空图。

    # ------------------------------------------------------------ 异步任务

    def _busy(self) -> bool:
        """有没有 IO 任务在处理。

        判据是「引用还在」，而不是 `isRunning()`：线程函数返回后到
        `finished` 信号送达之间有一个空窗期（主线程被别的槽占着时更明显），
        此时 `isRunning()` 已是 False 但清理还没做完。用 `isRunning()`
        会让这个空窗被当成空闲，用户能发起新任务，而旧线程迟到的
        `finished` 又把 `self._io` 清成 None、把菜单错误地启用。
        清理统一由 `_end_io` 负责（且带身份校验），所以引用就是真相。
        """
        return self._io is not None

    def _cancel_io(self) -> None:
        if self._busy():
            self._io.cancel()
            self.btn_cancel.setEnabled(False)
            self.btn_cancel.setText("正在取消…")
            self.statusBar().showMessage("正在取消…")

    def _begin_io(self, thread: IoThread, on_done, on_failed=None) -> None:
        """挂上进度/取消 UI，接管生命周期。"""
        self._io = thread
        self.progress.setVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.btn_cancel.setVisible(True)
        self.btn_cancel.setEnabled(True)
        self.btn_cancel.setText("取消")
        # 统一 IO 锁：文件菜单 + 全部编辑动作 + 画布输入 + 命令输入框。
        # 早先只禁四个文件动作，用户在保存/打开线程读 Document 的同时
        # 仍可画线、删除、拖夹点、双击改文字 —— 半新半旧的文件与竞态
        # 崩溃都从这里来。平移/缩放是只读视图操作，保持可用。
        self._set_file_actions(False)
        self.canvas.io_locked = True
        self.cmdline.set_input_enabled(False)

        thread.progress.connect(self._on_io_progress)
        thread.done.connect(on_done)
        thread.failed.connect(on_failed or self._on_io_failed)
        thread.aborted.connect(self._on_io_aborted)
        # 身份校验：一个迟到的旧线程不得拆掉后来者的现场
        thread.finished.connect(lambda t=thread: self._end_io(t))
        thread.start()

    def _on_io_progress(self, frac: float, msg: str) -> None:
        if frac < 0:
            # 进度未知（ODA 子进程）→ 切到忙碌动画，避免假装有百分比
            if self.progress.maximum() != 0:
                self.progress.setRange(0, 0)
        else:
            if self.progress.maximum() == 0:
                self.progress.setRange(0, 100)
            self.progress.setValue(int(frac * 100))
        self.statusBar().showMessage(msg)

    def _end_io(self, thread=None) -> None:
        # 只有「当前任务」的收尾才动 UI；旧线程迟到的 finished 直接忽略
        if thread is not None and thread is not self._io:
            return
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.btn_cancel.setVisible(False)
        self.btn_cancel.setEnabled(True)
        self.btn_cancel.setText("取消")
        self._set_file_actions(True)
        self.canvas.io_locked = False
        self.cmdline.set_input_enabled(True)
        self._io = None
        # 不动 `_pending_path`：它的生命周期由 `_open` → `_on_open_done`
        # 掌握。在这里清会依赖「`done` 信号一定先于 `finished` 送达」，
        # 而取消路径上 `_on_open_done` 根本不会跑，留着也无害。

    def _on_io_aborted(self) -> None:
        self.statusBar().showMessage("已取消", 3000)

    def _on_io_failed(self, detail: str) -> None:
        QMessageBox.critical(self, "操作失败", detail)

    def _io_actions(self):
        """IO 期间必须禁用的全部动作（文件 + 会改文档的编辑动作）。

        只禁文件菜单时，用户在保存/打开线程读 Document 的同时仍能
        撤销、删除、变换、改图层/属性 —— 保存出半新半旧文件，或在
        打开替换文档后把编辑落到旧文档。视图类（fit/grid/stats）与
        export 不碰当前文档数据，保持可用。
        """
        return (
            self.act_new, self.act_open, self.act_save, self.act_save_as,
            self.act_undo, self.act_redo, self.act_delete,
            self.act_select_all, self.act_deselect,
            self.act_draw_line, self.act_draw_circle, self.act_draw_arc,
            self.act_draw_poly, self.act_draw_hatch, self.act_hatch_pattern,
            self.act_dim_linear, self.act_dim_aligned, self.act_dim_angular,
            self.act_dim_radius, self.act_dim_diameter, self.act_dim_ordinate,
            self.act_move, self.act_copy, self.act_rotate, self.act_scale,
            self.act_mirror, self.act_offset, self.act_trim,
            self.act_array_rect, self.act_array_polar,
            self.act_edit_text, self.act_insert,
        )

    def _set_file_actions(self, enabled: bool) -> None:
        # 名字沿用旧调用点；语义已扩展为「全部 IO 敏感动作」。
        for a in self._io_actions():
            a.setEnabled(enabled)
        # 恢复时让 `_refresh_edit_state()` 按选择/撤销栈决定编辑动作，
        # 而不是一股脑全开（无选择时移动/删除本就该是灰的）。
        if enabled:
            self._refresh_edit_state()

    # ------------------------------------------------------------ 打开

    def _open(self) -> None:
        if self._busy():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "打开图纸", "",
            "CAD 文件 (*.dwg *.dxf);;DWG (*.dwg);;DXF (*.dxf);;所有文件 (*)")
        if not path:
            return
        self._pending_path = Path(path)
        self._begin_io(IoThread(open_task(path), self, name=Path(path).name),
                       self._on_open_done)

    def _on_open_done(self, new_doc) -> None:
        """工作线程只做了解析 + 索引；瓦片构建必须回到主线程（要造 Qt 对象）。"""
        path = self._pending_path
        self._pending_path = None
        old = self.document
        self.document = new_doc
        self._last_command = ""
        self.canvas.set_document(new_doc)
        self.layer_panel.reload()
        self.props.reload()
        self.cmdline.append(f"已打开 {path.name if path else '新图纸'}")

        # 瓦片构建在这里完成：主线程、带进度、不冻结（分帧在 pipeline 内部）。
        # 注意 `TileGrid.build` 的回调只带一个分数（没有文字），别传两个参数。
        def on_progress(frac: float) -> None:
            self._on_io_progress(float(frac), "构建渲染索引…")

        self.statusBar().showMessage("构建渲染索引…")
        QApplication.processEvents()
        self.canvas.prepare(on_progress)

        if old is not None and old is not new_doc:
            old.close()
        if path is not None:
            self.setWindowTitle(f"{path.name} - {config.APP_NAME}")
        n = len(new_doc.registry)
        self.statusBar().showMessage(
            f"已打开 {path.name if path else ''}（{n:,} 实体）", 5000)
        self.progress.setVisible(False)
        self.progress.setRange(0, 100)
        self._refresh_edit_state()

    def _save(self) -> None:
        if self.document is None:
            return
        if self.document.path is None:
            self._save_as()
            return
        self._do_save(self.document.path)

    def _save_as(self) -> None:
        path, chosen = QFileDialog.getSaveFileName(
            self, "另存为", "drawing.dxf",
            "DXF 图纸 (*.dxf);;DWG 图纸 (*.dwg)")
        if not path:
            return
        dwg_version = self._pick_dwg_version() if Path(path).suffix.lower() == ".dwg" else None
        if Path(path).suffix.lower() == ".dwg" and dwg_version is None:
            return
        self._do_save(Path(path), dwg_version=dwg_version)

    def _pick_dwg_version(self) -> str | None:
        from PySide6.QtWidgets import QInputDialog
        from ..io.dwg import DWG_VERSION, DWG_VERSIONS

        items = list(DWG_VERSIONS)
        cur = getattr(self, "_dwg_version", DWG_VERSION)
        idx = items.index(cur) if cur in items else items.index(DWG_VERSION)
        ver, ok = QInputDialog.getItem(self, "DWG 版本", "保存为 DWG 版本：",
                                       items, idx, False)
        if not ok:
            return None
        self._dwg_version = str(ver)
        return self._dwg_version

    def _do_save(self, path: Path, *, dwg_version: str | None = None) -> None:
        if self._busy() or self.document is None:
            return
        doc = self.document
        task = save_task(doc, path, dwg_version=dwg_version)
        self._begin_io(IoThread(task, self, name=path.name), self._on_save_done)

    def _on_save_done(self, saved) -> None:
        self.setWindowTitle(f"{Path(saved).name} - {config.APP_NAME}")
        self.statusBar().showMessage(f"已保存 {saved}", 4000)

    def _exec_confirm(self, box: QMessageBox) -> int:
        """执行确认框。单独成方法，测试可替换而不碰真实模态框。"""
        return box.exec()

    def _confirm_discard(self, document) -> bool:
        """未保存改动时的关闭确认。单独成方法，便于测试替换。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(config.APP_NAME)
        box.setText("当前图纸有未保存的修改，确定要放弃吗？")
        box.setStandardButtons(QMessageBox.StandardButton.Save
                               | QMessageBox.StandardButton.Discard
                               | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Save)
        result = self._exec_confirm(box)
        if result == QMessageBox.StandardButton.Save:
            # 保存是异步的，这里先尝试同步兜底（close 是最后的机会）。
            try:
                path = document.path
                # `Document.new()` 的 `path` 是临时模板，没有可见文件名。
                # 让用户选路径，否则保存成功却没留下能再打开的文件。
                if path is None or getattr(document, "_new_template", None):
                    path, chosen = QFileDialog.getSaveFileName(
                        self, "另存为", "drawing.dxf",
                        "DXF 图纸 (*.dxf);;DWG 图纸 (*.dwg)")
                    if not path:
                        return False
                    path = Path(path)
                dwg_version = self._pick_dwg_version() if path.suffix.lower() == ".dwg" else None
                if path.suffix.lower() == ".dwg" and dwg_version is None:
                    return False
                document.save(path, dwg_version=dwg_version)
                return True
            except Exception as exc:
                QMessageBox.critical(self, "保存失败", str(exc))
                return False
        return result == QMessageBox.StandardButton.Discard

    def closeEvent(self, event) -> None:
        """关窗口时终止 IO、拦截未保存改动，避免一键丢全部工作。"""
        if self._busy():
            self._io.cancel()
            if not self._io.wait(10_000):
                # 子进程卡死等极端情况：不强杀线程（会崩），但也不再等
                self.statusBar().showMessage("后台任务未能在 10s 内结束")
        doc = self.document
        if doc is not None and doc.modified:
            if not self._confirm_discard(doc):
                event.ignore()
                return
        if doc is not None:
            doc.close()
        event.accept()

    def _about(self) -> None:
        QMessageBox.about(
            self, "关于",
            f"<b>{config.APP_NAME}</b> {config.APP_VERSION}<br>"
            "高性能二维 CAD 绘图软件<br><br>"
            "渲染：QPainter 批量绘制 + LOD<br>"
            "内核：ezdxf<br>"
            "空间索引：packed R-tree")
