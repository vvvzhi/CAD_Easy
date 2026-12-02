"""绘图画布：QWidget + 直接 QPainter 绘制。

不使用 QGraphicsView（见 ARCHITECTURE.md §3.3）：
    场景图每实体一个对象的开销在 5 万实体时就会击穿帧预算。
    这里一次 paintEvent 画完所有批次。

关键分工（很重要）：
    瓦片构建（慢，200k 实体约 1~2s）**不能**在 paintEvent 里做，
    否则第一帧会卡死界面且无法显示进度。
    因此拆成两步：
        prepare(progress)  打开文档后调用一次，构建瓦片
        paintEvent         只做「取可见瓦片 → drawPath」，恒定在毫秒级
"""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (QColor, QFont, QMouseEvent, QPainter,
                            QPainterPath, QPen, QPolygonF, QTransform,
                            QWheelEvent)
from PySide6.QtWidgets import QWidget

from .. import config
from ..command.editor import Editor
from ..command.select import (GRIP_PX, PICK_PX, Selection, grip_hit,
                              grip_points, hit_test, hit_test_box)
from ..interact.snap import SnapEngine
from ..render.backend import FrameStats
from ..render.camera import Camera
from ..render.painter_backend import PainterBackend
from ..render.pipeline import RenderPipeline


#: 超过这个数量就退化为包围盒高亮（逐条描边光栅化太重）
_SEL_DETAIL_LIMIT = 300


