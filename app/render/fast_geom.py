"""从列式实体数组直接构造 QPainterPath（不经过 ezdxf 对象）。

═══ 为什么需要 ═══
`Document.geom_to_path` 走 `ent.dxf.start` 等属性访问，每实体约 10µs
（属性访问 4.7µs + 构造 5.1µs + 分派 0.3µs）。100k 实体 = 1.0s。

而几何参数在 `fast_dxf` 里已经全部读成 numpy 数组了，
直接按下标取值即可，省掉属性查找与类型分派：

    实测（60k 实体）：ezdxf 路径 515ms → 直建 124ms

═══ 语义必须与 GeometryBuilder 完全一致 ═══
圆弧角度映射、凸度贝塞尔逼近、椭圆变换都复制 builder 的既有约定
（tests/_probe_arcto.py 定案、tests/_probe_truth3.py 逐像素校验）。
"""

from __future__ import annotations

import math

import numpy as np
from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QPainterPath, QTransform

from ..kernel.aabb import _WIDTH_TABLE


def _bulge_to(p: QPainterPath, x0: float, y0: float,
              x1: float, y1: float, b: float) -> None:
    """凸度段 → 三次贝塞尔（与 GeometryBuilder._bulge_to 同一实现）。

    |θ| > 90° 时拆成多段，每段用 4/3·tan(θ/4) 的控制点长度精确逼近。
    """
    theta = 4.0 * math.atan(b)
    if abs(theta) < 1e-12:
        p.lineTo(x1, y1)
        return
    chord = math.hypot(x1 - x0, y1 - y0)
    if chord < 1e-12:
        return

    ab = abs(b)
    r = chord * (1.0 + b * b) / (4.0 * ab)
    offset = chord * (1.0 - b * b) / (4.0 * b)
    nx, ny = -(y1 - y0) / chord, (x1 - x0) / chord
    cx = (x0 + x1) * 0.5 + nx * offset
    cy = (y0 + y1) * 0.5 + ny * offset

    a_start = math.atan2(y0 - cy, x0 - cx)
    n_seg = max(1, int(math.ceil(abs(theta) / (math.pi / 2))))
    step = theta / n_seg
    k = 4.0 / 3.0 * math.tan(step / 4.0)

    ang, px, py = a_start, x0, y0
    for _ in range(n_seg):
        na = ang + step
        qx = cx + r * math.cos(na)
        qy = cy + r * math.sin(na)
        c1x = px - k * r * math.sin(ang)
        c1y = py + k * r * math.cos(ang)
        c2x = qx + k * r * math.sin(na)
        c2y = qy - k * r * math.cos(na)
        p.cubicTo(QPointF(c1x, c1y), QPointF(c2x, c2y), QPointF(qx, qy))
        ang, px, py = na, qx, qy


def emit_entity(path: QPainterPath, F, i: int, kind: int) -> bool:
    """把第 i 个实体**直接写入**目标 path。返回是否写入了内容。

    直接写而不是「新建 path + addPath」：实测省 3.4×（直线 2.23→0.65µs）。
    kind: 0=LINE 1=CIRCLE 2=ARC 3=POINT 4=LWPOLYLINE 5=TEXT
    """
    if kind == 0:                                  # LINE
        path.moveTo(F.p0x[i], F.p0y[i])
        path.lineTo(F.p1x[i], F.p1y[i])
        return True

    if kind == 1:                                  # CIRCLE
        r = abs(F.radius[i])
        if r < 1e-12:
            return False
        path.addEllipse(QPointF(F.p0x[i], F.p0y[i]), r, r)
        return True

    if kind == 2:                                  # ARC
        r = abs(F.radius[i])
        if r < 1e-12:
            return False
        a0 = F.a0[i]
        span = (F.a1[i] - a0) % 360.0
        if span < 1e-9:
            span = 360.0
        cx, cy = F.p0x[i], F.p0y[i]
        rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)
        # DXF 逆时针（y 向上）→ Qt 顺时针（y 向下）：取负角
        path.arcMoveTo(rect, -a0)
        path.arcTo(rect, -a0, -span)
        return True

    if kind == 3:                                  # POINT：小十字
        x, y = F.p0x[i], F.p0y[i]
        d = 0.5
        path.moveTo(x - d, y)
        path.lineTo(x + d, y)
        path.moveTo(x, y - d)
        path.lineTo(x, y + d)
        return True

    if kind in (4, 6, 7):                          # LWPOLYLINE / POLYLINE / SOLID
        slot_col = F.lwp_slot if kind == 4 else F.poly_slot
        slot = int(slot_col[i])
        if slot < 0:
            return False
        s, e = int(F.vert_off[slot]), int(F.vert_off[slot + 1])
        n = e - s
        if n == 0:
            return False
        vx, vy, vb = F.vert_x, F.vert_y, F.vert_b
        path.moveTo(vx[s], vy[s])
        if n == 1:
            return True
        closed = bool(F.vert_closed[slot])
        count = n if closed else n - 1
        for k in range(count):
            j = s + k
            x0, y0 = vx[j], vy[j]
            nj = s + (k + 1) % n
            x1, y1 = vx[nj], vy[nj]
            b = vb[j]
            if abs(b) < 1e-12:
                path.lineTo(x1, y1)
            else:
                _bulge_to(path, x0, y0, x1, y1, b)
        if closed or kind == 7:
            path.closeSubpath()
        return True

    if kind == 8:                                  # ELLIPSE
        import math as _m

        cx, cy = F.p0x[i], F.p0y[i]
        mx, my = F.p1x[i], F.p1y[i]
        ratio = float(F.radius[i])
        a = _m.hypot(mx, my)
        if a < 1e-12:
            return False
        b = a * abs(ratio)
        span = (float(F.a1[i]) - float(F.a0[i])) % (2 * _m.pi)
        if span < 1e-12:
            span = 2 * _m.pi
        local = QPainterPath()
        rect = QRectF(-a, -b, 2 * a, 2 * b)
        d0 = _m.degrees(float(F.a0[i]))
        if abs(span - 2 * _m.pi) < 1e-9:
            local.addEllipse(QPointF(0.0, 0.0), a, b)
        else:
            local.arcMoveTo(rect, -d0)
            local.arcTo(rect, -d0, -_m.degrees(span))
        tr = QTransform()
        tr.translate(cx, cy)
        tr.rotate(_m.degrees(_m.atan2(my, mx)))
        path.addPath(tr.map(local))
        return True

    return False


def text_path(F, i: int) -> QPainterPath:
    """文字占位：包围盒矩形（真实字形在 M3）。与 Document._text_box 一致。"""
    x0, y0, x1, y1 = F.aabb[i]
    p = QPainterPath()
    p.addRect(x0, y0, max(x1 - x0, 1e-9), max(y1 - y0, 1e-9))
    return p
