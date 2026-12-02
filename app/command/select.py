"""选择：几何级命中测试 + 夹点。

═══ 为什么不能用包围盒命中 ═══
「点左边的空白，结果选中了斜线」——包围盒对斜线、圆弧、凹多段线
都是虚胖的。CAD 用户对此零容忍，因为它让「点哪里选哪个」变得不可预测。
因此候选集用空间索引粗筛（快），最终的判定必须落到真实几何距离。

═══ 为什么容差要按屏幕像素换算 ═══
固定世界容差（如 0.5 单位）在放大到 1:1 时小得点不中，在缩小看全图时
又大得选中一片。用户的心理模型是「光标周围几个像素」，所以容差必须
= 像素容差 / 缩放比例。

═══ 已删除实体必须排除 ═══
`_dead_rows` 是逻辑删除；若命中测试不排除它们，会出现「选中了一个
看不见的东西，然后移动它什么也没发生」。
"""

from __future__ import annotations

import math

import numpy as np

from .. import config

#: 拾取容差（屏幕像素）
PICK_PX = config.PICK_PX
#: 夹点大小（屏幕像素），绘制与命中都用它
GRIP_PX = config.GRIP_PX


class Selection:
    """一组被选中的实体（按句柄存，因为句柄是稳定标识）。"""

    def __init__(self) -> None:
        self.handles: list[str] = []

    def __len__(self) -> int:
        return len(self.handles)

    def __bool__(self) -> bool:
        return bool(self.handles)

    def __contains__(self, h: str) -> bool:
        return h in self.handles

    def clear(self) -> None:
        self.handles.clear()

    def set(self, handles) -> None:
        self.handles = list(dict.fromkeys(handles))

    def add(self, handles) -> None:
        for h in handles:
            if h not in self.handles:
                self.handles.append(h)

    def toggle(self, handles) -> None:
        for h in handles:
            if h in self.handles:
                self.handles.remove(h)
            else:
                self.handles.append(h)

    def describe(self) -> str:
        return f"选中 {len(self.handles)} 个" if self.handles else "未选中"


# ══════════════════════════════════════════════════════════════════
# 命中测试
# ══════════════════════════════════════════════════════════════════

def hit_test(doc, wx: float, wy: float, tol: float) -> list[str]:
    """返回光标附近（距离 ≤ tol）的实体句柄，按距离由近到远。"""
    rows = _candidate_rows(doc, wx - tol, wy - tol, wx + tol, wy + tol)
    if not rows:
        return []

    F = doc.fast
    scored: list[tuple[float, int]] = []
    for r in rows:
        d = distance_to_row(F, r, wx, wy)
        if d <= tol:
            scored.append((d, r))
    scored.sort()
    reg = doc.registry
    out = []
    for _, r in scored:
        try:
            out.append(reg.handle_of(r))
        except (IndexError, KeyError):
            continue
    return out


def hit_test_box(doc, x0: float, y0: float, x1: float, y1: float,
                 crossing: bool = False) -> list[str]:
    """框选。

    crossing=False 窗选：实体**完全**落在框内才选中
    crossing=True  交叉选：实体与框有任何接触就选中
    这与 AutoCAD 的「从左上往右下拖 = 窗选」一致。
    """
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0

    rows = _candidate_rows(doc, x0, y0, x1, y1, pad_ok=not crossing)
    if not rows:
        return []

    F = doc.fast
    aabb = F.aabb
    reg = doc.registry
    out: list[str] = []

    if not crossing:
        # 窗选看包围盒即可（完全包含 = 包围盒完全包含），比逐点判定快得多
        sel = np.array(rows, dtype=np.int64)
        box = aabb[sel]
        insider = ((box[:, 0] >= x0) & (box[:, 2] <= x1)
                   & (box[:, 1] >= y0) & (box[:, 3] <= y1))
        for r in sel[insider].tolist():
            _append_handle(out, reg, r)
        return out

    # 交叉选也必须落到几何：包围盒相交但线本身不穿过框的情形很常见
    # （斜线贴着框角），用包围盒会多选。
    for r in rows:
        if _row_touches_box(F, r, x0, y0, x1, y1):
            _append_handle(out, reg, r)
    return out


