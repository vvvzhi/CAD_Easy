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


# ══════════════════════════════════════════════════════════════════
# 凸度段控制点预计算（P-2b）
# ══════════════════════════════════════════════════════════════════
#
# `_bulge_to` 每次发射都要重算整套解析几何（atan2/hypot/tan/ceil + 每段
# 的 cos/sin）。这些量与「视口/缩放/帧」无关，随图纸不变，属于典型的
# 「同一份数学被每一帧重复算」。这里在构建瓦片前一次性算完，发射期只
# 剩下 `cubicTo(QPointF…)` —— 也就是真正写进 path 的动作本身。
#
# ═══ 必须与 `_bulge_to` 逐位一致 ═══
# 本函数用同一套公式与同一分段数 `n_seg = ceil(|θ|/(π/2))` 向量化实现。
# 实测在 200k 基准（5 万个凸度段）上与 Python `math` 版本 **max diff = 0**
# （numpy 的 arctan/hypot/tan 在本机与 libm 逐位相同）。若某平台不一致，
# 差异也只在最后 1 ulp，不会改变 8 位抗锯齿像素；但 tests/test_fast_render
# 的 MAE=0 是硬判据，改动后必须重跑。
#
# ═══ 存储布局 ═══
# bseg_off 长度 = 顶点数 + 1（按「顶点 j 出发的那一段」做 CSR）；
# bseg_cp 形状 (总子段数, 6) = c1x, c1y, c2x, c2y, qx, qy。
# 基准文件 5 万段 ≈ 2.4MB，符合报告预估。编辑后调用方把两者置 None，
# 发射期自动回退到 `_bulge_to`，正确性不受影响（仅那一帧慢一点）。


def _next_for_slots(vert_off: np.ndarray, vert_closed) -> np.ndarray:
    """顶点 j → 该凸度段的下一个顶点；-1 表示 j 是槽末且不闭合。

    闭合槽的末顶点回卷到槽首，与 `_bulge_to` 的 `(k+1) % n` 一致。
    空槽必须跳过：否则 `ends = off[k+1]-1` 会指向前一槽的末顶点，
    把一条本不该闭合的段误标成回卷。
    """
    n_vert = int(vert_off[-1])
    if n_vert == 0:
        return np.zeros(0, dtype=np.int64)
    nxt = np.arange(1, n_vert + 1, dtype=np.int64)
    starts = vert_off[:-1]
    ends = vert_off[1:] - 1
    has = vert_off[1:] > vert_off[:-1]
    nxt[ends[has]] = -1
    if vert_closed is not None:
        closed = np.asarray(vert_closed, dtype=bool)
        if closed.size:
            ce = ends[has][closed[has]]
            cs = starts[has][closed[has]]
            nxt[ce] = cs
    return nxt


def _next_for_groups(p_off: np.ndarray) -> np.ndarray:
    """子图元顶点池：组内 j → j+1，组末为 -1（子图元不处理闭合回卷）。

    `fast_sub.emit_sub_row` 的 SUB_POLY 只画 `n-1` 段、闭合交给
    `closeSubpath()`，因此最后一段的凸度本来就不参与绘制。
    """
    n_vert = int(p_off[-1])
    if n_vert == 0:
        return np.zeros(0, dtype=np.int64)
    nxt = np.arange(1, n_vert + 1, dtype=np.int64)
    ends = p_off[1:] - 1
    has = p_off[1:] > p_off[:-1]
    nxt[ends[has]] = -1
    return nxt


