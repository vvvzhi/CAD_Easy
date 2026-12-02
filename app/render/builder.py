"""实体 → 世界坐标 QPainterPath（分辨率无关）。

═══════════════════════════════════════════════════════════════════════
为什么用原生曲线而不是多边形（tools/probe_curves.py 实测）
═══════════════════════════════════════════════════════════════════════

几何只构建一次并缓存，因此**段数不能依赖当前缩放**，否则放大后圆弧露棱角。

顶点数对比（2000 个半径 50 的圆）：
    多边形  32 段  66k 元素  1.06 MB     放大到 100 px/u 时弦高 0.376px（开始露棱角）
    多边形  64 段 130k 元素  2.08 MB     放大到 400 px/u 时露棱角
    多边形 256 段 514k 元素  8.22 MB     放大到 2000 px/u 仍需 1188 段 → 照样露棱角
    原生曲线      26k 元素  0.42 MB     任何缩放都不露棱角   ← 采用

即：原生曲线同时做到「内存省 20 倍」和「无限缩放不失真」。
代价是高倍放大时光栅化略慢（13.3ms vs 6.4ms / 2000 个圆），可接受。

═══════════════════════════════════════════════════════════════════════
坐标系与角度约定（tests/_probe_arcto.py 实测定案）
═══════════════════════════════════════════════════════════════════════
path 存**世界坐标，y 向上**；Qt 的 arcTo 角度基于 y 向下坐标系。
因此 DXF 圆弧 (a0, a1) 逆时针要映射为：

        arcMoveTo(rect, -a0); arcTo(rect, -a0, -(a1 - a0))

已验证 0→90、30→120、300→30、200→340、350→10、180→270 全部吻合（偏差 < 0.1）。
用错映射（如 -a1, +span）会把弧画到镜像位置。
═══════════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QPainterPath, QPolygonF

from .. import config


class GeometryBuilder:
    """把 DXF 实体转换为世界坐标 QPainterPath。

    所有方法返回 QPainterPath（可能为空）。与缩放无关，可永久缓存。
    """

    def __init__(self) -> None:
        #: 保留接口：某些实体（点标记）需要按屏幕尺寸固定大小
        self.scale = 1.0

    def set_scale(self, scale: float) -> None:
        """更新缩放（只影响点标记等需要固定屏幕尺寸的图元）。"""
        self.scale = max(scale, config.MIN_SCALE)

    # ------------------------------------------------------------ 基本图元

    def line(self, start, end) -> QPainterPath:
        p = QPainterPath()
        p.moveTo(float(start[0]), float(start[1]))
        p.lineTo(float(end[0]), float(end[1]))
        return p

    def circle(self, center, radius) -> QPainterPath:
        r = abs(float(radius))
        p = QPainterPath()
        if r < 1e-12:
            return p
        p.addEllipse(QPointF(float(center[0]), float(center[1])), r, r)
        return p

    def arc(self, center, radius, start_deg, end_deg) -> QPainterPath:
        """DXF 圆弧：从 start_deg 逆时针到 end_deg（y 向上坐标系）。"""
        r = abs(float(radius))
        p = QPainterPath()
        if r < 1e-12:
            return p
        span = (float(end_deg) - float(start_deg)) % 360.0
        if span < 1e-9:
            span = 360.0
        rect = QRectF(float(center[0]) - r, float(center[1]) - r, 2 * r, 2 * r)
        p.arcMoveTo(rect, -float(start_deg))
        p.arcTo(rect, -float(start_deg), -span)
        return p

    def ellipse(self, center, major, ratio, start_deg=0.0, end_deg=360.0) -> QPainterPath:
        """椭圆（含椭圆弧）。

        QPainterPath 只能画轴对齐椭圆，因此用 QTransform 构造旋转椭圆：
        先按局部坐标画，再整体旋转到主方向。
        """
        mx, my = float(major[0]), float(major[1])
        a = math.hypot(mx, my)
        p = QPainterPath()
        if a < 1e-12:
            return p
        b = a * abs(float(ratio))
        span = (float(end_deg) - float(start_deg)) % 360.0
        if span < 1e-9:
            span = 360.0

        local = QPainterPath()
        if abs(span - 360.0) < 1e-9:
            local.addEllipse(QPointF(0.0, 0.0), a, b)
        else:
            rect = QRectF(-a, -b, 2 * a, 2 * b)
            # 椭圆的参数角与几何角不同，但 arcTo 按几何角插值，
            # 在被旋转缩放的变换下仍落在椭圆上；这里按参数角近似。
            local.arcMoveTo(rect, -float(start_deg))
            local.arcTo(rect, -float(start_deg), -span)

        from PySide6.QtGui import QTransform

        rot = math.degrees(math.atan2(my, mx))
        tr = QTransform()
        tr.translate(float(center[0]), float(center[1]))
        tr.rotate(rot)
        p = tr.map(local)
        return p

    def lwpolyline(self, points_xyb, closed: bool) -> QPainterPath:
        """多段线，支持凸度圆弧。points_xyb: [(x, y, bulge), ...]"""
        p = QPainterPath()
        n = len(points_xyb)
        if n == 0:
            return p
        if n == 1:
            p.moveTo(float(points_xyb[0][0]), float(points_xyb[0][1]))
            return p

        p.moveTo(float(points_xyb[0][0]), float(points_xyb[0][1]))
        count = n if closed else n - 1
        for i in range(count):
            x0, y0 = float(points_xyb[i][0]), float(points_xyb[i][1])
            q = points_xyb[(i + 1) % n]
            x1, y1 = float(q[0]), float(q[1])
            b = float(points_xyb[i][2]) if len(points_xyb[i]) > 2 else 0.0

            if abs(b) < 1e-12:
                p.lineTo(x1, y1)
            else:
                self._bulge_to(p, x0, y0, x1, y1, b)
        if closed:
            p.closeSubpath()
        return p

    def _bulge_to(self, p: QPainterPath, x0: float, y0: float,
                  x1: float, y1: float, b: float) -> None:
        """把凸度段追加为**三次贝塞尔**（避免引入椭圆变换误差）。

        凸度 b 对应圆心角 θ=4·atan(b)；半角 θ/2 的圆弧可用单段三次贝塞尔
        以 4/3·tan(θ/4) 的控制点长度精确逼近。|θ| > 90° 时拆成多段。
        """
        theta = 4.0 * math.atan(b)                  # 带符号圆心角
        if abs(theta) < 1e-12:
            p.lineTo(x1, y1)
            return

        chord = math.hypot(x1 - x0, y1 - y0)
        if chord < 1e-12:
            return

        # 圆心（与 aabb.bulge_center 同一公式）
        ab = abs(b)
        r = chord * (1.0 + b * b) / (4.0 * ab)
        offset = chord * (1.0 - b * b) / (4.0 * b)
        nx, ny = -(y1 - y0) / chord, (x1 - x0) / chord
        cx = (x0 + x1) * 0.5 + nx * offset
        cy = (y0 + y1) * 0.5 + ny * offset

        a_start = math.atan2(y0 - cy, x0 - cx)
        # 分片：每段不超过 90°
        n_seg = max(1, int(math.ceil(abs(theta) / (math.pi / 2))))
        step = theta / n_seg
        k = 4.0 / 3.0 * math.tan(step / 4.0)

        ang = a_start
        px, py = x0, y0
        for _ in range(n_seg):
            na = ang + step
            qx = cx + r * math.cos(na)
            qy = cy + r * math.sin(na)
            # 控制点：切向 × k × r
            c1x = px - k * r * math.sin(ang)
            c1y = py + k * r * math.cos(ang)
            c2x = qx + k * r * math.sin(na)
            c2y = qy - k * r * math.cos(na)
            p.cubicTo(QPointF(c1x, c1y), QPointF(c2x, c2y), QPointF(qx, qy))
            ang, px, py = na, qx, qy

    def polyline3d(self, points) -> QPainterPath:
        """三维多段线：投影到 XY（二维 CAD 只画平面投影）。"""
        p = QPainterPath()
        if not points:
            return p
        it = iter(points)
        first = next(it)
        p.moveTo(float(first[0]), float(first[1]))
        for pt in it:
            p.lineTo(float(pt[0]), float(pt[1]))
        return p

    def point(self, x: float, y: float) -> QPainterPath:
        """点实体：画成小十字（世界单位，按合理尺寸固定）。"""
        d = 0.5
        p = QPainterPath()
        p.moveTo(x - d, y)
        p.lineTo(x + d, y)
        p.moveTo(x, y - d)
        p.lineTo(x, y + d)
        return p

    def solid_arrow(self, points) -> QPainterPath:
        """SOLID 三角形填充（闭合路径）。"""
        p = QPainterPath()
        if not points:
            return p
        p.moveTo(float(points[0][0]), float(points[0][1]))
        for pt in points[1:]:
            p.lineTo(float(pt[0]), float(pt[1]))
        p.closeSubpath()
        return p

    def polygon(self, points, closed: bool = True) -> QPainterPath:
        """任意多边形。"""
        p = QPainterPath()
        if not points:
            return p
        p.moveTo(float(points[0][0]), float(points[0][1]))
        for pt in points[1:]:
            p.lineTo(float(pt[0]), float(pt[1]))
        if closed:
            p.closeSubpath()
        return p

    def spline(self, entity) -> QPainterPath:
        """样条：交给 ezdxf 的 path 模块（它内部会做 NURBS 求值）。

        用 `config.FLATTEN_TOL`（0.05 世界单位）展平；样条通常不长，点数量可控。
        """
        from ezdxf.path import make_path

        p = QPainterPath()
        try:
            ez_path = make_path(entity)
            if ez_path is None:
                return p
            pts = [(v.x, v.y) for v in ez_path.flattening(config.FLATTEN_TOL)]
        except Exception:
            return p
        if len(pts) < 2:
            return p
        p.moveTo(pts[0][0], pts[0][1])
        for x, y in pts[1:]:
            p.lineTo(x, y)
        return p

    def np_polygon(self, arr, closed: bool = False) -> QPainterPath:
        """numpy 顶点数组 → path（辅助函数）。"""
        p = QPainterPath()
        if arr is None or len(arr) < 1:
            return p
        p.moveTo(float(arr[0][0]), float(arr[0][1]))
        for x, y in arr[1:].tolist():
            p.lineTo(x, y)
        if closed:
            p.closeSubpath()
        return p