def _append_handle(out: list[str], reg, r: int) -> None:
    try:
        h = reg.handle_of(r)
    except (IndexError, KeyError):
        return
    if h not in out:
        out.append(h)


def _candidate_rows(doc, x0: float, y0: float, x1: float, y1: float,
                    pad_ok: bool = True) -> list[int]:
    """空间索引粗筛，并排除已删除的行。"""
    sp = getattr(doc, "spatial", None)
    if sp is not None:
        try:
            rows = sp.query(x0, y0, x1, y1)
        except Exception:
            rows = np.zeros(0, dtype=np.int64)
        rows = [int(r) for r in np.asarray(rows).tolist()]
    else:
        # 没有空间索引（小图或测试）：全量，靠 AABB 预筛
        aabb = doc.fast.aabb
        m = ((aabb[:, 0] <= x1) & (aabb[:, 2] >= x0)
             & (aabb[:, 1] <= y1) & (aabb[:, 3] >= y0))
        rows = np.flatnonzero(m).tolist()

    n = len(doc.fast)
    dead = doc.dead_rows
    vis = _visible_rows(doc, n)
    out = []
    for r in rows:
        if not (0 <= r < n):
            continue
        if dead and r in dead:
            continue
        if vis is not None and not vis[r]:
            continue
        out.append(r)
    return out


def _visible_rows(doc, n: int):
    """长度 n 的可见性掩码（True = 所属图层可见）；无法判定时返回 None。

    ═══ 为什么选择也必须排除隐藏图层 ═══
    关闭/冻结一个图层之后，实体不再绘制。若命中测试仍能选中它们，用户
    会「在空白处点一下，结果选中了一个看不见的东西」—— 然后移动它、
    删除它，画面上毫无反应，而数据确实被改了。这与 `_dead_rows` 必须
    排除是同一个道理（见模块头注释）。

    冻结图层同样不可见（`LayerState.visible = on and not frozen`），
    所以这里统一用 `visible` 判定，不区分两种情况。

    ═══ 为什么必须缓存 ═══
    `hit_test` 在每次点击（以及画布的悬停高亮）都会调用。走
    `F.layer_ids()` 要对 200k 的 bytes 列做一次 `np.unique` —— 实测
    十几毫秒，点击会明显发黏。而图层可见性只在用户操作图层时变，
    `LayerTable._visible_version` 正好是它的版本号：版本没变就复用。
    """
    layers = getattr(doc, "layers", None)
    reg = getattr(doc, "registry", None)
    if layers is None or reg is None or n == 0:
        return None

    version = getattr(layers, "_visible_version", None)
    cache = getattr(doc, "_vis_mask_cache", None)
    if cache is not None and cache[0] == version and cache[2] == n:
        return cache[1]

    try:
        ids = reg.layer_ids          # int32 列，已是索引，无需再 intern
        names = reg.layer_names()
        mask = layers.visibility_mask(ids, names)
    except Exception:
        return None
    if mask is None or len(mask) < n:
        return None
    mask = mask[:n]
    # 只在版本号可读时缓存；拿不到版本号（老文档对象）就每次重算，
    # 宁可慢一点也不缓存一份永远不失效的错掩码。
    if version is not None:
        doc._vis_mask_cache = (version, mask, n)
    return mask


# ══════════════════════════════════════════════════════════════════
# 点到各类型实体的距离
# ══════════════════════════════════════════════════════════════════

