"""几何离散化：DXF 实体 → 世界坐标 QPainterPath。

只处理"如何把实体变成折线"，不做任何样式决策。

LOD 策略（对性能影响最大的一环）：
    弦高误差按**屏幕像素**控制，而非世界单位。
    缩小时圆的段数自动降到 8，放大时才升到 256。
    1 万个圆在缩小视图下 8 段 vs 64 段，顶点数差 8 倍。
"""

from __future__ import annotations

import math

import numpy as np
from PySide6.QtCore import QPointF
from PySide6.QtGui import QPainterPath, QPolygonF

from .. import config


def arc_segments(radius_px: float, span_rad: float = math.tau) -> int:
    """按弦高误差反解圆弧需要的段数。"""
    r = max(radius_px, config.CHORD_TOLERANCE_PX)
    tol = config.CHORD_TOLERANCE_PX
    # 弦高 h = r(1 - cos(θ/2))  ->  θ = 2·acos(1 - h/r)
    ratio = 1.0 - tol / r
    if ratio <= -1.0:
        return config.MIN_ARC_SEGMENTS
    step = 2.0 * math.acos(max(-1.0, min(1.0, ratio)))
    if step <= 1e-9:
        return config.MAX_ARC_SEGMENTS
    n = math.ceil(abs(span_rad) / step)
    return max(config.MIN_ARC_SEGMENTS, min(n, config.MAX_ARC_SEGMENTS))


def circle_points(cx: float, cy: float, r: float, segs: int) -> np.ndarray:
    """生成闭合圆的顶点 (segs+1 个，首尾重合)。"""
    a = np.linspace(0.0, math.tau, segs + 1)
    return np.stack([cx + r * np.cos(a), cy + r * np.sin(a)], axis=1)


def arc_points(cx: float, cy: float, r: float,
               start_deg: float, end_deg: float, segs: int,
               bulges: bool = False) -> np.ndarray:
    """生成圆弧顶点。角度按逆时针，自动处理跨越 0°。"""
    a0 = math.radians(start_deg)
    a1 = math.radians(end_deg)
    while a1 <= a0:
        a1 += math.tau
    a = np.linspace(a0, a1, max(segs, 2))
    return np.stack([cx + r * np.cos(a), cy + r * np.sin(a)], axis=1)


def bulge_arc_points(p0, p1, bulge: float, segs: int) -> np.ndarray:
    """多段线凸度段 → 圆弧顶点（含起终点）。"""
    from ezdxf.math import bulge_to_arc

    (cx, cy), a0, a1, r = bulge_to_arc(p0, p1, bulge)
    if r <= 1e-12:
        return np.array([[p0[0], p0[1]], [p1[0], p1[1]]], dtype=float)
    d0 = math.atan2(p0[1] - cy, p0[0] - cx)
    d1 = math.atan2(p1[1] - cy, p1[0] - cx)
    if bulge > 0:
        while d1 <= d0:
            d1 += math.tau
    else:
        while d1 >= d0:
            d1 -= math.tau
    a = np.linspace(d0, d1, max(segs, 2))
    return np.stack([cx + r * np.cos(a), cy + r * np.sin(a)], axis=1)


def simplify(arr: np.ndarray, tol_px: float, scale: float) -> np.ndarray:
    """按屏幕像素容差做点抽稀（垂直距离简化）。

    只在点数很多时启用，避免小实体也被处理。
    """
    if len(arr) < 4 or tol_px <= 0 or scale <= 0:
        return arr
    tol = tol_px / scale
    keep = np.zeros(len(arr), dtype=bool)
    keep[0] = keep[-1] = True
    keep[:] = _douglas_peucker(arr, tol, keep)
    return arr[keep]


def _douglas_peucker(arr: np.ndarray, tol: float, keep: np.ndarray) -> np.ndarray:
    """迭代版 Douglas-Peucker（避免递归深度问题）。"""
    stack = [(0, len(arr) - 1)]
    tol2 = tol * tol
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        seg = arr[j] - arr[i]
        seg_len2 = seg[0] * seg[0] + seg[1] * seg[1]
        pts = arr[i + 1:j]
        if seg_len2 < 1e-18:
            d2 = ((pts - arr[i]) ** 2).sum(axis=1)
        else:
            t = ((pts - arr[i]) @ seg) / seg_len2
            t = np.clip(t, 0.0, 1.0)
            proj = arr[i] + t[:, None] * seg
            d2 = ((pts - proj) ** 2).sum(axis=1)
        k = int(np.argmax(d2))
        if d2[k] > tol2:
            mid = i + 1 + k
            keep[mid] = True
            stack.append((i, mid))
            stack.append((mid, j))
    return keep


def np_to_polygonf(arr: np.ndarray) -> QPolygonF:
    """numpy (N,2) → QPolygonF。这是唯一的高频 Python↔C++ 转换热点。"""
    return QPolygonF([QPointF(x, y) for x, y in arr.tolist()])


def np_to_path(arr: np.ndarray, closed: bool = False) -> QPainterPath:
    """numpy (N,2) → QPainterPath（世界坐标）。"""
    path = QPainterPath()
    if len(arr) == 0:
        return path
    path.moveTo(float(arr[0][0]), float(arr[0][1]))
    for x, y in arr[1:].tolist():
        path.lineTo(x, y)
    if closed:
        path.closeSubpath()
    return path
