"""HATCH 图案填充的图案线生成（纯几何，不依赖 Qt / ezdxf）。

═══ 为什么自己算图案线，而不是依赖 `ezdxf.render.hatching` ═══
快速路径的设计前提是「解析期不建 ezdxf 对象」。`hatch_entity()` 需要
真实的 Hatch 实体（`polygon.pattern`、`ocs()`、`paths.rendering_paths`），
而快速路径手里只有组码数组。更关键的是它按 `Vec3` 逐点 yield，
2000 条图案线就是 2000 个对象——比直接算 float 慢一个数量级。

所以这里只做纯数学：给定「边界多边形」+「图案定义」，返回世界坐标
的线段列表。

═══ 图案定义的三件事 ═══
DXF 的每条图案线是 4 元组 `(angle, base_point, offset, dash_items)`：

    angle       图案线的方向（度，逆时针）。**文件里已含 52/41 的
                旋转与比例**，不要再乘一遍 —— 实测 ANSI31 角度 45、
                加 45° 旋转后文件里写的就是 90，offset 也同步变了。
    base_point  图案起点
    offset      到下一条平行线的位移。它**不必与线垂直**：
                沿法向的分量决定间距，沿线方向的分量造成「斜排列」
    dash_items  虚线段。>0 画实线、<0 留空、0 画点

═══ 填充规则用奇偶，不看向量方向 ═══
AutoCAD 用奇偶规则（even-odd）：一条射线穿过边界的次数为奇数则在
填充区内。这样「外环 + 内环（孔）」无需关心绕向——而 DXF 里孔的绕向
确实不保证与外环相反。因此这里把同一 k 上的交点排序后两两配对，
完全不依赖顶点方向。
"""

from __future__ import annotations

import math

#: 单个 HATCH 最多生成多少条线段。超过就停下，保留已生成的部分。
#:
#: 为什么必须有这道闸：图案比例是文件里的浮点数，`scale=1e-4` 会让
#: 2.245 的间距变成 0.00022，一个 900×50 的墙体要 20 万条线，而这一步
#: 在**打开文件的同步路径**上——实测能让 200k 图纸从 4s 变成永不完成。
MAX_SEGMENTS = 20_000
#: 单个 HATCH 单组图案线的遍历上限（防止极密图案耗掉几十万次循环）
MAX_LINES = 8_000


def pattern_definition(angle: float, base, offset, dashes=None) -> tuple:
    """一条图案线定义 → (ux, uy, nx, ny, bx, by, ox, oy, dashes)。"""
    a = math.radians(float(angle))
    ux, uy = math.cos(a), math.sin(a)
    nx, ny = -uy, ux
    return (ux, uy, nx, ny, float(base[0]), float(base[1]),
            float(offset[0]), float(offset[1]), tuple(dashes or ()))


def _bounds(polys):
    x0 = y0 = math.inf
    x1 = y1 = -math.inf
    for xs, ys in polys:
        if not xs:
            continue
        x0 = min(x0, min(xs))
        x1 = max(x1, max(xs))
        y0 = min(y0, min(ys))
        y1 = max(y1, max(ys))
    if not math.isfinite(x0):
        return None
    return (x0, y0, x1, y1)