def distance_to_row(F, row: int, px: float, py: float) -> float:
    """点到实体的最短距离（世界单位）。不可判定的类型返回 0（保守选中）。"""
    t = _type_of(F, row)
    if t == "LINE":
        return _dist_segment(px, py,
                             float(F.p0x[row]), float(F.p0y[row]),
                             float(F.p1x[row]), float(F.p1y[row]))
    if t == "CIRCLE":
        cx, cy = float(F.p0x[row]), float(F.p0y[row])
        r = float(F.radius[row])
        return abs(math.hypot(px - cx, py - cy) - r)
    if t == "ARC":
        cx, cy = float(F.p0x[row]), float(F.p0y[row])
        r = float(F.radius[row])
        a0 = float(F.a0[row])
        a1 = float(F.a1[row])
        ang = math.degrees(math.atan2(py - cy, px - cx))
        if _angle_in_arc(ang, a0, a1):
            return abs(math.hypot(px - cx, py - cy) - r)
        # 不在扫掠范围内：距离取到两个端点的较小者
        e0 = (cx + r * math.cos(math.radians(a0)),
              cy + r * math.sin(math.radians(a0)))
        e1 = (cx + r * math.cos(math.radians(a1)),
              cy + r * math.sin(math.radians(a1)))
        return min(math.hypot(px - e0[0], py - e0[1]),
                   math.hypot(px - e1[0], py - e1[1]))
    if t == "POINT":
        return math.hypot(px - float(F.p0x[row]), py - float(F.p0y[row]))
    if t in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE"):
        return _dist_polyline(F, row, px, py, t)
    if t in ("TEXT", "MTEXT", "ATTRIB"):
        # 文字没有真实轮廓：用包围盒距离（点到盒的最近距离）
        b = F.aabb[row]
        dx = max(float(b[0]) - px, 0.0, px - float(b[2]))
        dy = max(float(b[1]) - py, 0.0, py - float(b[3]))
        return math.hypot(dx, dy)
    # 复合实体（INSERT/HATCH/SPLINE/DIMENSION）：包围盒是解析式求的，
    # 对块参照足够（用户点块就是点它的大致范围）
    b = F.aabb[row]
    dx = max(float(b[0]) - px, 0.0, px - float(b[2]))
    dy = max(float(b[1]) - py, 0.0, py - float(b[3]))
    if dx == 0.0 and dy == 0.0:
        return 0.0
    return math.hypot(dx, dy)


def _dist_segment(px, py, x0, y0, x1, y1) -> float:
    """点到线段距离。"""
    vx, vy = x1 - x0, y1 - y0
    wx, wy = px - x0, py - y0
    L2 = vx * vx + vy * vy
    if L2 <= 1e-20:
        return math.hypot(wx, wy)
    t = (wx * vx + wy * vy) / L2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (x0 + t * vx), py - (y0 + t * vy))


def _angle_in_arc(a: float, a0: float, a1: float) -> bool:
    """角度 a 是否在从 a0 逆时针到 a1 的扇区内（单位：度）。"""
    span = (a1 - a0) % 360.0
    if span < 1e-9:
        span = 360.0
    return ((a - a0) % 360.0) <= span


def _dist_polyline(F, row: int, px: float, py: float, t: str) -> float:
    """到多段线的最短距离（含凸度圆弧段）。"""
    s = int(F.poly_slot[row]) if t == "POLYLINE" else int(F.lwp_slot[row])
    if s < 0:
        return math.hypot(px - float(F.p0x[row]), py - float(F.p0y[row]))
    a, b = int(F.vert_off[s]), int(F.vert_off[s + 1])
    if b <= a:
        return math.hypot(px - float(F.p0x[row]), py - float(F.p0y[row]))

    xs = F.vert_x[a:b].tolist()
    ys = F.vert_y[a:b].tolist()
    bs = F.vert_b[a:b].tolist() if F.vert_b is not None else [0.0] * (b - a)
    closed = bool(F.vert_closed[s]) if F.vert_closed is not None else False

    n = len(xs)
    best = float("inf")
    seg_n = n if closed else n - 1
    for i in range(seg_n):
        j = (i + 1) % n
        bulge = bs[i]
        if abs(bulge) < 1e-12:
            d = _dist_segment(px, py, xs[i], ys[i], xs[j], ys[j])
        else:
            d = _dist_bulge_arc(px, py, xs[i], ys[i], xs[j], ys[j], bulge)
        if d < best:
            best = d
    return best


def _dist_bulge_arc(px, py, x0, y0, x1, y1, bulge: float) -> float:
    """到凸度圆弧段的距离。凸度为 0 时退化为线段。"""
    from ..kernel.aabb import bulge_center

    got = bulge_center((x0, y0), (x1, y1), bulge)
    if got is None:
        return _dist_segment(px, py, x0, y0, x1, y1)
    cx, cy, r, a0, span = got
    ang = math.atan2(py - cy, px - cx)
    # 判断是否落在弧段内（span 可正可负）
    d = (ang - a0) % (2 * math.pi) if span > 0 else (a0 - ang) % (2 * math.pi)
    if d <= abs(span):
        return abs(math.hypot(px - cx, py - cy) - r)
    e0 = (cx + r * math.cos(a0), cy + r * math.sin(a0))
    e1 = (cx + r * math.cos(a0 + span), cy + r * math.sin(a0 + span))
    return min(math.hypot(px - e0[0], py - e0[1]),
               math.hypot(px - e1[0], py - e1[1]))


