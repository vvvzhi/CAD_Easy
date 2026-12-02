"""QPainter 批量渲染后端（M0–M3 使用）。

实测依据（tools/probe_render.py）：
    - cosmetic 画笔：线宽锁定设备像素，虚线图案单位是"画笔宽度"
    - 世界坐标 + setTransform 与屏幕坐标性能相当，但平移缩放零重建
    - 每批次一次 drawPath，避免逐实体调用
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPen

from .backend import BatchKind, DrawBatch
from .camera import Camera


class PainterBackend:
    """QPainter 实现。每帧在一个 QPainter 上绘制所有批次。"""

    def __init__(self) -> None:
        self._painter: QPainter | None = None
        self._vw = 0
        self._vh = 0
        self._camera: Camera | None = None
        self._antialias = True
        self.pen_cache: dict[tuple, QPen] = {}
        self.draw_calls = 0

    # ------------------------------------------------------------ 帧生命周期

    def begin_frame(self, target, camera: Camera, vw: int, vh: int) -> None:
        self._camera = camera
        self._vw = vw
        self._vh = vh
        self.draw_calls = 0

    def attach(self, painter: QPainter, camera: Camera, vw: int, vh: int) -> None:
        """绑定到画布提供的 QPainter（paintEvent 内调用）。"""
        self._painter = painter
        self._camera = camera
        self._vw = vw
        self._vh = vh
        self.draw_calls = 0
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, self._antialias)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setTransform(camera.qtransform(vw, vh))

    def set_antialias(self, on: bool) -> None:
        self._antialias = on
        if self._painter is not None:
            self._painter.setRenderHint(QPainter.RenderHint.Antialiasing, on)

    def submit(self, batch: DrawBatch) -> None:
        p = self._painter
        if p is None:
            return

        # ---- 设备像素裁剪：让相邻瓦片严格不相交 ----
        # 裁剪必须用 setClipRect（整数像素），不能用 setClipPath（世界坐标）：
        # 前者保证每个像素只属于一块瓦片；后者受 AA 影响会在边界产生
        # 半透明的双边覆盖率。变换是刚体的（缩放+平移），
        # 整数设备矩形反算回世界坐标仍是轴对齐矩形，故 setClipRect 可直接用。
        clip = batch.clip_px
        if clip is not None:
            saved = p.save()
            tr = p.transform()
            inv, ok = tr.inverted()
            if ok:
                # 整数设备矩形 → 世界矩形（取包含它的最小世界矩形）
                xs, ys = [], []
                for dx, dy in ((clip[0], clip[1]), (clip[2], clip[1]),
                               (clip[0], clip[3]), (clip[2], clip[3])):
                    wx, wy = inv.map(dx, dy)
                    xs.append(wx)
                    ys.append(wy)
                from PySide6.QtCore import QRectF
                p.setClipRect(QRectF(min(xs), min(ys),
                                     max(xs) - min(xs), max(ys) - min(ys)),
                              Qt.ClipOperation.IntersectClip)
        try:
            # ---- 亚像素实体：画点 ----
            if batch.is_points:
                # 宽度必须锁 1.0：圆帽 + 宽度 2 会退化成填充圆，
                # 200k 点从 12ms 暴涨到 2400ms（tools/probe_points.py 实测）。
                pen = self._point_pen(batch.color)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPoints(batch.points)
                self.draw_calls += 1
                return

            if batch.path is None or batch.path.isEmpty():
                return
            pen = self._pen(batch)
            p.setPen(pen)
            if batch.filled:
                p.setBrush(QColor(*batch.color))
            else:
                p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(batch.path)
            self.draw_calls += 1
        finally:
            if clip is not None:
                p.restore()

    def end_frame(self) -> None:
        if self._painter is not None:
            self._painter.setTransform(_identity())
            self._painter = None

    def detach(self) -> None:
        """解除绑定并恢复恒等变换（画布要接着画栅格与 UI）。

        注意：QPainter 的变换是画家状态，几何画完后必须复位，
        否则栅格会用世界坐标变换绘制（屏幕坐标被放大到不可见）。
        """
        if self._painter is not None:
            self._painter.setTransform(_identity())
            self._painter = None

    def flush(self) -> None:
        pass

    def _point_pen(self, color: tuple[int, int, int]) -> QPen:
        """亚像素点的专用画笔。

        宽度必须恰好 1.0：更宽会因 RoundCap 退化为填充圆，
        200k 点从 12ms 暴涨到 2400ms。
        """
        key = ("pt", color)
        pen = self.pen_cache.get(key)
        if pen is not None:
            return pen
        pen = QPen(QColor(*color))
        pen.setCosmetic(True)
        pen.setWidthF(1.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        if len(self.pen_cache) > 512:
            self.pen_cache.clear()
        self.pen_cache[key] = pen
        return pen

    # ------------------------------------------------------------ 画笔缓存

    def _pen(self, batch: DrawBatch) -> QPen:
        key = (batch.color, round(batch.width_px, 2), batch.pattern_px)
        pen = self.pen_cache.get(key)
        if pen is not None:
            return pen
        pen = QPen(QColor(*batch.color))
        pen.setCosmetic(True)          # 关键：线宽锁定设备像素
        pen.setWidthF(max(batch.width_px, 0.5))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        if batch.pattern_px:
            pen.setStyle(Qt.PenStyle.CustomDashLine)
            # dashPattern 单位为画笔宽度的倍数
            w = max(batch.width_px, 1.0)
            pen.setDashPattern([max(p / w, 0.1) for p in batch.pattern_px])
        if len(self.pen_cache) > 512:
            self.pen_cache.clear()
        self.pen_cache[key] = pen
        return pen


def _identity():
    from PySide6.QtGui import QTransform
    return QTransform()