class Canvas(QWidget):
    """CAD 画布。

    职责：持有相机、翻译输入事件、驱动渲染管线。
    """

    camera_changed = Signal()
    cursor_moved = Signal(float, float)
    stats_updated = Signal(object)
    #: 瓦片构建进度（0.0–1.0）
    prepare_progress = Signal(float)
    #: 选择集变化（数量）
    selection_changed = Signal(int)
    #: 给状态栏的提示文字
    message = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumSize(320, 240)

        self.camera = Camera(cx=0.0, cy=0.0, scale=1.0)
        self.pipeline = RenderPipeline()
        self.backend = PainterBackend()
        self.document = None

        self._panning = False
        self._last_pos = QPointF()
        self.show_grid = True
        self.show_stats = True
        self._last_stats = FrameStats()

        # ---------------- 编辑状态（G3） ----------------
        #: 当前文档的编辑器；文档切换时重建
        self.editor: Editor | None = None
        #: 选择集（按句柄）
        self.selection = Selection()
        #: 当前激活的绘图工具："" | "line" | "circle" | "arc" | "polyline"
        self.tool = ""
        #: 绘图过程中的已确定点（世界坐标）
        self._tool_pts: list[tuple[float, float]] = []
        #: 框选起点（屏幕坐标）；None 表示没在框选
        self._rubber: QPointF | None = None
        #: 正在拖的夹点：(handle, grip_index)
        self._grip: tuple[str, int] | None = None
        #: 光标当前世界坐标（原始，未捕捉）
        self._cursor: tuple[float, float] = (0.0, 0.0)
        #: 光标当前世界坐标（已捕捉，绘制预览用）
        self._cursor_snapped: tuple[float, float] = (0.0, 0.0)

        #: 插入块：选定的块名与默认变换（见 `set_insert_block`）。
        #: 必须在 `__init__` 里给初值：`_tool_click` 的 insert 分支与
        #: `_draw_preview` 每帧都会读它们，缺一个就 AttributeError。
        self._insert_block = ""
        self._insert_scale = 1.0
        self._insert_rot = 0.0
        self._insert_box_cache = None
        #: 填充工具选用的图案（空串 = 实心，见 `set_hatch_pattern`）。
        self._hatch_pattern = ""
        self._hatch_scale = 1.0
        self._hatch_angle = 0.0

        #: 异步 IO（打开/保存/导出）期间的输入锁。由 MainWindow 统一
        #: 置位；只拦「会改文档」的输入（落点/删除/夹点/双击编辑），
        #: 平移与缩放仍可用 —— 读文件时不该让画面僵死。
        self.io_locked = False

        # ---------------- 捕捉（M3） ----------------
        #: 捕捉引擎。无状态，跨文档复用；`types` 决定启用哪些模式
        self.snap = SnapEngine()
        #: 是否启用捕捉（F3 切换，与 AutoCAD 一致）
        self.snap_enabled = True
        #: 最近一次捕捉结果（None = 光标附近没有可捕的点）
        self._snap_hit = None
        #: 捕捉标记的画笔（画在屏幕坐标里，与缩放无关）
        self._snap_pen = QPen(QColor(*config.SNAP_COLOR))
        self._snap_pen.setCosmetic(True)
        self._snap_pen.setWidthF(1.6)

        #: 选择高亮的几何缓存（path, 包围盒列表）与对应的句柄元组
        self._sel_cache = (QPainterPath(), [])
        self._sel_cache_key = ()
        #: 大选择集的包围盒矩形列表（世界坐标）
        self._sel_box_rects: list[QRectF] = []
        self._sel_box_key = ()
        #: 夹点世界坐标缓存（(句柄, 序号, x, y) 列表）
        self._grip_pts: list = []
        self._grip_cache_key = ()
        self._grip_cache_geom = -1
        #: 正在拖动的夹点预览位置（None = 没有拖动）
        self._grip_preview = None

        self._sel_pen = QPen(QColor(*config.SELECT_COLOR))
        self._sel_pen.setCosmetic(True)
        self._sel_pen.setWidthF(1.4)
        self._grip_pen = QPen(QColor(*config.GRIP_COLOR))
        self._grip_pen.setCosmetic(True)
        self._grip_pen.setWidthF(1.2)
        self._preview_pen = QPen(QColor(*config.PREVIEW_COLOR))
        self._preview_pen.setCosmetic(True)
        self._preview_pen.setWidthF(1.2)
        self._preview_pen.setStyle(Qt.PenStyle.DashLine)

        self._grid_pen = QPen(QColor(*config.GRID_COLOR))
        self._grid_pen.setCosmetic(True)
        self._grid_pen.setWidthF(1.0)
        self._axis_x_pen = QPen(QColor(*config.AXIS_X_COLOR))
        self._axis_x_pen.setCosmetic(True)
        self._axis_x_pen.setWidthF(1.2)
        self._axis_y_pen = QPen(QColor(*config.AXIS_Y_COLOR))
        self._axis_y_pen.setCosmetic(True)
        self._axis_y_pen.setWidthF(1.2)

    # ------------------------------------------------------------ 文档

    def set_document(self, doc) -> None:
        """切换文档。只做轻量工作，瓦片构建交给 prepare()。"""
        self.document = doc
        self.pipeline.invalidate()
        # 编辑器绑定到文档：撤销栈是文档的属性，不能跨文档共享。
        # 没有快速路径数据的文档（ezdxf 新建、回退加载）不支持列式编辑，
        # 此时 `editor` 为 None —— 界面必须照常能看能缩放，只是不能改。
        # 早先直接构造 EditTable 会抛 EditError，把「打开一个新建文档」
        # 变成崩溃。
        self.editor = None
        if doc is not None:
            try:
                self.editor = Editor(doc, self)
            except Exception:
                self.editor = None
        self.selection.clear()
        # 切文档必须清掉正在进行的工具：否则上一个文档没画完的
        # 「直线第二点」会被当成新文档的起点，画出一根凭空的线。
        self.tool = ""
        self._tool_pts.clear()
        self._rubber = None
        self._grip = None
        self._snap_hit = None
        # 选定的块名是**上一个文档的**块表里的名字，新文档未必有。
        # 留着它会让「插入」工具在新图纸上点下去只得到「图纸里没有块」，
        # 或者更糟：恰好同名但内容不同。切文档时一并清掉。
        self._insert_block = ""
        self._insert_box_cache = None
        self.selection_changed.emit(0)
        if doc is not None:
            # ═══ 预热类型码缓存 ═══
            # `_fast_kinds` 对每种类型做一次 200k 元素全数组比较，实测
            # 47–160ms。它必须在这里付掉：否则代价会落在「打开图纸后
            # 第一次移动鼠标」那一帧上，用户看到的是界面卡一下。
            # 捕捉每帧都要 kinds，所以这是必付成本，只能提前付。
            try:
                self._kinds_cache()
            except Exception:
                pass
            self.zoom_extents()
        self.update()

    def prepare(self, progress=None) -> float:
        """构建瓦片（打开文档后调用一次）。返回耗时毫秒。

        必须先调用本方法再进入事件循环，否则首帧会在 paintEvent 里
        同步构建，界面看起来像卡死。
        """
        if self.document is None:
            return 0.0
        t0 = time.perf_counter()
        self.pipeline.ensure_built(self.document, progress)
        ms = (time.perf_counter() - t0) * 1000
        self.update()
        return ms

    def zoom_extents(self) -> None:
        if self.document is None:
            return
        xmin, ymin, xmax, ymax = self.document.bounds()
        if xmax <= xmin:
            xmax = xmin + 1.0
        if ymax <= ymin:
            ymax = ymin + 1.0
        self.camera.fit(xmin, ymin, xmax, ymax, self.width(), self.height())
        self.camera_changed.emit()
        self.update()

    def refresh(self) -> None:
        """文档几何变更后刷新（重建瓦片并重绘）。"""
        self.pipeline.invalidate()
        self.prepare()
        self.update()

    # ------------------------------------------------------------ 绘制

    def paintEvent(self, event) -> None:
        vw, vh = self.width(), self.height()
        p = QPainter(self)
        p.fillRect(0, 0, vw, vh, QColor(*config.BG_COLOR))

        stats = FrameStats()
        if self.document is not None:
            t0 = time.perf_counter()
            stats = self.pipeline.render(p, self.document, self.camera, vw, vh)
            stats.paint_ms = (time.perf_counter() - t0) * 1000

        self._draw_overlay(p, vw, vh)

        if self.show_grid:
            self._draw_grid(p, vw, vh)

        self._draw_ucs(p, vh)

        if self.show_stats:
            self._draw_stats(p, stats)

        p.end()
        self._last_stats = stats
        self.stats_updated.emit(stats)

    def _draw_grid(self, p: QPainter, vw: int, vh: int) -> None:
        """自适应栅格：步长取 1/2/5×10^n，保证屏幕间距 24px 以上。"""
        step = _nice_step(24.0 / self.camera.scale)
        if step <= 0:
            return
        xmin, ymin, xmax, ymax = self.camera.visible_rect(vw, vh)
        if (xmax - xmin) / step > 800:
            return

        p.save()
        p.setTransform(self.camera.qtransform(vw, vh))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setPen(self._grid_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        x = _floor_to(xmin, step)
        while x <= xmax:
            p.drawLine(QPointF(x, ymin), QPointF(x, ymax))
            x += step
        y = _floor_to(ymin, step)
        while y <= ymax:
            p.drawLine(QPointF(xmin, y), QPointF(xmax, y))
            y += step

        if ymin <= 0.0 <= ymax:
            p.setPen(self._axis_x_pen)
            p.drawLine(QPointF(xmin, 0.0), QPointF(xmax, 0.0))
        if xmin <= 0.0 <= xmax:
            p.setPen(self._axis_y_pen)
            p.drawLine(QPointF(0.0, ymin), QPointF(0.0, ymax))
        p.restore()

    def _draw_ucs(self, p: QPainter, vh: int) -> None:
        """左下角 UCS 坐标图标。"""
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        ox, oy = 44, vh - 44
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(*config.AXIS_X_COLOR), 1.6))
        p.drawLine(ox, oy, ox + 28, oy)
        p.setPen(QPen(QColor(*config.AXIS_Y_COLOR), 1.6))
        p.drawLine(ox, oy, ox, oy - 28)
        p.setFont(QFont("Segoe UI", 7))
        p.setPen(QColor(200, 200, 200))
        p.drawText(ox + 30, oy + 4, "X")
        p.drawText(ox - 4, oy - 32, "Y")
        p.restore()

    def _draw_stats(self, p: QPainter, stats: FrameStats) -> None:
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.setFont(QFont("Consolas", 8))
        p.setPen(QColor(150, 200, 150))

        lines = []
        if self.document is not None:
            lines.append(stats.summary())
            g = self.pipeline.grid
            lines.append(f"瓦片 {len(g)}  边长 {g.tile_size:.4g}  "
                         f"构建 {g.build_ms:.0f}ms  可见 {self.pipeline.last_keys}"
                         f"  桶 {self.pipeline.last_level}")
            lines.append(f"光栅 {self.pipeline.rasters.count} 块  "
                         f"{self.pipeline.rasters.nbytes / 1e6:.1f}MB  "
                         f"命中 {self.pipeline.last_raster_hits}/"
                         f"{self.pipeline.last_drawn}")
        lines.append(f"缩放 {self.camera.scale:.4g} px/u   "
                     f"中心 ({self.camera.cx:.2f}, {self.camera.cy:.2f})")

        y = self.height() - 8 - len(lines) * 14
        for line in lines:
            p.drawText(10, y, line)
            y += 14
        p.restore()

    # ------------------------------------------------------------ 交互

    def pick_tolerance(self) -> float:
        """拾取容差（世界单位）。

        固定世界容差在放大后会「点不中」、缩小后会「选一片」，因为
        用户的心理模型是「光标周围几个像素」。因此必须按缩放换算。
        """
        s = self.camera.scale
        return (PICK_PX / s) if s > 0 else 1.0

    def grip_tolerance(self) -> float:
        s = self.camera.scale
        return (GRIP_PX / s) if s > 0 else 1.0

    # ------------------------------------------------------------ 捕捉

    def snap_tolerance_px(self) -> float:
        return config.SNAP_PIXEL_RADIUS

    def grid_step_world(self) -> float:
        """当前栅格步长（世界单位）；`show_grid` 关闭时返回 0。

        直接复用 `_draw_grid` 的 `_nice_step(24/scale)`：屏幕上看得见的
        栅格点与被捕捉到的栅格点必须是同一套坐标，否则用户会觉得
        「吸到了看不见的地方」。
        """
        if not self.show_grid:
            return 0.0
        sc = self.camera.scale
        if sc <= 0.0:
            return 0.0
        return _nice_step(24.0 / sc)

    def snap_at(self, sx: float, sy: float) -> tuple[float, float]:
        """屏幕坐标 → 考虑捕捉后的世界坐标。

        这是**唯一的**取点入口：所有绘图点击、夹点拖动都必须经过它，
        否则会出现「预览停在捕捉点上、落点却差几像素」的割裂现象。
        """
        vw, vh = self.width(), self.height()
        wx, wy = self.camera.screen_to_world(sx, sy, vw, vh)
        if not self.snap_enabled or self.document is None:
            self._snap_hit = None
            return wx, wy

        base = self._tool_pts[-1] if self._tool_pts else None
        hit = self.snap.query(
            self.document, wx, wy,
            tol_px=self.snap_tolerance_px(),
            scale=self.camera.scale,
            base=base,
            grid_step=self.grid_step_world(),
            kinds=self._kinds_cache(),
        )
        self._snap_hit = hit
        if hit is None:
            return wx, wy
        return hit.x, hit.y

    def snap_reset(self) -> None:
        """光标离开画布 / 工具结束时清掉捕捉标记。"""
        if self._snap_hit is not None:
            self._snap_hit = None
            self.update()

    def set_snap_enabled(self, on: bool) -> None:
        self.snap_enabled = bool(on)
        if not self.snap_enabled:
            self._snap_hit = None
        self.message.emit(f"对象捕捉{'开' if self.snap_enabled else '关'}")
        self.update()

    def set_tool(self, tool: str) -> None:
        """激活绘图工具（"" = 退出绘图，回到选择模式）。"""
        self.tool = tool
        self._tool_pts.clear()
        self._grip = None
        self.setCursor(Qt.CursorShape.CrossCursor if tool
                       else Qt.CursorShape.ArrowCursor)
        hint = _TOOL_HINT.get(tool, "")
        if tool == "insert" and not getattr(self, "_insert_block", ""):
            self.tool = ""
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.message.emit("插入块：请先在「插入」菜单里选择要插入的块")
        elif tool in ("move", "copy", "rotate", "scale",
                      "mirror", "offset") and not self.selection:
            # 没有选择时进入变换工具只会让用户点两个点却什么也没发生。
            # 直接提示并留在选择模式，比「默默接受点击然后什么都不做」
            # 友好得多。
            self.tool = ""
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.message.emit(f"{_XFORM_LABEL[tool]}：请先选择要"
                              f"{_XFORM_LABEL[tool]}的实体")
        else:
            self.message.emit(hint)
        self.update()

    def set_hatch_pattern(self, name: str = "", *, scale: float = 1.0,
                          angle: float = 0.0) -> None:
        """选定填充图案并进入填充工具。

        `name=""` 表示实心填充；其余为 `kernel.hatch_patterns` 中的图案名。
        由「填充图案」菜单调用，选定后点击若干顶点、右键完成。
        """
        self._hatch_pattern = str(name or "").strip().upper()
        self._hatch_scale = float(scale) if scale > 0 else 1.0
        self._hatch_angle = float(angle)
        self.set_tool("hatch")
        if self.tool == "hatch":
            label = "实心填充" if not self._hatch_pattern else \
                f"图案填充 {self._hatch_pattern}"
            self.message.emit(f"{label}：依次点边界顶点，右键完成"
                              f"（比例 {self._hatch_scale:g}，"
                              f"角度 {self._hatch_angle:g}°）")

    def set_insert_block(self, name: str, *, scale: float = 1.0,
                         rotation: float = 0.0) -> None:
        """选定要插入的块，并进入插入工具。

        由「插入」菜单调用：菜单里列出全部可用块，选中后直接进入
        点放置状态 —— 用户点一次菜单、点一次位置就完成，不需要中间
        对话框。
        """
        self._insert_block = str(name or "")
        self._insert_scale = float(scale) if scale > 0 else 1.0
        self._insert_rot = float(rotation)
        self._insert_box_cache = None
        if not self._insert_block:
            self.message.emit("插入块：没有选定块")
            return
        self.set_tool("insert")
        if self.tool == "insert":
            self.message.emit(f"插入块 {self._insert_block}：点击放置位置"
                              f"（比例 {self._insert_scale:g}，"
                              f"旋转 {self._insert_rot:g}°）")

    def cancel_tool(self) -> None:
        """Esc：取消当前工具/框选/绘图点。"""
        if self._rubber is not None:
            self._rubber = None
        elif self._tool_pts:
            self._tool_pts.clear()
        elif self.tool:
            self.set_tool("")
        elif self.selection:
            self.selection.clear()
            self.selection_changed.emit(0)
        self.update()

    # ---- 撤销 / 重做（菜单与快捷键共用） ----

    def undo(self) -> str:
        if self.editor is None:
            return "没有可撤销的操作"
        msg = self.editor.undo()
        self._after_edit()
        return msg

    def redo(self) -> str:
        if self.editor is None:
            return "没有可重做的操作"
        msg = self.editor.redo()
        self._after_edit()
        return msg

    def delete_selection(self) -> str:
        if self.editor is None or not self.selection:
            return "未选中实体"
        msg = self.editor.delete(list(self.selection.handles))
        self.selection.clear()
        self.selection_changed.emit(0)
        self._after_edit()
        return msg

    def move_selection(self, dx: float, dy: float) -> str:
        if self.editor is None or not self.selection:
            return "未选中实体"
        msg = self.editor.move(list(self.selection.handles), dx, dy)
        self._after_edit()
        return msg

    def _after_edit(self) -> None:
        """编辑后统一收尾：选中项可能已消失，清理并重绘。"""
        self.invalidate_kinds()
        self.invalidate_selection_cache()
        if self.editor is not None and self.selection.handles:
            n = len(self.editor.table.F)
            keep = []
            for h in self.selection.handles:
                try:
                    if 0 <= self.editor.table.row_of(h) < n:
                        keep.append(h)
                except Exception:
                    continue
            self.selection.handles = keep
        self.selection_changed.emit(len(self.selection))
        self.update()

    # ---- 鼠标 ----

    def mousePressEvent(self, e: QMouseEvent) -> None:
        # IO 锁：禁止落点/选择/夹点开始；中键平移仍放行。
        if self.io_locked:
            if (e.button() == Qt.MouseButton.MiddleButton or
                    (e.button() == Qt.MouseButton.LeftButton and
                     bool(e.modifiers() & Qt.KeyboardModifier.ShiftModifier))):
                self._panning = True
                self._last_pos = e.position()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                e.accept()
                return
            e.accept()
            return
        if e.button() == Qt.MouseButton.MiddleButton or \
           (e.button() == Qt.MouseButton.LeftButton and
                bool(e.modifiers() & Qt.KeyboardModifier.ShiftModifier)):
            self._panning = True
            self._last_pos = e.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            e.accept()
            return

        if e.button() == Qt.MouseButton.RightButton:
            # 右键 = 结束当前操作（与 AutoCAD 一致）
            if self.tool:
                self._finish_tool()
            else:
                self.cancel_tool()
            e.accept()
            return

        if e.button() != Qt.MouseButton.LeftButton or self.document is None:
            super().mousePressEvent(e)
            return

        pos = e.position()
        wx, wy = self.camera.screen_to_world(pos.x(), pos.y(),
                                            self.width(), self.height())

        # 绘图工具的落点必须用捕捉后的坐标；点选/框选用原始坐标
        # （捕捉是为了「画到精确位置」，选择是为了「点到哪个就是哪个」）。
        if self.tool:
            cx_, cy_ = self.snap_at(pos.x(), pos.y())
            self._tool_click(cx_, cy_)
            e.accept()
            return

        # 1) 夹点优先：夹点比实体更「精确」，用户点的就是它
        if self.selection:
            hit = grip_hit(self.document, self.selection.handles, wx, wy,
                           self.grip_tolerance())
            if hit is not None:
                self._grip = hit
                self._grip_preview = None
                self.message.emit("拖动夹点修改几何")
                e.accept()
                return

        # 2) 点选实体
        hits = hit_test(self.document, wx, wy, self.pick_tolerance())
        additive = bool(e.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                         | Qt.KeyboardModifier.ShiftModifier))
        if hits:
            if additive:
                self.selection.toggle(hits[:1])
            else:
                self.selection.set(hits[:1])
            self.selection_changed.emit(len(self.selection))
            self.update()
            e.accept()
            return

        # 3) 空白处按下：准备框选
        if not additive:
            self.selection.clear()
            self.selection_changed.emit(0)
        self._rubber = pos
        self._rubber_origin = pos
        self.update()
        e.accept()

    def mouseMoveEvent(self, e: QMouseEvent) -> None:
        pos = e.position()
        if self._panning:
            self.camera.pan_pixels(pos.x() - self._last_pos.x(),
                                   pos.y() - self._last_pos.y())
            self._last_pos = pos
            self.update()
            e.accept()
            return

        wx, wy = self.camera.screen_to_world(pos.x(), pos.y(),
                                            self.width(), self.height())
        self._cursor = (wx, wy)

        # 鼠标移动就重算捕捉：这是 P5 的全部战场。实测 200k 图纸
        # 全图缩放最差 1.9ms，中等/放大都低于 0.4ms。
        swx, swy = self.snap_at(pos.x(), pos.y())
        self._cursor_snapped = (swx, swy)
        self.cursor_moved.emit(swx, swy)

        if self._grip is not None and self.editor is not None:
            # 拖动夹点：只在松开时提交。每移动一次都建撤销步会让
            # 一次拖动灌满撤销栈，用户按 10 次 Ctrl+Z 还在原地。
            self._grip_preview = self._cursor_snapped
            self.update()
            e.accept()
            return

        if self._rubber is not None:
            self.update()
            e.accept()
            return

        if self.tool and self._tool_pts:
            self.update()
            e.accept()
            return

        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e: QMouseEvent) -> None:
        if self.io_locked and not self._panning:
            # IO 期间不可能有合法的框选/夹点拖动，直接吞掉抬起事件，
            # 防止锁之前残留的 _grip/_rubber 在锁后提交编辑。
            self._grip = None
            self._rubber = None
            self._grip_preview = None
            e.accept()
            return
        if self._panning:
            self._panning = False
            self.setCursor(Qt.CursorShape.CrossCursor if self.tool
                           else Qt.CursorShape.ArrowCursor)
            e.accept()
            return

        if e.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(e)
            return

        pos = e.position()
        wx, wy = self.camera.screen_to_world(pos.x(), pos.y(),
                                            self.width(), self.height())

        # 夹点拖动结束 → 提交一次编辑
        if self._grip is not None:
            handle, gi = self._grip
            self._grip = None
            self._grip_preview = None
            # 松手位置同样要捕捉：夹点拖到端点应精确落在端点上
            gx, gy = self.snap_at(pos.x(), pos.y())
            if self.editor is not None:
                try:
                    msg = self.editor.set_grip(handle, gi, gx, gy)
                    self.message.emit(msg)
                except Exception as ex:
                    self.message.emit(f"夹点编辑失败：{ex}")
            self._after_edit()
            e.accept()
            return

        # 框选结束
        if self._rubber is not None:
            origin = self._rubber_origin
            self._rubber = None
            dxp = abs(pos.x() - origin.x())
            dyp = abs(pos.y() - origin.y())
            if dxp < 3 and dyp < 3:
                # 只是点了一下空白 → 已清空选择，不动
                self.update()
                e.accept()
                return
            x0, y0 = self.camera.screen_to_world(origin.x(), origin.y(),
                                                 self.width(), self.height())
            # 从左上往右下拖 = 窗选（完全包含）；反向 = 交叉选
            crossing = pos.x() < origin.x()
            hits = hit_test_box(self.document, x0, y0, wx, wy,
                                crossing=crossing)
            if e.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.selection.add(hits)
            else:
                self.selection.set(hits)
            self.selection_changed.emit(len(self.selection))
            self.message.emit(
                f"{'交叉选' if crossing else '窗选'} {len(hits)} 个实体")
            self.update()
            e.accept()
            return

        super().mouseReleaseEvent(e)

    def leaveEvent(self, e) -> None:
        self.snap_reset()
        super().leaveEvent(e)

    def wheelEvent(self, e: QWheelEvent) -> None:
        delta = e.angleDelta().y()
        if delta == 0:
            return
        pos = e.position()
        self.camera.zoom_at(1.0015 ** delta, pos.x(), pos.y(),
                            self.width(), self.height())
        self.update()
        e.accept()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.update()

    def keyPressEvent(self, e) -> None:
        if self.io_locked and e.key() in (Qt.Key.Key_Delete,
                                          Qt.Key.Key_Backspace):
            # Delete/Backspace 是唯一会从画布直接提交编辑的按键；
            # Esc/F/G/F3/F12 只改视图/工具状态，锁期间仍可用。
            e.accept()
            return
        k = e.key()
        if k == Qt.Key.Key_Escape:
            self.cancel_tool()
        elif k == Qt.Key.Key_F:
            self.zoom_extents()
        elif k == Qt.Key.Key_G:
            self.show_grid = not self.show_grid
            self.update()
        elif k == Qt.Key.Key_F3:
            self.set_snap_enabled(not self.snap_enabled)
        elif k == Qt.Key.Key_F12:
            self.show_stats = not self.show_stats
            self.update()
        elif k == Qt.Key.Key_Delete:
            self.message.emit(self.delete_selection())
        else:
            super().keyPressEvent(e)

    def mouseDoubleClickEvent(self, e: QMouseEvent) -> None:
        """双击 TEXT / DIMENSION → 直接改文字。

        ═══ 为什么入口放在双击 ═══
        文字内容和几何的关系是「一对一」的：用户看到哪个数字想改，
        就会去双击它。走菜单（先选中、再找命令）在本项目里行不通——
        标注是复合实体，选中后在 `F.text` 里根本没有内容可改，
        用户会以为软件不支持编辑。双击把「想改的东西」和「改的动作」
        对齐到一起，也顺带解决了「到底该怎么选中标注的子文字」。
        """
        if self.io_locked or self.document is None or self.editor is None:
            super().mouseDoubleClickEvent(e)
            return
        if e.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(e)
            return

        pos = e.position()
        wx, wy = self.camera.screen_to_world(pos.x(), pos.y(),
                                            self.width(), self.height())
        hits = hit_test(self.document, wx, wy, self.pick_tolerance())
        if not hits:
            super().mouseDoubleClickEvent(e)
            return

        tbl = self.editor.table
        for h in hits:
            try:
                r = tbl.row_of(h)
                ty = tbl.type_of(r)
            except Exception:
                continue
            if ty in ("TEXT", "MTEXT", "ATTRIB"):
                self._edit_text_dialog(h, ty, self._row_text(r))
                e.accept()
                return
            if ty == "DIMENSION":
                self._edit_text_dialog(h, ty, self._row_dim_text(r))
                e.accept()
                return
        super().mouseDoubleClickEvent(e)

    def _row_text(self, r: int) -> str:
        F = self.editor.table.F
        if F.text is None or r >= len(F.text):
            return ""
        v = F.text[r]
        if isinstance(v, (bytes, bytearray)):
            return bytes(v).decode("utf-8", "replace")
        return str(v)

    def _row_dim_text(self, r: int) -> str:
        """标注当前的尺寸文字（取 SUB_TXT 里那一条）。"""
        F = self.editor.table.F
        S = getattr(F, "sub", None)
        if S is None or S.txt is None:
            return ""
        from ..render.fast_sub import SUB_TXT

        a, b = S.spans(r)
        for i in range(a, b):
            if int(S.kind[i]) == SUB_TXT and S.txt[i]:
                return str(S.txt[i])
        return ""

    def _edit_text_dialog(self, handle: str, ty: str, cur: str) -> None:
        """弹一个单行输入框改文字；标注允许填 `<>` 回到测量值。"""
        from PySide6.QtWidgets import QInputDialog

        label = ("尺寸文字（填 <> 用测量值）" if ty == "DIMENSION"
                 else "文字内容")
        txt, ok = QInputDialog.getText(self, label, label, text=cur)
        if not ok:
            return
        txt = str(txt)
        if not txt:
            self.message.emit("文字内容不能为空")
            return
        try:
            if ty == "DIMENSION":
                msg = self.set_dim_text(handle, txt)
            else:
                msg = self.set_text(handle, txt)
        except Exception as ex:
            self.message.emit(f"编辑文字失败：{ex}")
            return
        self.message.emit(msg)
        self._after_edit()

    def set_text(self, handle: str, text: str) -> str:
        if self.editor is None:
            return "无法编辑"
        msg = self.editor.set_text(handle, text)
        self._after_edit()
        return msg

    def set_dim_text(self, handle: str, text: str) -> str:
        if self.editor is None:
            return "无法编辑"
        msg = self.editor.set_dim_text(handle, text)
        self._after_edit()
        return msg

    # ---- 绘图工具 ----

    def _tool_click(self, wx: float, wy: float) -> None:
        """一次点击：推进绘图状态机。"""
        t = self.tool
        if self.editor is None:
            return
        self._tool_pts.append((wx, wy))

        if t == "line":
            if len(self._tool_pts) >= 2:
                p0, p1 = self._tool_pts[-2], self._tool_pts[-1]
                self._commit_draw(lambda: self.editor.draw_line(p0, p1), "直线")
                # 连续画线：以上一点为新起点（CAD 习惯）
                self._tool_pts = [p1]
        elif t == "circle":
            if len(self._tool_pts) >= 2:
                c = self._tool_pts[-2]
                p = self._tool_pts[-1]
                r = math.hypot(p[0] - c[0], p[1] - c[1])
                self._commit_draw(lambda: self.editor.draw_circle(c, r), "圆")
                self._tool_pts.clear()
        elif t == "arc":
            if len(self._tool_pts) >= 3:
                c, p0, p1 = self._tool_pts[-3:]
                r = math.hypot(p0[0] - c[0], p0[1] - c[1])
                a0 = math.degrees(math.atan2(p0[1] - c[1], p0[0] - c[0]))
                a1 = math.degrees(math.atan2(p1[1] - c[1], p1[0] - c[0]))
                if r > 1e-9:
                    self._commit_draw(
                        lambda: self.editor.draw_arc(c, r, a0, a1), "圆弧")
                self._tool_pts.clear()
        elif t in ("polyline", "hatch"):
            # 多边形/填充：每次点击加一个顶点，右键结束
            pass
        elif t in _DIM_TOOLS:
            # 标注按「点够就出」的定长状态机走：不用右键收尾，
            # 因为每种标注需要的点数固定（见 _DIM_TOOLS）。
            # 定长比「右键结束」好：用户点到第 N 个点就应该看到结果，
            # 多一次右键只是多一次犯错机会。
            need = _DIM_TOOLS[t]
            if len(self._tool_pts) >= need:
                pts = self._tool_pts[-need:]
                try:
                    params = _dim_params(t, pts)
                except ValueError as ex:
                    self.message.emit(f"{_DIM_LABEL[t]}无法生成：{ex}")
                    self._tool_pts.clear()
                    self.update()
                    return
                self._commit_draw(
                    lambda: self.editor.draw_dimension(t.upper(), params),
                    _DIM_LABEL[t])
                self._tool_pts.clear()
        elif t in _XFORM_TOOLS:
            need = _XFORM_TOOLS[t]
            if len(self._tool_pts) >= need:
                pts = self._tool_pts[-need:]
                self._tool_pts.clear()
                self._commit_xform(t, pts)
        elif t == "insert":
            # 每次点击都放一个块，状态机不累积点 —— 插入同一块常常要
            # 连放好几个（门窗、螺栓），每放一个就退出工具会让人重选十次。
            name = getattr(self, "_insert_block", "")
            if name:
                p = (wx, wy)
                self._commit_draw(
                    lambda: self.editor.draw_insert(
                        name, p,
                        scale=float(self._insert_scale),
                        rotation=float(self._insert_rot)),
                    "插入块")
                self._tool_pts.clear()
        self.update()

    def _commit_xform(self, tool: str, pts: list) -> None:
        """点够了 → 调对应的编辑命令。"""
        if self.editor is None:
            return
        if not self.selection:
            self.message.emit(f"{_XFORM_LABEL[tool]}：先选中实体")
            return
        hs = list(self.selection.handles)
        try:
            if tool in ("move", "copy"):
                bx, by = pts[0]
                tx, ty = pts[1]
                dx, dy = tx - bx, ty - by
                if abs(dx) < 1e-12 and abs(dy) < 1e-12:
                    self.message.emit(f"{_XFORM_LABEL[tool]}：位移为 0，已取消")
                    return
                msg = (self.editor.move(hs, dx, dy) if tool == "move"
                       else self.editor.copy(hs, dx, dy))
            elif tool == "rotate":
                cx, cy = pts[0]
                dx, dy = pts[1][0] - cx, pts[1][1] - cy
                # 从 +X 轴量起的方位角就是旋转角：点正上方 = 逆时针 90°。
                ang = math.degrees(math.atan2(dy, dx))
                if abs(ang) < 1e-12:
                    self.message.emit("旋转：角度为 0，已取消")
                    return
                msg = self.editor.rotate(hs, cx, cy, ang)
            elif tool == "scale":
                bx, by = pts[0]
                r0 = math.hypot(pts[1][0] - bx, pts[1][1] - by)
                r1 = math.hypot(pts[2][0] - bx, pts[2][1] - by)
                if not (r0 > 1e-12):
                    self.message.emit("缩放：参考点与基点重合，已取消")
                    return
                k = r1 / r0
                if not (k > 1e-12):
                    self.message.emit("缩放：比例必须大于 0")
                    return
                msg = self.editor.scale(hs, bx, by, k)
            elif tool == "mirror":
                ax, ay = pts[0]
                bx, by = pts[1]
                if math.hypot(bx - ax, by - ay) < 1e-12:
                    self.message.emit("镜像：轴上两点重合，已取消")
                    return
                msg = self.editor.mirror(hs, ax, ay, bx, by)
            elif tool == "offset":
                # 与 CAD 习惯一致：点「偏移的起点」（实体上）→「目标点」，
                # 距离 = 两点间距，正负由第一个选中实体的走向决定：
                # 目标点在实体方向左侧为正、右侧为负。
                bx, by = pts[0]
                tx, ty = pts[1]
                d = math.hypot(tx - bx, ty - by)
                if d < 1e-12:
                    self.message.emit("偏移：距离为零，已取消")
                    return
                sign = 1.0
                try:
                    r = self.editor.table.row_of(hs[0])
                    F = self.editor.table.F
                    dx, dy = float(F.p1x[r]) - float(F.p0x[r]), \
                             float(F.p1y[r]) - float(F.p0y[r])
                    if dx * (ty - by) - dy * (tx - bx) < 0:
                        sign = -1.0
                except Exception:
                    pass
                msg = self.editor.offset(hs, sign * d)
            elif tool == "trim":
                # 点 1/2 点实体（命中测试），点 3 指定保留侧
                h0 = hit_test(self.document, pts[0][0], pts[0][1],
                              self.pick_tolerance())
                h1 = hit_test(self.document, pts[1][0], pts[1][1],
                              self.pick_tolerance())
                if not h0 or not h1:
                    self.message.emit("修剪：前两点必须点在实体上")
                    return
                msg = self.editor.trim([h0[0].handle], [h1[0].handle],
                                       pts[2][0], pts[2][1])
        except Exception as ex:                      # noqa: BLE001
            self.message.emit(f"{_XFORM_LABEL[tool]}失败：{ex}")
            return
        self.message.emit(msg)
        self._after_edit()

    def _finish_tool(self) -> None:
        """右键结束当前工具（多段线的收尾也走这里）。"""
        if self.tool == "polyline" and len(self._tool_pts) >= 2:
            pts = list(self._tool_pts)
            self._commit_draw(
                lambda: self.editor.draw_polyline(pts, False), "多段线")
        elif self.tool == "hatch" and len(self._tool_pts) >= 3:
            pts = list(self._tool_pts)
            self._commit_draw(
                lambda: self.editor.draw_hatch(
                    pts, solid=not self._hatch_pattern,
                    pattern=self._hatch_pattern,
                    scale=self._hatch_scale, angle=self._hatch_angle),
                "填充")
        self._tool_pts.clear()
        if self.tool:
            self.set_tool("")
        self.snap_reset()
        self.update()

    def _commit_draw(self, fn, label: str) -> None:
        """执行一次绘制并把结果反馈到界面。"""
        if self.editor is None:
            return
        try:
            msg = fn()
            self.message.emit(msg)
        except Exception as ex:
            self.message.emit(f"{label}失败：{ex}")
            return
        self._after_edit()

    # ---- 叠加层（选择高亮 / 夹点 / 预览 / 框选） ----

    def _kinds_cache(self):
        """类型码数组（缓存）。

        `_fast_kinds` 对每种类型都做一次「200k 元素全数组比较」，
        总成本约 50ms。叠加层每帧都要它，必须缓存，否则选中 10 个
        实体就会让帧率从 60 掉到 20。
        """
        F = self.document.fast
        n = F.types.size
        c = getattr(self, "_kinds", None)
        if c is None or self._kinds_n != n:
            from ..render.pipeline import _fast_kinds

            c = _fast_kinds(F.types)
            self._kinds = c
            self._kinds_n = n
        return c

    def invalidate_kinds(self) -> None:
        """实体数变化后调用（追加/撤销追加）。"""
        self._kinds = None
        self._sel_cache_key = None

    def invalidate_selection_cache(self) -> None:
        """几何被改过：缓存的选中高亮与夹点不再有效。"""
        self._sel_cache_key = None
        self._sel_box_key = None
        self._grip_cache_key = ()

    def _draw_overlay(self, p: QPainter, vw: int, vh: int) -> None:
        if self.document is None:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if self.selection:
            self._draw_selection(p, vw, vh)
            self._draw_grips(p, vw, vh)

        if self._rubber is not None:
            self._draw_rubber(p, vw, vh)

        if self.tool and self._tool_pts:
            self._draw_preview(p, vw, vh)

        # 捕捉标记最后画：必须压在预览线之上，否则用户看不见
        self._draw_snap_marker(p, vw, vh)

        p.restore()

    def _draw_selection(self, p: QPainter, vw: int, vh: int) -> None:
        """选中高亮：沿实体自身几何描一遍，而不是画包围盒。

        画包围盒会让斜线看起来「选中了一个大框」，用户无法确认
        到底选中了哪条线。
        """
        from ..render.fast_geom import emit_entity

        F = getattr(self.document, "fast", None)
        if F is None or self.editor is None:
            return
        kinds = self._kinds_cache()
        p.setPen(self._sel_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setTransform(self.camera.qtransform(vw, vh))
        tbl = self.editor.table

        # 高亮 path 按选择集缓存。每帧重新 emit 全部选中实体的几何，
        # 2000 个实测 79–160ms；而选择集在两次重绘之间通常不变，
        # 缓存后只剩一次 drawPath。
        #
        # 但缓存只省「构建」不省「光栅化」：实测 2000 个实体即便命中
        # 缓存仍要 150ms，因为 2000 条带抗锯齿的描边本身就是光栅化负担。
        # 因此超过阈值就退化为「包围盒合并路径」——一次 drawPath 画完，
        # 用户仍能看清选中了哪一片。
        cache_key = tuple(self.selection.handles)
        if len(cache_key) > _SEL_DETAIL_LIMIT:
            self._draw_selection_boxes(p, F, tbl, kinds, cache_key)
            return
        path, boxes = self._sel_cache
        if self._sel_cache_key != cache_key:
            path = QPainterPath()
            boxes = []
            for h in cache_key:
                try:
                    r = tbl.row_of(h)
                except Exception:
                    continue
                k = int(kinds[r]) if r < kinds.size else -1
                if k < 0 or k == 5 or k == 10:
                    # 文字/复合实体没有单条 path：用包围盒示意
                    b = F.aabb[r]
                    boxes.append((float(b[0]), float(b[1]),
                                  float(b[2]), float(b[3])))
                    continue
                try:
                    small = QPainterPath()
                    if emit_entity(small, F, r, k):
                        path.addPath(small)
                except Exception:
                    continue
            self._sel_cache = (path, boxes)
            self._sel_cache_key = cache_key

        if not path.isEmpty():
            p.drawPath(path)
        pen = self._sel_pen
        p.setPen(pen)
        for x0, y0, x1, y1 in boxes:
            p.drawRect(QRectF(x0, y0, x1 - x0, y1 - y0))

    def _draw_selection_boxes(self, p: QPainter, F, tbl, kinds,
                              handles) -> None:
        """大选择集的快速高亮：所有包围盒并成一条 path。"""
        key = tuple(handles)
        if self._sel_box_key != key:
            p.setTransform(self.camera.qtransform(self.width(), self.height()))
            rects = []
            for h in key:
                try:
                    r = tbl.row_of(h)
                except Exception:
                    continue
                b = F.aabb[r]
                rects.append(QRectF(float(b[0]), float(b[1]),
                                    float(b[2]) - float(b[0]),
                                    float(b[3]) - float(b[1])))
            self._sel_box_rects = rects
            self._sel_box_key = key
        # 世界坐标下画，交给变换；`drawRects` 对矩形列表有快路径
        p.setTransform(self.camera.qtransform(self.width(), self.height()))
        p.setBrush(Qt.BrushStyle.NoBrush)
        if self._sel_box_rects:
            p.drawRects(self._sel_box_rects)

    #: 超过这个选中数就不画夹点。几百个夹点在视觉上是一团糊，
    #: 且每个都要一次填充分块——纯属浪费帧预算。
    _GRIP_MAX_ENTITIES = 100

    def _draw_grips(self, p: QPainter, vw: int, vh: int) -> None:
        """夹点：屏幕固定大小的实心小方块。

        ═══ 必须画在**屏幕坐标**里 ═══
        早先在世界坐标里画、边长 = 10/缩放。缩到全图看 200k 图纸时
        缩放很小，边长变成几千个世界单位——一个夹点就铺满整个视口，
        实测光是画夹点要 124ms 且画面全蓝。
        改为把世界坐标换算成屏幕坐标，边长直接用像素，与缩放无关。
        """
        if self.editor is None:
            return
        if len(self.selection.handles) > self._GRIP_MAX_ENTITIES:
            return

        p.setTransform(QTransform())
        p.setPen(self._grip_pen)
        p.setBrush(QColor(*config.GRIP_COLOR))
        half = GRIP_PX

        # ═══ 夹点的**世界坐标**按（选择集 + 几何世代）缓存 ═══
        # `grip_points` 每次都要解类型、查槽位、算圆弧端点，100 个实体
        # 300 个夹点实测 17ms/帧——而夹点在两次重绘之间几乎从不变化
        # （鼠标没按下拖动就不可能变）。缓存后每帧只剩「世界→屏幕」换算。
        key = tuple(self.selection.handles)
        if self._grip_cache_key != key or self._grip_cache_geom != self._geom_token():
            pts = []
            for h in key:
                for gi, gx, gy in grip_points(self.document, h):
                    pts.append((h, gi, gx, gy))
            self._grip_pts = pts
            self._grip_cache_key = key
            self._grip_cache_geom = self._geom_token()

        drag = self._grip
        prev = getattr(self, "_grip_preview", None)
        rects = []
        add = rects.append
        for h, gi, gx, gy in self._grip_pts:
            if drag == (h, gi) and prev is not None:
                gx, gy = prev
            sx, sy = self.camera.world_to_screen(gx, gy, vw, vh)
            add(QRectF(sx - half, sy - half, half * 2, half * 2))
        # `drawRects` 而不是「addRect 进 path 再 drawPath」：实测 300 个
        # 实心小方块 2.86ms → 1.32ms。Qt 对矩形列表有专门快路径，
        # 而 QPainterPath 会退化成通用多边形填充。
        if rects:
            p.drawRects(rects)

    def _geom_token(self) -> int:
        """几何世代：任何编辑后都会变（夹点缓存靠它失效）。"""
        doc = self.document
        return getattr(doc, "revision", 0) if doc is not None else 0

    #: 捕捉标记半边长（像素）。8 略大于捕捉半径 12 的一半，视觉上
    #: 标记恰好框住「能吸到的范围」，不会让用户以为标记本身要精确对准。
    _SNAP_MARK_HALF = 5.0

    def _draw_snap_marker(self, p: QPainter, vw: int, vh: int) -> None:
        """捕捉标记：屏幕固定大小的几何符号 + 类型名。

        ═══ 为什么画在屏幕坐标里 ═══
        与夹点同理：世界坐标里画、边长 = 10/缩放，缩到全图时一个标记
        会铺满半个视口。屏幕坐标下标记恒为 10px，与缩放无关。

        ═══ 为什么不同形状 ═══
        用户不需要读文字就能分辨「吸到的是端点还是圆心」——这是 CAD 的
        通用约定（AutoCAD 的端点方框、中点三角、圆心圆圈）。文字是补充，
        不是主要信息通道。

        ═══ 为什么不能进瓦片缓存 ═══
        瓦片是几何的快照，按 `geom_revision` 失效；捕捉标记每帧都变，
        混进瓦片会让缓存永不命中。它只能画在 `_draw_overlay` 里。
        """
        hit = self._snap_hit
        if hit is None or not self.snap_enabled:
            return
        sx, sy = self.camera.world_to_screen(hit.x, hit.y, vw, vh)
        if not (-40.0 <= sx <= vw + 40.0 and -40.0 <= sy <= vh + 40.0):
            return

        p.save()
        p.setTransform(QTransform())          # 屏幕坐标，与世界变换无关
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(self._snap_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        h = self._SNAP_MARK_HALF
        kind = hit.kind

        if kind == "endpoint":
            p.drawRect(QRectF(sx - h, sy - h, h * 2, h * 2))
        elif kind == "midpoint":
            p.drawPolygon([QPointF(sx, sy - h), QPointF(sx - h, sy + h),
                           QPointF(sx + h, sy + h)])
        elif kind == "center":
            p.drawEllipse(QPointF(sx, sy), h, h)
        elif kind == "quadrant":
            p.drawPolygon([QPointF(sx, sy - h), QPointF(sx + h, sy),
                           QPointF(sx, sy + h), QPointF(sx - h, sy)])
        elif kind == "intersection":
            p.drawLine(QPointF(sx - h, sy - h), QPointF(sx + h, sy + h))
            p.drawLine(QPointF(sx - h, sy + h), QPointF(sx + h, sy - h))
        elif kind == "perpendicular":
            # 直角符号：└
            p.drawLine(QPointF(sx - h, sy - h), QPointF(sx - h, sy + h))
            p.drawLine(QPointF(sx - h, sy + h), QPointF(sx + h, sy + h))
            p.drawLine(QPointF(sx - h, sy), QPointF(sx, sy))
            p.drawLine(QPointF(sx, sy + h), QPointF(sx, sy))
        elif kind == "tangent":
            p.drawEllipse(QPointF(sx, sy), h, h)
            p.drawLine(QPointF(sx - h - 3, sy + h), QPointF(sx + h + 3, sy + h))
        elif kind == "nearest":
            p.drawPolygon([QPointF(sx - h, sy - h), QPointF(sx + h, sy - h),
                           QPointF(sx - h, sy + h), QPointF(sx + h, sy + h)])
        else:                                  # grid 及未知类型
            p.drawLine(QPointF(sx - h, sy), QPointF(sx + h, sy))
            p.drawLine(QPointF(sx, sy - h), QPointF(sx, sy + h))

        # 类型名：标在标记右上，带一点阴影保证在浅色几何上也读得清
        label = hit.label
        p.setFont(_SNAP_FONT)
        tx, ty = sx + h + 4.0, sy - h - 3.0
        p.setPen(QColor(0, 0, 0, 170))
        p.drawText(QPointF(tx + 1.0, ty + 1.0), label)
        p.setPen(QColor(*config.SNAP_COLOR))
        p.drawText(QPointF(tx, ty), label)

        p.restore()

    def _preview_insert(self, p: QPainter,
                        cur: tuple[float, float]) -> None:
        """插入预览：块的外框（虚线）。

        ═══ 为什么只画外框，不画真实几何 ═══
        真实几何要跑一遍 `expand_block`，2000 个子图元的块实测
        12–40ms/帧 —— 移动鼠标就掉帧。外框足以回答「放在这里、这个
        大小对不对」，而这两件事正是插入时唯一需要确认的。

        外框取**块定义本身的包围盒**（不带样式的原始几何），按当前的
        比例与旋转摆到光标处；这样预览与实际落点一致，不会出现
        「预览在这里、落地在那里」。
        """
        name = getattr(self, "_insert_block", "")
        if not name or self.document is None:
            return
        box = self._insert_box(name)
        if box is None:
            return
        k = float(getattr(self, "_insert_scale", 1.0))
        rot = math.radians(float(getattr(self, "_insert_rot", 0.0)))
        c, s_ = math.cos(rot), math.sin(rot)

        x0, y0, x1, y1 = box
        cxp, cyp = cur
        quad = QPolygonF()
        for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            qx, qy = (px + 0) * k, (py + 0) * k
            quad.append(QPointF(cxp + qx * c - qy * s_,
                                cyp + qx * s_ + qy * c))
        p.drawPolygon(quad)

    def _insert_box(self, name: str):
        """块定义的包围盒（按文档缓存）。

        缓存键带 `id(doc.fast.aabb)`：文档重新解析后自动失效。块定义在
        一次会话里不会变，每帧重算要重新展开整个块（几毫秒～几十毫秒）。
        """
        doc = self.document
        key = (name, id(getattr(getattr(doc, "fast", None), "aabb", None)))
        cache = getattr(self, "_insert_box_cache", None)
        if cache is not None and cache[0] == key:
            return cache[1]
        from ..kernel.blocks import expand_block

        try:
            _S, box = expand_block(doc, name)
        except Exception:
            box = None
        if box is not None:
            box = tuple(float(v) for v in box)
        self._insert_box_cache = (key, box)
        return box

    def _preview_xform(self, p: QPainter, tool: str, pts: list,
                       cur: tuple[float, float]) -> None:
        """变换预览：橡皮线 + 选中实体的**包围盒**草稿。

        ═══ 为什么只预览包围盒，不重算真实几何 ═══
        真实几何预览要对每个选中实体跑一遍 `emit_entity` 再施加变换，
        2000 个实体实测 79–160ms/帧 —— 拖动时会明显掉帧，而用户此时
        需要的只是「方向和尺度对不对」。包围盒草稿几毫秒就够，且能
        准确表达平移距离、旋转方向、缩放倍率三件事。
        """
        if self.document is None or self.editor is None:
            return
        F = getattr(self.document, "fast", None)
        if F is None:
            return
        tbl = self.editor.table
        boxes = []
        for h in self.selection.handles:
            try:
                r = tbl.row_of(h)
            except KeyError:
                continue
            bb = F.aabb[r]
            boxes.append((float(bb[0]), float(bb[1]),
                          float(bb[2]), float(bb[3])))
        if not boxes:
            return

        base = pts[0]
        if tool in ("move", "copy"):
            dx, dy = cur[0] - base[0], cur[1] - base[1]
            p.drawLine(QPointF(base[0], base[1]), QPointF(*cur))
            for x0, y0, x1, y1 in boxes:
                p.drawRect(QRectF(x0 + dx, y0 + dy, x1 - x0, y1 - y0))
            return

        if tool == "rotate":
            cx, cy = base
            ang = math.atan2(cur[1] - cy, cur[0] - cx)
            p.drawLine(QPointF(cx, cy), QPointF(*cur))
            c, s_ = math.cos(ang), math.sin(ang)
            for x0, y0, x1, y1 in boxes:
                quad = QPolygonF()
                for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
                    qx, qy = px - cx, py - cy
                    quad.append(QPointF(cx + qx * c - qy * s_,
                                        cy + qx * s_ + qy * c))
                p.drawPolygon(quad)
            return

        # scale：需要两个点才能算比例，第二点还没点时只画参考半径
        bx, by = base
        if len(pts) < 2:
            r0 = math.hypot(cur[0] - bx, cur[1] - by)
            p.drawLine(QPointF(bx, by), QPointF(*cur))
            p.drawEllipse(QRectF(bx - r0, by - r0, 2 * r0, 2 * r0))
            return
        r0 = math.hypot(pts[1][0] - bx, pts[1][1] - by)
        if not (r0 > 1e-12):
            return
        k = math.hypot(cur[0] - bx, cur[1] - by) / r0
        p.drawLine(QPointF(bx, by), QPointF(*cur))
        p.drawEllipse(QRectF(bx - r0, by - r0, 2 * r0, 2 * r0))
        for x0, y0, x1, y1 in boxes:
            p.drawRect(QRectF(bx + (x0 - bx) * k, by + (y0 - by) * k,
                              (x1 - x0) * k, (y1 - y0) * k))

    def _draw_rubber(self, p: QPainter, vw: int, vh: int) -> None:
        """框选矩形：窗选实线、交叉选虚线。"""
        origin = self._rubber_origin
        cur = self._rubber
        crossing = cur.x() < origin.x()
        pen = QPen(QColor(*config.SELECT_COLOR))
        pen.setCosmetic(True)
        pen.setWidthF(1.0)
        pen.setStyle(Qt.PenStyle.DashLine if crossing
                     else Qt.PenStyle.SolidLine)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setTransform(QTransform())     # 屏幕坐标，不跟随缩放
        x0 = min(origin.x(), cur.x())
        y0 = min(origin.y(), cur.y())
        w = abs(cur.x() - origin.x())
        h = abs(cur.y() - origin.y())
        p.drawRect(QRectF(x0, y0, w, h))

    def _draw_preview(self, p: QPainter, vw: int, vh: int) -> None:
        """绘图预览（虚线），只画不提交。"""
        p.setPen(self._preview_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setTransform(self.camera.qtransform(vw, vh))
        # 预览终点必须用**捕捉后**的坐标，否则会看到「预览跟着光标、
        # 落点却跳到端点」的割裂现象。
        cur = self._cursor_snapped
        pts = self._tool_pts
        t = self.tool

        if t == "line" and pts:
            p.drawLine(QPointF(*pts[-1]), QPointF(*cur))
        elif t == "circle" and pts:
            c = pts[-1]
            r = math.hypot(cur[0] - c[0], cur[1] - c[1])
            p.drawEllipse(QRectF(c[0] - r, c[1] - r, 2 * r, 2 * r))
        elif t == "arc" and len(pts) == 1:
            c = pts[-1]
            r = math.hypot(cur[0] - c[0], cur[1] - c[1])
            p.drawEllipse(QRectF(c[0] - r, c[1] - r, 2 * r, 2 * r))
        elif t == "arc" and len(pts) >= 2:
            c, p0 = pts[-2], pts[-1]
            r = math.hypot(p0[0] - c[0], p0[1] - c[1])
            a0 = math.degrees(math.atan2(p0[1] - c[1], p0[0] - c[0]))
            a1 = math.degrees(math.atan2(cur[1] - c[1], cur[0] - c[0]))
            p.drawArc(QRectF(c[0] - r, c[1] - r, 2 * r, 2 * r),
                      int(-a0 * 16), int(-((a1 - a0) % 360.0) * 16))
        elif t == "polyline" and pts:
            path = QPainterPath(QPointF(*pts[0]))
            for q in pts[1:]:
                path.lineTo(QPointF(*q))
            path.lineTo(QPointF(*cur))
            p.drawPath(path)
        elif t in _DIM_TOOLS and pts:
            # 标注预览：把已确定的点连起来，再从最后一点拉一条
            # 橡皮线到光标。虽不如真实标注好看，但它准确传达了
            # 「下一个点定在哪里」——这正是用户此刻需要的全部信息。
            path = QPainterPath(QPointF(*pts[0]))
            for q in pts[1:]:
                path.lineTo(QPointF(*q))
            path.lineTo(QPointF(*cur))
            p.drawPath(path)
        elif t in _XFORM_TOOLS and pts:
            self._preview_xform(p, t, pts, cur)
        elif t == "insert":
            self._preview_insert(p, cur)


#: 捕捉标记的文字字体
_SNAP_FONT = QFont("Segoe UI", 7)

#: 标注工具 → 需要的点击数。
#:
#: 每种标注的点序都照 AutoCAD 的口令顺序排：先给「被标注的几何」，
#: 最后给「文字/尺寸线放在哪」。用户不必学新规则，按老习惯点即可。
_DIM_TOOLS = {
    "dimlinear": 3,      # 起测点、终止点、尺寸线位置
    "dimaligned": 3,     # 起测点、终止点、尺寸线位置
    "dimangular": 3,     # 顶点、边1上一点、边2上一点
    "dimradius": 3,      # 圆心、圆上一点、文字位置
    "dimdiameter": 3,    # 圆心、圆上一点、文字位置
    "dimordinate": 2,    # 被标注的点、引线终点
}

_DIM_LABEL = {
    "dimlinear": "线性标注", "dimaligned": "对齐标注",
    "dimangular": "角度标注", "dimradius": "半径标注",
    "dimdiameter": "直径标注", "dimordinate": "坐标标注",
}

#: 变换工具 → 需要的点击数。
#:
#: 这些命令在**命令层**早就齐了（MOVE / COPY / ROTATE / SCALE 各有测试），
#: 但一直没有界面入口 —— 用户能画图却几乎不能改图。这里把点序定下来，
#: 判据是「用鼠标就能表达完整参数」，不要求键盘输入数字：
#:
#:     move    基点 → 目标点                      位移 = 目标 − 基点
#:     copy    同上，但新建实体                   位移 = 目标 − 基点
#:     rotate  中心 → 方向点                      角度 = 方向点相对中心的方位角
#:     scale   基点 → 参考点 → 目标点             比例 = |目标−基点| / |参考−基点|
#:
#: ═══ 为什么 rotate 只点两个点 ═══
#: AutoCAD 的 ROTATE 是「基点 + 输入角度」。鼠标只能表达方向，所以把
#: 「方向点相对基点的方位角」直接当作旋转角：想转 90° 就往正上方点。
#: 这比「基点 + 参考方向 + 目标方向」少一次点击，且预览能立刻显示结果。
#:
#: ═══ 为什么 scale 要点三个点 ═══
#: 只有一个「基点 + 某点」无法确定比例：不知道 1.0 对应多长。第三点
#: 给出「参考距离」，把比例变成两个距离之比 —— 这正是 AutoCAD SCALE
#: 的 Reference 选项，也是鼠标唯一能表达绝对比例的方式。
_XFORM_TOOLS = {
    "move": 2,      # 基点、目标点
    "copy": 2,      # 基点、目标点
    "rotate": 2,    # 中心、方向点
    "scale": 3,     # 基点、参考点、目标点
    "mirror": 2,    # 轴上第一点、第二点
    "offset": 2,    # 偏移向量起点、终点
    "trim": 3,      # 目标实体上的点、边界实体上的点、保留侧一点
}

_XFORM_LABEL = {
    "move": "移动", "copy": "复制", "rotate": "旋转", "scale": "缩放",
    "mirror": "镜像", "offset": "偏移", "trim": "修剪",
}

#: 插入块：一次点击落点，用**上一次选定**的块名与比例。
#:
#: ═══ 为什么不在点落点之后再弹块列表 ═══
#: 「点一下空白 → 弹框问你要插哪个块 → 再填位置」是三步，而用户心里
#: 的顺序是「我要插 PART，放这里」。先选块、再连续点若干位置（同一个块
#: 常要放好几个），更贴近施工图的实际用法。
_INSERT_DEFAULTS = {"scale": 1.0, "rotation": 0.0}


def _dim_params(tool: str, pts: list) -> dict:
    """点击点列表 → `DrawCommand` 的参数。

    ═══ 线性标注为什么要自己判方向 ═══
    `DIMLINEAR` 的 `angle` 决定量 X 还是量 Y：0 量水平距离、90 量垂直。
    由用户多点一次「这次量哪个方向」是多余的——两点之间哪个方向的
    跨度大，用户想量的就是那个方向。这不是猜测，而是与「两点确定
    一个矩形、尺寸线标在矩形长边上」的制图习惯一致。

    ═══ 坐标标注为什么要判方向 ═══
    引线基本竖直（文字挂在点的正上方/正下方）时，用户关心的是这个
    点的 X 坐标；引线基本水平时关心的是 Y 坐标。这也是 AutoCAD 里
    用鼠标一甩就能得到两种结果的原因。
    """
    if tool in ("dimlinear", "dimaligned"):
        p1, p2, base = pts[0], pts[1], pts[2]
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) < 1e-9:
            raise ValueError("两点重合，无法标注")
        if tool == "dimaligned":
            # `distance` 是 base 相对 p1-p2 的**有符号**法向偏移：
            # 正负只决定尺寸线落在哪一侧，绝对值才是偏移量。
            vx, vy = p2[0] - p1[0], p2[1] - p1[1]
            L = math.hypot(vx, vy)
            nx, ny = -vy / L, vx / L
            dist = (base[0] - p1[0]) * nx + (base[1] - p1[1]) * ny
            if abs(dist) < 1e-9:
                raise ValueError("尺寸线位置压在测量线上，请往外放一点")
            return dict(p1=p1, p2=p2, distance=dist)
        dx = abs(p2[0] - p1[0])
        dy = abs(p2[1] - p1[1])
        return dict(p1=p1, p2=p2, base=base, angle=90.0 if dy > dx else 0.0)

    if tool == "dimangular":
        v, a, b = pts[0], pts[1], pts[2]
        if math.hypot(a[0] - v[0], a[1] - v[1]) < 1e-9 or \
                math.hypot(b[0] - v[0], b[1] - v[1]) < 1e-9:
            raise ValueError("边上的点与顶点重合")
        # `location` 交给 `dimension._default_arc_location` 取角平分线，
        # 不在界面里重复算一遍——两处各算一次必然出现「弧不在中间」。
        return dict(line1s=v, line1e=a, line2s=v, line2e=b)

    if tool in ("dimradius", "dimdiameter"):
        c, on, loc = pts[0], pts[1], pts[2]
        r = math.hypot(on[0] - c[0], on[1] - c[1])
        if r < 1e-9:
            raise ValueError("圆上一点与圆心重合，请点在圆周上")
        return dict(center=c, radius=r, location=loc)

    if tool == "dimordinate":
        p, lead = pts[0], pts[1]
        if math.hypot(lead[0] - p[0], lead[1] - p[1]) < 1e-9:
            raise ValueError("引线长度为 0，请把文字位置往外拉")
        axis = "x" if abs(lead[1] - p[1]) >= abs(lead[0] - p[0]) else "y"
        return dict(point=p, leader_end=lead, axis=axis)

    raise ValueError(f"未知标注工具：{tool}")


#: 工具提示文字
_TOOL_HINT = {
    "line": "直线：点起点，再点终点（右键结束）",
    "circle": "圆：点圆心，再点半径点",
    "arc": "圆弧：点圆心，点起点，点终点",
    "polyline": "多段线：依次点顶点，右键结束",
    "hatch": "实心填充：依次点闭合边界顶点，右键完成",
    "dimlinear": "线性标注：点第一点，点第二点，点尺寸线位置",
    "dimaligned": "对齐标注：点第一点，点第二点，点尺寸线位置",
    "dimangular": "角度标注：点顶点，点第一条边，点第二条边",
    "dimradius": "半径标注：点圆心，点圆上一点，点文字位置",
    "dimdiameter": "直径标注：点圆心，点圆上一点，点文字位置",
    "dimordinate": "坐标标注：点要标注的点，点引线终点",
    "move": "移动：点基点，再点目标位置",
    "copy": "复制：点基点，再点目标位置（原实体保留）",
    "rotate": "旋转：点旋转中心，再点方向（正上方 = 逆时针 90°）",
    "scale": "缩放：点基点，点参考距离的一端，再点目标点",
    "mirror": "镜像：点轴上第一点，再点第二点（对选中实体镜像）",
    "offset": "偏移：点偏移起点，再点目标点（对选中实体生成平行副本）",
    "trim": "修剪：点目标实体，点边界实体，再点要保留一侧",
    "insert": "插入块：点击放置位置（可连续点击；右键结束）",
}


# ---------------------------------------------------------------- 辅助

def _identity():
    from PySide6.QtGui import QTransform
    return QTransform()


def _nice_step(raw: float) -> float:
    """把任意步长吸附到 1/2/5 × 10^n。"""
    if raw <= 0 or raw != raw or math.isinf(raw):
        return 1.0
    exp = math.floor(math.log10(raw))
    base = 10.0 ** exp
    for m in (1, 2, 5, 10):
        if raw <= m * base:
            return m * base
    return 10.0 * base


def _floor_to(v: float, step: float) -> float:
    return math.floor(v / step) * step