def _row_touches_box(F, row: int, x0: float, y0: float,
                     x1: float, y1: float) -> bool:
    """交叉选判定：实体是否与矩形有接触。"""
    t = _type_of(F, row)
    if t == "LINE":
        ex0, ey0 = float(F.p0x[row]), float(F.p0y[row])
        ex1, ey1 = float(F.p1x[row]), float(F.p1y[row])
        if _pt_in_box(ex0, ey0, x0, y0, x1, y1) or \
           _pt_in_box(ex1, ey1, x0, y0, x1, y1):
            return True
        # 与四条边相交
        for a, b, c, d in ((x0, y0, x1, y0), (x1, y0, x1, y1),
                           (x1, y1, x0, y1), (x0, y1, x0, y0)):
            if _seg_intersect(ex0, ey0, ex1, ey1, a, b, c, d):
                return True
        return False

    if t in ("CIRCLE", "ARC"):
        cx, cy = float(F.p0x[row]), float(F.p0y[row])
        r = float(F.radius[row])
        # 圆与矩形相交的充要条件：
        #   圆心到矩形的**最近**距离 ≤ r（圆伸到矩形所在区域）
        #   **且**到矩形的**最远**距离 ≥ r（否则整个圆在框内）
        # 少任何一个条件都会误判：只判最近 → 「框在圆内部」也选中；
        # 只判最远 → 「圆完全包含框」漏选。
        near = math.hypot(max(x0 - cx, 0.0, cx - x1),
                          max(y0 - cy, 0.0, cy - y1))
        far = math.hypot(max(abs(cx - x0), abs(cx - x1)),
                         max(abs(cy - y0), abs(cy - y1)))
        if not (near <= r <= far):
            return False
        if t == "CIRCLE":
            return True
        # 圆弧：还要落到扫掠范围内，采样 24 点足够（交叉选不需要像素精度）
        for k in range(25):
            a = math.radians(float(F.a0[row])
                             + (float(F.a1[row]) - float(F.a0[row])) * k / 24.0)
            if _pt_in_box(cx + r * math.cos(a), cy + r * math.sin(a),
                          x0, y0, x1, y1):
                return True
        return False

    if t in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE"):
        s = (int(F.poly_slot[row]) if t == "POLYLINE"
             else int(F.lwp_slot[row]))
        if s < 0:
            return _pt_in_box(float(F.p0x[row]), float(F.p0y[row]),
                              x0, y0, x1, y1)
        a, b = int(F.vert_off[s]), int(F.vert_off[s + 1])
        if b <= a:
            return False
        for x, y in zip(F.vert_x[a:b].tolist(), F.vert_y[a:b].tolist()):
            if _pt_in_box(x, y, x0, y0, x1, y1):
                return True
        # 连续段穿框
        n = b - a
        xs = F.vert_x[a:b].tolist()
        ys = F.vert_y[a:b].tolist()
        closed = bool(F.vert_closed[s]) if F.vert_closed is not None else False
        seg_n = n if closed else n - 1
        for i in range(seg_n):
            j = (i + 1) % n
            for ea, eb, ec, ed in ((x0, y0, x1, y0), (x1, y0, x1, y1),
                                   (x1, y1, x0, y1), (x0, y1, x0, y0)):
                if _seg_intersect(xs[i], ys[i], xs[j], ys[j],
                                  ea, eb, ec, ed):
                    return True
        return False

    # 其它（文字/复合实体/点）：包围盒相交即算
    bb = F.aabb[row]
    return not (float(bb[2]) < x0 or float(bb[0]) > x1
                or float(bb[3]) < y0 or float(bb[1]) > y1)


def _pt_in_box(x, y, x0, y0, x1, y1) -> bool:
    return x0 <= x <= x1 and y0 <= y <= y1