def _spans(defn, polys, k: int) -> list[tuple[float, float]]:
    """第 k 条图案线与所有多边形求交，返回沿方向的「区内」区间。

    区间用 (s0, s1) 表示，s 是**从该线的参考点沿方向**的距离。
    """
    ux, uy, nx, ny, bx, by, ox, oy, _d = defn
    px0, py0 = bx + ox * k, by + oy * k

    cuts: list[float] = []
    for xs, ys in polys:
        n = len(xs)
        if n < 3:
            continue
        for i in range(n):
            j = i + 1 if i + 1 < n else 0
            ax, ay = xs[i], ys[i]
            cx, cy = xs[j], ys[j]
            da = (ax - px0) * nx + (ay - py0) * ny
            db = (cx - px0) * nx + (cy - py0) * ny
            # 严格异侧才算穿越；端点落在线上时按同侧处理，
            # 这样共享顶点不会被算两次（否则区间配对整体错位）。
            if (da > 0.0) == (db > 0.0):
                continue
            denom = da - db
            if abs(denom) < 1e-15:
                continue
            t = da / denom
            cx2 = ax + (cx - ax) * t
            cy2 = ay + (cy - ay) * t
            cuts.append((cx2 - px0) * ux + (cy2 - py0) * uy)

    if len(cuts) < 2:
        return []
    cuts.sort()
    return [(cuts[i], cuts[i + 1])
            for i in range(0, len(cuts) - 1, 2)
            if cuts[i + 1] - cuts[i] > 1e-12]


def _dash_pieces(dashes: tuple, s0: float, s1: float):
    """把 [s0, s1] 按虚线段切分，yield (a, b) 表示要画的实线段。"""
    period = sum(abs(d) for d in dashes)
    if period < 1e-12:
        yield (s0, s1)
        return

    # 起点往前退一个周期再对齐，保证跨越周期边界的段也正确
    idx = math.floor(s0 / period)
    pos = idx * period
    while pos < s1 - 1e-12:
        cur = pos
        for d in dashes:
            nxt = cur + abs(d)
            if d > 0.0:
                a = max(cur, s0)
                b = min(nxt, s1)
                if b > a:
                    yield (a, b)
            cur = nxt
            if cur >= s1:
                break
        if cur >= s1:
            break
        pos += period


def generate(polys, lines, max_segments: int = MAX_SEGMENTS,
             budget: int | None = None):
    """生成图案线，返回 [(x0, y0, x1, y1), ...]（边界坐标系）。

    Args:
        polys: 边界多边形 `[(xs, ys), ...]`；可含孔洞，绕向不限
        lines: `pattern_definition()` 的返回值列表
        max_segments: 线段上限
        budget: 可选的可变单元素列表，跨多次调用共享配额
                （块内多个 HATCH 共用一个预算，防止一个坏块拖垮整图）

    HATCH 的 52/41（角度/比例）已在文件里预变换进 `lines`，块内展开时
    由调用方先把 `polys` 变换掉，这里不参与仿射。
    """
    bounds = _bounds(polys)
    if bounds is None or not lines:
        return []

    out: list[tuple[float, float, float, float]] = []
    corners = ((bounds[0], bounds[1]), (bounds[2], bounds[1]),
               (bounds[0], bounds[3]), (bounds[2], bounds[3]))

    for defn in lines:
        ux, uy, nx, ny, bx, by, ox, oy, dashes = defn
        step = ox * nx + oy * ny
        if abs(step) < 1e-12:
            continue

        t_min = t_max = None
        for cx, cy in corners:
            t = (cx - bx) * nx + (cy - by) * ny
            if t_min is None or t < t_min:
                t_min = t
            if t_max is None or t > t_max:
                t_max = t
        k0 = int(math.floor(t_min / step)) - 1
        k1 = int(math.ceil(t_max / step)) + 1
        if k1 - k0 > MAX_LINES:
            continue                       # 图案太密：放弃这一组线

        for k in range(k0, k1 + 1):
            spans = _spans(defn, polys, k)
            if not spans:
                continue
            px0, py0 = bx + ox * k, by + oy * k
            for s0, s1 in spans:
                pieces = _dash_pieces(dashes, s0, s1) if dashes else ((s0, s1),)
                for a, b in pieces:
                    out.append((px0 + ux * a, py0 + uy * a,
                                px0 + ux * b, py0 + uy * b))
                    if len(out) >= max_segments:
                        if budget is not None:
                            budget[0] -= len(out)
                        return out

    if budget is not None:
        budget[0] -= len(out)
    return out
