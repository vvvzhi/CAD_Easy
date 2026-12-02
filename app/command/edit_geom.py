"""编辑命令的纯几何内核（无 Qt、无 numpy 依赖）。

镜像/偏移/修剪都要做「直线求交 + 侧别判断 + 参数区间裁剪」。这些运算
放在这里而不是命令类里，是为了让测试能直接喂数值验证，不必构造文档。

约定：
  - 点用二元组 (x, y)
  - 角度用**度**，与 DXF / FastEntities 一致
  - 所有函数对退化输入返回明确结果（None / 原值），不抛意外异常
"""
from __future__ import annotations

import math

EPS = 1e-9


def cross(ax: float, ay: float, bx: float, by: float) -> float:
    return ax * by - ay * bx


def line_intersection(p1, p2, p3, p4):
    """两直线（无限长）交点；平行返回 None。"""
    x1, y1 = p1
    x2, y2 = p2
    x3, y3 = p3
    x4, y4 = p4
    dx1, dy1 = x2 - x1, y2 - y1
    dx2, dy2 = x4 - x3, y4 - y3
    den = cross(dx1, dy1, dx2, dy2)
    if abs(den) < EPS:
        return None
    t = cross(x3 - x1, y3 - y1, dx2, dy2) / den
    return (x1 + t * dx1, y1 + t * dy1)


def side_of_line(p, a, b) -> float:
    """带符号距离：>0 在 a→b 方向的左侧。"""
    return cross(b[0] - a[0], b[1] - a[1], p[0] - a[0], p[1] - a[1])


def offset_line(a, b, dist: float):
    """直线段整体平移 `dist`（左侧为正）。"""
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = math.hypot(dx, dy)
    if n < EPS:
        return (a, b)
    ox, oy = -dy / n * dist, dx / n * dist
    return ((a[0] + ox, a[1] + oy), (b[0] + ox, b[1] + oy))


def offset_polyline(pts, closed: bool, dist: float):
    """折线等距偏移（miter 连接）。

    逐段求偏移线，相邻段用延长线求交得到拐点；平行段直接取端点。
    对自交/尖角不保证拓扑正确，但不会产生 NaN —— 工程图里绝大多数
    折线是轴对齐的矩形，这条路径足够。
    """
    pts = [(float(p[0]), float(p[1])) for p in pts]
    n = len(pts)
    if n < 2:
        return list(pts)
    segs = []
    for i in range(n - 1 if not closed else n):
        a = pts[i]
        b = pts[(i + 1) % n]
        segs.append(offset_line(a, b, dist))

    out: list[tuple[float, float]] = []
    m = len(segs)
    count = m + 1 if closed else m + 1
    for i in range(count):
        prev = segs[(i - 1) % m] if (closed or i > 0) else None
        cur = segs[i % m]
        if prev is None:
            out.append(cur[0])
        elif i >= m and not closed:
            out.append(cur[1])
        else:
            inter = line_intersection(prev[0], prev[1], cur[0], cur[1])
            out.append(inter if inter is not None else cur[0])
    return out


def norm_angle(a: float) -> float:
    """角度归一到 [0, 360)。"""
    return float(a) % 360.0


def ang_between(v, c) -> float:
    return norm_angle(math.degrees(math.atan2(v[1] - c[1], v[0] - c[0])))


def point_on_arc(c, r, ang) -> tuple[float, float]:
    t = math.radians(ang)
    return (c[0] + r * math.cos(t), c[1] + r * math.sin(t))


def arc_contains(a0: float, a1: float, a: float, tol: float = 1e-6) -> bool:
    """角度 a 是否落在从 a0 逆时针到 a1 的弧上。"""
    span = norm_angle(a1 - a0)
    if span < tol:
        span = 360.0
    t = norm_angle(a - a0)
    return t <= span + tol or t >= 360.0 - tol


def line_circle_intersections(a, b, c, r):
    """线段 a→b 与圆的交点（含端点），按线上参数 t 升序。"""
    dx, dy = b[0] - a[0], b[1] - a[1]
    fx, fy = a[0] - c[0], a[1] - c[1]
    A = dx * dx + dy * dy
    if A < EPS:
        return []
    B = 2.0 * (fx * dx + fy * dy)
    C = fx * fx + fy * fy - r * r
    disc = B * B - 4.0 * A * C
    if disc < 0:
        return []
    root = math.sqrt(disc)
    res = []
    for t in ((-B - root) / (2 * A), (-B + root) / (2 * A)):
        if -EPS <= t <= 1.0 + EPS:
            res.append((min(1.0, max(0.0, t)),
                        (a[0] + t * dx, a[1] + t * dy)))
    res.sort(key=lambda z: z[0])
    return res