def _seg_intersect(ax, ay, bx, by, cx, cy, dx, dy) -> bool:
    """两条线段是否相交（含端点接触）。"""
    def cr(ox, oy, px, py, qx, qy):
        return (px - ox) * (qy - oy) - (py - oy) * (qx - ox)
    d1 = cr(cx, cy, dx, dy, ax, ay)
    d2 = cr(cx, cy, dx, dy, bx, by)
    d3 = cr(ax, ay, bx, by, cx, cy)
    d4 = cr(ax, ay, bx, by, dx, dy)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return True
    # 共线/端点接触
    def on(p, q, r):
        return (min(p[0], r[0]) - 1e-12 <= q[0] <= max(p[0], r[0]) + 1e-12
                and min(p[1], r[1]) - 1e-12 <= q[1] <= max(p[1], r[1]) + 1e-12)
    if abs(d1) < 1e-12 and on((cx, cy), (ax, ay), (dx, dy)):
        return True
    if abs(d2) < 1e-12 and on((cx, cy), (bx, by), (dx, dy)):
        return True
    if abs(d3) < 1e-12 and on((ax, ay), (cx, cy), (bx, by)):
        return True
    if abs(d4) < 1e-12 and on((ax, ay), (dx, dy), (bx, by)):
        return True
    return False


def _type_of(F, row: int) -> str:
    t = F.types[row]
    return t.decode("ascii", "replace").strip() if isinstance(t, bytes) else str(t)


# ══════════════════════════════════════════════════════════════════
# 夹点
# ══════════════════════════════════════════════════════════════════

def grip_points(doc, handle: str) -> list[tuple[int, float, float]]:
    """取实体的夹点：[(夹点索引, x, y)]。

    索引是「第几个夹点」，命令层据此决定移动哪个几何量：
        LINE   0=起点 1=终点 2=中点
        CIRCLE 0=圆心 1..4=四象限点
        ARC    0=圆心 1=起点 2=终点
        PL     0..n-1=各顶点
    """
    F = doc.fast
    try:
        row = doc.registry.row_of(handle)
    except (KeyError, IndexError):
        return []
    t = _type_of(F, row)

    if t == "LINE":
        x0, y0 = float(F.p0x[row]), float(F.p0y[row])
        x1, y1 = float(F.p1x[row]), float(F.p1y[row])
        return [(0, x0, y0), (1, x1, y1), (2, (x0 + x1) * 0.5, (y0 + y1) * 0.5)]

    if t == "CIRCLE":
        x, y = float(F.p0x[row]), float(F.p0y[row])
        r = float(F.radius[row])
        return [(0, x, y), (1, x + r, y), (2, x, y + r),
                (3, x - r, y), (4, x, y - r)]

    if t == "ARC":
        x, y = float(F.p0x[row]), float(F.p0y[row])
        r = float(F.radius[row])
        out = [(0, x, y)]
        for k, ang in enumerate((float(F.a0[row]), float(F.a1[row])), 1):
            out.append((k, x + r * math.cos(math.radians(ang)),
                        y + r * math.sin(math.radians(ang))))
        return out

    if t == "POINT":
        return [(0, float(F.p0x[row]), float(F.p0y[row]))]

    if t in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE"):
        s = (int(F.poly_slot[row]) if t == "POLYLINE"
             else int(F.lwp_slot[row]))
        if s < 0:
            return []
        a, b = int(F.vert_off[s]), int(F.vert_off[s + 1])
        return [(k, x, y) for k, (x, y)
                in enumerate(zip(F.vert_x[a:b].tolist(),
                                 F.vert_y[a:b].tolist()))]

    if t in ("TEXT", "MTEXT", "ATTRIB"):
        x, y = float(F.p0x[row]), float(F.p0y[row])
        return [(0, x, y)]

    # 复合实体：只给包围盒中心一个夹点（不做子图元级编辑）
    bb = F.aabb[row]
    return [(0, (float(bb[0]) + float(bb[2])) * 0.5,
             (float(bb[1]) + float(bb[3])) * 0.5)]


def grip_hit(doc, handles, wx: float, wy: float, tol: float):
    """找光标下最近的夹点：返回 (handle, grip_index) 或 None。"""
    best = None
    best_d = tol
    for h in handles:
        for gi, gx, gy in grip_points(doc, h):
            d = math.hypot(gx - wx, gy - wy)
            if d <= best_d:
                best_d = d
                best = (h, gi)
    return best