def _bulge_tables(xs: np.ndarray, ys: np.ndarray, bs: np.ndarray,
                  nxt: np.ndarray):
    """按 `nxt` 生成 (bseg_off, bseg_cp)；无凸度/零弦的段留空区间。"""
    n_vert = int(xs.size)
    n_seg_all = np.zeros(n_vert, dtype=np.int64)
    if n_vert == 0:
        return np.zeros(1, dtype=np.int64), np.zeros((0, 6), dtype=np.float64)

    valid = nxt >= 0
    if not valid.any():
        return np.zeros(n_vert + 1, dtype=np.int64), \
            np.zeros((0, 6), dtype=np.float64)

    x1 = np.zeros(n_vert, dtype=np.float64)
    y1 = np.zeros(n_vert, dtype=np.float64)
    x1[valid] = xs[nxt[valid]]
    y1[valid] = ys[nxt[valid]]

    # 与发射期 `if abs(b) < 1e-12: lineTo else: _bulge_to` 完全同界
    seg_valid = valid & (np.abs(bs) >= 1e-12)
    chord = np.hypot(x1 - xs, y1 - ys)
    seg_valid &= chord >= 1e-12
    idx = np.flatnonzero(seg_valid)
    if idx.size == 0:
        return np.zeros(n_vert + 1, dtype=np.int64), \
            np.zeros((0, 6), dtype=np.float64)

    b = bs[idx]
    xa, ya = xs[idx], ys[idx]
    xb, yb = x1[idx], y1[idx]
    ch = chord[idx]

    theta = 4.0 * np.arctan(b)
    ab = np.abs(b)
    r = ch * (1.0 + b * b) / (4.0 * ab)
    off = ch * (1.0 - b * b) / (4.0 * b)
    ux = -(yb - ya) / ch
    uy = (xb - xa) / ch
    cx = (xa + xb) * 0.5 + ux * off
    cy = (ya + yb) * 0.5 + uy * off
    a_start = np.arctan2(ya - cy, xa - cx)
    n_seg = np.maximum(
        1, np.ceil(np.abs(theta) / (math.pi / 2.0)).astype(np.int64))
    step = theta / n_seg
    kk = (4.0 / 3.0) * np.tan(step / 4.0)

    n_seg_all[idx] = n_seg
    bseg_off = np.concatenate(
        [np.zeros(1, dtype=np.int64), np.cumsum(n_seg_all)])

    total = int(n_seg.sum())
    rep = np.repeat(idx, n_seg)                 # 每个子段所属的原顶点
    pos = np.repeat(np.arange(idx.size, dtype=np.int64), n_seg)
    segno = np.arange(total, dtype=np.int64) - bseg_off[rep]
    ang = a_start[pos] + segno * step[pos]
    na = ang + step[pos]
    rr = r[pos]
    kr = kk[pos] * rr
    cxx, cyy = cx[pos], cy[pos]
    qx = cxx + rr * np.cos(na)
    qy = cyy + rr * np.sin(na)
    c1x = cxx + rr * np.cos(ang) - kr * np.sin(ang)
    c1y = cyy + rr * np.sin(ang) + kr * np.cos(ang)
    c2x = qx + kr * np.sin(na)
    c2y = qy - kr * np.cos(na)
    # 原实现第一段用**顶点原值**作起点（而非 cx+r·cos(a_start)），
    # 两者数学等价但浮点可能差 1 ulp；为逐位一致这里显式覆盖。
    first = segno == 0
    c1x[first] = xa[pos[first]] - kr[first] * np.sin(ang[first])
    c1y[first] = ya[pos[first]] + kr[first] * np.cos(ang[first])

    cp = np.empty((total, 6), dtype=np.float64)
    cp[:, 0] = c1x
    cp[:, 1] = c1y
    cp[:, 2] = c2x
    cp[:, 3] = c2y
    cp[:, 4] = qx
    cp[:, 5] = qy
    return bseg_off, cp


def build_bulge_cache(F) -> None:
    """为整张实体表预计算凸度控制点，写入 `F.bseg_off/bseg_cp`。"""
    vx = getattr(F, "vert_x", None)
    vo = getattr(F, "vert_off", None)
    if vx is None or vo is None or vx.size == 0:
        F.bseg_off = None
        F.bseg_cp = None
        return
    nxt = _next_for_slots(vo, getattr(F, "vert_closed", None))
    F.bseg_off, F.bseg_cp = _bulge_tables(
        vx, F.vert_y, F.vert_b, nxt)


def build_sub_bulge_cache(S) -> None:
    """为子图元顶点池预计算凸度控制点，写入 `S.bseg_off/bseg_cp`。"""
    px = getattr(S, "px", None)
    po = getattr(S, "p_off", None)
    if px is None or po is None or px.size == 0:
        S.bseg_off = None
        S.bseg_cp = None
        return
    nxt = _next_for_groups(po)
    S.bseg_off, S.bseg_cp = _bulge_tables(
        px, S.py, S.pb, nxt)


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
        # P-2b：控制点在 build 时一次算好；编辑后置 None，回退解析式。
        bseg_off = getattr(F, "bseg_off", None)
        bseg_cp = getattr(F, "bseg_cp", None)
        use_cache = (bseg_off is not None and bseg_cp is not None
                     and int(bseg_off.size) >= int(vx.size) + 1)
        for k in range(count):
            j = s + k
            x0, y0 = vx[j], vy[j]
            nj = s + (k + 1) % n
            x1, y1 = vx[nj], vy[nj]
            b = vb[j]
            if abs(b) < 1e-12:
                path.lineTo(x1, y1)
            elif use_cache:
                a, e = int(bseg_off[j]), int(bseg_off[j + 1])
                # a == e 对应零弦：`_bulge_to` 同样什么都不画。
                for m in range(a, e):
                    c = bseg_cp[m]
                    path.cubicTo(QPointF(c[0], c[1]),
                                 QPointF(c[2], c[3]),
                                 QPointF(c[4], c[5]))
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
