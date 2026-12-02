"""捕捉引擎：光标附近的几何特征点（端点/中点/圆心/交点…）。

═══ 一条硬约束：P5 ≤5ms/帧 ═══
捕捉在**每次鼠标移动**时都要跑。200k 图纸上不能用「遍历所有实体」，
因此先用空间索引（R-tree）粗筛出光标附近一个小方框内的实体，
再只对这些实体算特征点。实测候选通常 0–40 个。

═══ 为什么必须「优先级优先、距离次之」 ═══
若按距离排序，「最近点」永远赢——它到光标的距离按定义就是最短的。
于是「点一条线的端点」永远吸附到线上的垂足，端点捕捉形同虚设。
CAD 的实际语义是「在**已启用的捕捉模式**之间按固定优先级裁决」，
优先级见 `config.SNAP_PRIORITY`。距离只用来在同一模式下挑最近的一个。

═══ 为什么「最近点」默认关闭 ═══
`nearest` 的候选点总是存在（任何实体任何位置都有），开着它会让
「明明想选端点，却吸到线上任意一点」成为常态。AutoCAD 同样默认关闭。

═══ 交点必须有上限 ═══
两两求交是 O(n²)。`config.SNAP_MAX_INTERSECTION_CANDIDATES` 之外的
候选只算端点级——宁可少给一个交点，也不能让一次鼠标移动卡住。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

import numpy as np

from .. import config
from ..kernel.aabb import bulge_center

# ---------------------------------------------------------------- 类型名

ENDPOINT = "endpoint"
INTERSECTION = "intersection"
MIDPOINT = "midpoint"
CENTER = "center"
QUADRANT = "quadrant"
PERPENDICULAR = "perpendicular"
TANGENT = "tangent"
NEAREST = "nearest"
GRID = "grid"

#: 显示用的中文标签
LABEL = {
    ENDPOINT: "端点",
    INTERSECTION: "交点",
    MIDPOINT: "中点",
    CENTER: "圆心",
    QUADRANT: "象限点",
    PERPENDICULAR: "垂足",
    TANGENT: "切点",
    NEAREST: "最近点",
    GRID: "栅格",
}

#: 默认启用的捕捉模式。`nearest`/`tangent` 默认关闭（见模块 docstring），
#: 栅格由画布按「栅格显示 + 用户显式开启」决定。
DEFAULT_TYPES = frozenset({
    ENDPOINT, INTERSECTION, MIDPOINT, CENTER, QUADRANT, PERPENDICULAR,
})

#: 候选实体绝对上限。`_candidates` 先按「AABB 到光标距离」自然截止
#: （超出容差的不算），这是兜底：200k 实体全挤在一处时仍要守住帧预算。
#:
#: 为什么是 256 而不是 32：实测 200k 图纸缩到全图时，12px 半径对应的
#: 世界容差有 300 单位，自然截止后有 127–134 个候选——真实图纸就是这样。
#: 上限取 32 会把大部分候选截掉，用户点图的远端就捕不到东西。扫描实测
#: （n=候选数 → 特征点 + 交点）：
#:     16 → 0.22 + 1.57 ms    128 → 0.80 + 2.06 ms
#:     32 → 0.25 + 2.07 ms    200 → 0.95 + 2.12 ms
#: 到 200 仍在 P5 预算内，256 留出余量。
_MAX_CANDIDATE_ROWS = 256
#: 单个实体允许贡献的特征点上限（防止一条超长多段线拖慢整帧）
_MAX_POINTS_PER_ROW = 400
#: 两两求交的候选上限。超过这个数就只算端点级：n 个候选是 O(n²)
#: 对比较，128 个候选已有 8000 对——交点只是锦上添花，不值得为它
#: 冒超帧的风险。实测 128 个候选时交点阶段约 2.1ms，已接近 P5 预算。
_MAX_PAIR_COUNT = 400
#: 一对实体最多比较多少段（多段线 × 多段线）
_MAX_SEG_PAIRS = 4000
#: 交点阶段的墙钟预算（毫秒）。计数器防不住「每次很便宜但次数极多」：
#: 两条各 2000 段的多段线一对就是 400 万次组合。墙钟预算才是硬护栏。
_INTERSECTION_BUDGET_MS = 2.0
#: 参与两两求交的候选行上限。缩到全图时 12px 半径可能圈进上百个实体，
#: 此时两两求交没有意义（画面上一像素一个实体），只留端点级更快更准。
_MAX_INTERSECTION_ROWS = 64


@dataclass(slots=True)
class Snap:
    """一个捕捉结果。`dist_px` 是屏幕距离，用于显示与排序。"""

    kind: str
    x: float
    y: float
    handle: str
    dist_px: float

    @property
    def label(self) -> str:
        return LABEL.get(self.kind, self.kind)


class SnapEngine:
    """捕捉查询。无状态（除统计量），可跨文档复用。"""

    def __init__(self) -> None:
        self.types: set[str] = set(DEFAULT_TYPES)
        #: 是否允许栅格捕捉（由画布控制，栅格关闭时不该吸到看不见的点）
        self.grid_snap = False
        #: 最近一次查询耗时（毫秒），供状态栏/基准使用
        self.last_ms = 0.0
        self.last_candidates = 0

    # ------------------------------------------------------------ 配置

    def toggle(self, kind: str) -> bool:
        """开关一种捕捉模式，返回切换后的状态。"""
        if kind in self.types:
            self.types.discard(kind)
            return False
        self.types.add(kind)
        return True

    # ------------------------------------------------------------ 入口

    def query(self, doc, wx: float, wy: float, tol_px: float,
              scale: float, base: tuple[float, float] | None = None,
              grid_step: float = 0.0, kinds: np.ndarray | None = None
              ) -> Snap | None:
        """返回光标 (wx, wy) 附近最合适的捕捉点；没有则 None。

        tol_px    捕捉半径（屏幕像素，取 `config.SNAP_PIXEL_RADIUS`）
        scale     当前缩放（像素/世界单位），用于把像素半径换成世界半径
        base      基准点（当前绘图的上一个点），垂足/切点需要它
        grid_step 栅格步长（世界单位）；0 表示不做栅格捕捉
        kinds     类型码数组。画布已缓存这一列（`Canvas._kinds_cache`），
                  传进来可省掉每帧 50ms 的 `_fast_kinds` 全数组比较。
        """
        t0 = time.perf_counter()
        self.last_candidates = 0
        if doc is None or scale <= 0.0:
            self.last_ms = (time.perf_counter() - t0) * 1000
            return None
        F = getattr(doc, "fast", None)
        if F is None:
            self.last_ms = (time.perf_counter() - t0) * 1000
            return None

        tol = tol_px / scale

        # ---- 栅格：只看一个点，但它优先级最低，先算出来备用 ----
        grid = None
        if grid_step > 0.0 and GRID in self.types:
            gx = round(wx / grid_step) * grid_step
            gy = round(wy / grid_step) * grid_step
            d = math.hypot(gx - wx, gy - wy)
            if d <= tol:
                grid = Snap(GRID, gx, gy, "", d * scale)

        rows = self._candidates(doc, wx - tol, wy - tol, wx + tol, wy + tol,
                                wx, wy, tol)
        self.last_candidates = len(rows)
        if not rows:
            self.last_ms = (time.perf_counter() - t0) * 1000
            return grid

        if kinds is None:
            kinds = _kind_codes(F)
        reg = getattr(doc, "registry", None)
        # 优先级表与启用集合提到闭包外：一次查询里 consider 会被调几百次。
        # 实测 3040 次 `config.SNAP_PRIORITY.get` 要 2ms 以上——单这一项就
        # 吃掉 P5 预算的 40%。
        prio = config.SNAP_PRIORITY
        tol2 = tol * tol
        active = self.types
        best: Snap | None = None
        best_key: tuple[int, float] = (1 << 30, math.inf)

        def consider(kind: str, x: float, y: float, row: int) -> None:
            nonlocal best, best_key
            if kind not in active:
                return
            dx = x - wx
            dy = y - wy
            d2 = dx * dx + dy * dy
            # 容差判断用平方距离：省掉每个点一次 sqrt
            if d2 > tol2:
                return
            pr = prio.get(kind, 99)
            if pr > best_key[0]:
                return              # 优先级已不可能胜出，连 sqrt 都不必算
            d = math.sqrt(d2)
            key = (pr, d)
            if key >= best_key:
                return
            h = ""
            if reg is not None:
                try:
                    h = reg.handle_of(row)
                except (IndexError, KeyError):
                    h = ""
            best_key = key
            best = Snap(kind, x, y, h, d * scale)

        # ---- ① 实体自身的特征点（端点/中点/圆心/象限点）----
        for r in rows:
            for kind, x, y in _exact_points(F, r, int(kinds[r])
                                            if r < kinds.size else -1):
                consider(kind, x, y, r)
            # 精确命中（距离 0）才提前收工；仅仅「有端点」还不够——
            # 别的行可能有更近的端点，同优先级下距离才是裁决依据。
            if best_key[1] <= 0.0:
                break

        # ---- ② 交点 ----
        # 交点优先于中点，所以「已有端点命中」不代表可以跳过：端点优先级
        # 更高，交点本来也赢不了。这里只在还没有更高优先级结果时才开算。
        if (INTERSECTION in self.types
                and len(rows) <= config.SNAP_MAX_INTERSECTION_CANDIDATES
                and len(rows) <= _MAX_INTERSECTION_ROWS
                and best_key[0] > config.SNAP_PRIORITY[INTERSECTION]):
            deadline = t0 + _INTERSECTION_BUDGET_MS / 1000.0
            for r1, r2, x, y in _pairs_intersections(F, rows, kinds,
                                                     tol, wx, wy, deadline):
                consider(INTERSECTION, x, y, r1)

        # ---- ③ 垂足 / 切点（需要基准点）----
        if base is not None:
            bx, by = base
            need_perp = (PERPENDICULAR in self.types
                         and best_key[0] > config.SNAP_PRIORITY[PERPENDICULAR])
            need_tan = (TANGENT in self.types
                        and best_key[0] > config.SNAP_PRIORITY[TANGENT])
            if need_perp or need_tan:
                for r in rows:
                    k = int(kinds[r]) if r < kinds.size else -1
                    if need_perp:
                        got = _perpendicular_point(F, r, k, bx, by)
                        if got is not None:
                            consider(PERPENDICULAR, got[0], got[1], r)
                    if need_tan:
                        for tx, ty in _tangent_points(F, r, k, bx, by):
                            consider(TANGENT, tx, ty, r)

        # ---- ④ 最近点 ----
        if NEAREST in self.types and best_key[0] > config.SNAP_PRIORITY[NEAREST]:
            for r in rows:
                k = int(kinds[r]) if r < kinds.size else -1
                got = _nearest_point(F, r, k, wx, wy)
                if got is not None:
                    consider(NEAREST, got[0], got[1], r)

        self.last_ms = (time.perf_counter() - t0) * 1000
        if best is not None:
            return best
        return grid

    # ------------------------------------------------------------ 候选

    def _candidates(self, doc, x0, y0, x1, y1, wx, wy,
                    tol: float) -> list[int]:
        """空间索引粗筛 + 按 AABB 距光标距离排序 + 自然截断。

        ═══ 为什么按 AABB 距离排序，而不是包围盒中心距 ═══
        一条横穿整张图的长线，中心可能远在几万单位外，但线身就在光标底下。
        按中心距排序会把它排到很后面甚至截掉，于是「点这条线的端点」捕不
        到——而它明明是最近的实体。AABB 到点的距离 = 各轴「到区间的距离」
        的范数，长条实体算出来正好接近真实距离。

        ═══ 为什么可以安全截断 ═══
        实体上任意一点都落在它的 AABB 内，所以「点到实体的距离 >= 点到
        AABB 的距离」。若某实体的 AABB 距离已超过捕捉容差 `tol`，它**不
        可能**贡献任何落在容差内的特征点。按距离升序排好后，第一个超差的
        位置就是天然截止点——既不漏近的，也不白算远的。
        """
        sp = getattr(doc, "spatial", None)
        if sp is not None:
            try:
                raw = sp.query(x0, y0, x1, y1)
            except Exception:
                raw = ()
            rows = np.asarray(raw).astype(np.int64, copy=False).ravel()
        else:
            aabb = doc.fast.aabb
            m = ((aabb[:, 0] <= x1) & (aabb[:, 2] >= x0)
                 & (aabb[:, 1] <= y1) & (aabb[:, 3] >= y0))
            rows = np.flatnonzero(m)

        n = len(doc.fast)
        if rows.size:
            rows = rows[(rows >= 0) & (rows < n)]
        if rows.size and doc.dead_rows:
            # 用空间索引里的缓存数组：`doc.dead_rows` 是 set，每次调用
            # `np.fromiter(dead, ...)` 重建 100k int64 要 7ms，而这是捕捉
            # 热路径——鼠标每动一次就付一次（P-5）。`dead_array()` 只在
            # 删除集真的变了之后重建。
            sp = getattr(doc, "spatial", None)
            if sp is not None:
                dead_arr = sp.dead_array()
            else:
                dead = doc.dead_rows
                dead_arr = np.fromiter(dead, dtype=np.int64, count=len(dead))
            if dead_arr.size:
                rows = rows[~np.isin(rows, dead_arr)]
        if rows.size <= 1:
            return rows.tolist()

        ab = doc.fast.aabb[rows]
        # 点到 AABB 的距离（各轴「到区间距离」的欧氏范数）
        dx = np.maximum(np.maximum(ab[:, 0] - wx, wx - ab[:, 2]), 0.0)
        dy = np.maximum(np.maximum(ab[:, 1] - wy, wy - ab[:, 3]), 0.0)
        d2 = dx * dx + dy * dy

        # 候选极多时先做部分选择再排序：200k 全堆一处时 argsort 要 26ms，
        # argpartition 只要 10ms，而我们最终也只会留下最近的一小批。
        if rows.size > _MAX_CANDIDATE_ROWS * 4:
            sel = np.argpartition(d2, _MAX_CANDIDATE_ROWS - 1)[
                :_MAX_CANDIDATE_ROWS]
            rows = rows[sel]
            d2 = d2[sel]

        order = np.argsort(d2, kind="stable")
        rows = rows[order]
        d2 = d2[order]

        # 自然截止：AABB 已超出容差的实体不可能贡献容差内的特征点
        keep = int(np.searchsorted(d2, tol * tol, side="right"))
        if keep <= 0:
            return []
        # 绝对上限兜底：200k 实体全堆在一处时仍要守住帧预算。
        # 此时按距离取最近的一批，用户点的本来也是最近的那些。
        return rows[:min(keep, _MAX_CANDIDATE_ROWS)].tolist()


# ══════════════════════════════════════════════════════════════════
# 类型与常量
# ══════════════════════════════════════════════════════════════════

#: 与 `pipeline._fast_kinds` 的类型码一致（0=LINE 1=CIRCLE 2=ARC 3=POINT
#: 4=LWPOLYLINE 5=TEXT 6=POLYLINE 7=SOLID 8=ELLIPSE 10=复合实体）
_KIND_CACHE: dict[int, np.ndarray] = {}


def _kind_codes(F) -> np.ndarray:
    """类型码数组（按数组对象缓存）。

    每次鼠标移动都重新 `_fast_kinds` 等于每帧多花 50ms，必须缓存。
    用 `id()` + 长度做键：编辑后 `types` 数组会被替换或变长。
    """
    key = (id(F.types), F.types.size)
    got = _KIND_CACHE.get(key)
    if got is None:
        from ..render.pipeline import _fast_kinds

        got = _fast_kinds(F.types)
        # 只留最近两代，避免长期占用
        if len(_KIND_CACHE) > 4:
            _KIND_CACHE.clear()
        _KIND_CACHE[key] = got
    return got


# ══════════════════════════════════════════════════════════════════
# 特征点
# ══════════════════════════════════════════════════════════════════

def _exact_points(F, row: int, kind: int):
    """枚举一个实体的特征点：yield (kind, x, y)。"""
    k = kind
    if k == 0:                                        # LINE
        x0 = float(F.p0x[row]); y0 = float(F.p0y[row])
        x1 = float(F.p1x[row]); y1 = float(F.p1y[row])
        yield ENDPOINT, x0, y0
        yield ENDPOINT, x1, y1
        yield MIDPOINT, (x0 + x1) * 0.5, (y0 + y1) * 0.5
        return

    if k in (1, 2):                                   # CIRCLE / ARC
        cx = float(F.p0x[row]); cy = float(F.p0y[row])
        r = abs(float(F.radius[row]))
        yield CENTER, cx, cy
        if r <= 1e-12:
            return
        if k == 1:
            for ang in (0.0, 90.0, 180.0, 270.0):
                a = math.radians(ang)
                yield QUADRANT, cx + r * math.cos(a), cy + r * math.sin(a)
            return
        a0 = float(F.a0[row]); a1 = float(F.a1[row])
        span = (a1 - a0) % 360.0
        if span < 1e-9:
            span = 360.0
        for ang in (a0, a0 + span):
            a = math.radians(ang)
            yield ENDPOINT, cx + r * math.cos(a), cy + r * math.sin(a)
        a = math.radians(a0 + span * 0.5)
        yield MIDPOINT, cx + r * math.cos(a), cy + r * math.sin(a)
        for ang in (0.0, 90.0, 180.0, 270.0):
            if ((ang - a0) % 360.0) <= span:
                a = math.radians(ang)
                yield QUADRANT, cx + r * math.cos(a), cy + r * math.sin(a)
        return

    if k == 3:                                        # POINT
        yield ENDPOINT, float(F.p0x[row]), float(F.p0y[row])
        return

    if k in (4, 6, 7):                                # 多段线/填充
        slot_col = F.lwp_slot if k == 4 else F.poly_slot
        slot = int(slot_col[row])
        if slot < 0:
            return
        a, b = int(F.vert_off[slot]), int(F.vert_off[slot + 1])
        if b <= a:
            return
        xs = F.vert_x[a:b].tolist()
        ys = F.vert_y[a:b].tolist()
        bs = F.vert_b[a:b].tolist() if F.vert_b is not None else [0.0] * (b - a)
        closed = bool(F.vert_closed[slot]) if F.vert_closed is not None else False
        n = len(xs)
        for i in range(min(n, _MAX_POINTS_PER_ROW)):
            yield ENDPOINT, xs[i], ys[i]
        seg_n = n if closed else n - 1
        for i in range(min(seg_n, _MAX_POINTS_PER_ROW)):
            j = (i + 1) % n
            bulge = bs[i]
            if abs(bulge) < 1e-12:
                yield MIDPOINT, (xs[i] + xs[j]) * 0.5, (ys[i] + ys[j]) * 0.5
            else:
                got = bulge_center((xs[i], ys[i]), (xs[j], ys[j]), bulge)
                if got is None:
                    yield MIDPOINT, (xs[i] + xs[j]) * 0.5, (ys[i] + ys[j]) * 0.5
                else:
                    cx, cy, r, ca0, cspan = got
                    a = ca0 + cspan * 0.5
                    yield MIDPOINT, cx + r * math.cos(a), cy + r * math.sin(a)
        return

    if k == 8:                                        # ELLIPSE
        # 字段含义（见 fast_geom._emit_ellipse）：
        #   p0 = 中心；p1 = **主轴向量的相对端点** (dx, dy)；radius = 短长轴比
        #   a0 / a1 = 参数角（**弧度**，不是度——与 ARC 不同）
        cx = float(F.p0x[row]); cy = float(F.p0y[row])
        mx = float(F.p1x[row]); my = float(F.p1y[row])
        a = math.hypot(mx, my)
        if a <= 1e-12:
            return
        b = a * abs(float(F.radius[row]))
        ux, uy = mx / a, my / a
        # v = u 逆时针转 90°
        vx, vy = -uy, ux
        t0 = float(F.a0[row]); t1 = float(F.a1[row])
        span = (t1 - t0) % math.tau
        full = span < 1e-12
        if full:
            span = math.tau
        yield CENTER, cx, cy

        def _pt(t: float) -> tuple[float, float]:
            c, sn = math.cos(t), math.sin(t)
            return (cx + a * c * ux + b * sn * vx,
                    cy + a * c * uy + b * sn * vy)

        if full:
            for t in (0.0, math.pi * 0.5, math.pi, math.pi * 1.5):
                x, y = _pt(t)
                yield QUADRANT, x, y
            return
        for t in (t0, t0 + span):
            x, y = _pt(t)
            yield ENDPOINT, x, y
        x, y = _pt(t0 + span * 0.5)
        yield MIDPOINT, x, y
        for t in (0.0, math.pi * 0.5, math.pi, math.pi * 1.5):
            if ((t - t0) % math.tau) <= span + 1e-12:
                x, y = _pt(t)
                yield QUADRANT, x, y
        return

    if k == 5:                                        # TEXT
        yield ENDPOINT, float(F.p0x[row]), float(F.p0y[row])
        return

    if k == 10:                                       # 复合实体：取子图元
        sub = getattr(F, "sub", None)
        if sub is None:
            return
        try:
            s, e = sub.spans(row)
        except Exception:
            return
        # 子图元常量大写导入会成环，这里用数字（见 fast_sub 顶部说明）
        for i in range(s, min(e, s + _MAX_POINTS_PER_ROW)):
            sk = int(sub.kind[i])
            v = sub.f[i]
            if sk == 0:                               # SUB_LINE
                yield ENDPOINT, float(v[0]), float(v[1])
                yield ENDPOINT, float(v[2]), float(v[3])
            elif sk == 1:                             # SUB_ARC
                cx, cy, r = float(v[0]), float(v[1]), abs(float(v[2]))
                yield CENTER, cx, cy
                if r > 1e-12:
                    for ang in (float(v[3]), float(v[4])):
                        a = math.radians(ang)
                        yield ENDPOINT, cx + r * math.cos(a), cy + r * math.sin(a)
            elif sk == 3:                             # SUB_POLY
                a, b = int(sub.p_off[i]), int(sub.p_off[i + 1])
                for j in range(a, min(b, a + _MAX_POINTS_PER_ROW)):
                    yield ENDPOINT, float(sub.px[j]), float(sub.py[j])
        return


# ══════════════════════════════════════════════════════════════════
# 交点
# ══════════════════════════════════════════════════════════════════

def _segs_of(F, row: int, kind: int):
    """实体的直线段列表 [(x0,y0,x1,y1)]；圆/弧返回 None。"""
    if kind == 0:
        return [(float(F.p0x[row]), float(F.p0y[row]),
                 float(F.p1x[row]), float(F.p1y[row]))]
    if kind in (4, 6):
        slot_col = F.lwp_slot if kind == 4 else F.poly_slot
        slot = int(slot_col[row])
        if slot < 0:
            return []
        a, b = int(F.vert_off[slot]), int(F.vert_off[slot + 1])
        if b <= a + 1:
            return []
        xs = F.vert_x[a:b]
        ys = F.vert_y[a:b]
        bs = F.vert_b[a:b] if F.vert_b is not None else None
        n = b - a
        closed = bool(F.vert_closed[slot]) if F.vert_closed is not None else False
        seg_n = n if closed else n - 1
        out = []
        for i in range(seg_n):
            j = (i + 1) % n
            # 凸度段不是直线，跳过：用弦近似会给出错误交点
            if bs is not None and abs(float(bs[i])) > 1e-12:
                continue
            out.append((float(xs[i]), float(ys[i]),
                        float(xs[j]), float(ys[j])))
        return out
    return []


def _is_circle_like(kind: int) -> bool:
    return kind in (1, 2)


def _pairs_intersections(F, rows, kinds, tol: float, wx: float, wy: float,
                         deadline: float = math.inf):
    """候选两两求交，yield (row1, row2, x, y)。

    `deadline` 是 `time.perf_counter()` 的绝对时刻；超时立即收工。
    交点只是「锦上添花」——少给一个交点，用户感觉不到；卡住一帧，用户
    立刻能感觉到。
    """
    if len(rows) < 2:
        return
    budget = _MAX_PAIR_COUNT
    seg_budget = _MAX_SEG_PAIRS
    infos = []
    for r in rows:
        k = int(kinds[r]) if r < kinds.size else -1
        if k < 0:
            continue
        if _is_circle_like(k):
            infos.append((r, k, None))
        elif k in (0, 4, 6):
            segs = _segs_of(F, r, k)
            if segs:
                infos.append((r, k, segs))
        else:
            continue

    n = len(infos)
    for i in range(n):
        if budget <= 0 or seg_budget <= 0:
            return
        if time.perf_counter() > deadline:
            return
        r1, k1, s1 = infos[i]
        for j in range(i + 1, n):
            if budget <= 0 or seg_budget <= 0:
                return
            if time.perf_counter() > deadline:
                return
            r2, k2, s2 = infos[j]
            budget -= 1
            if s1 is not None and s2 is not None:
                if len(s1) * len(s2) > seg_budget:
                    continue            # 这一对就吃光预算，且多半不是目标
                for a in s1:
                    for b in s2:
                        seg_budget -= 1
                        if seg_budget <= 0:
                            return
                        got = _seg_seg(a, b)
                        if got is not None and _near(got, wx, wy, tol):
                            yield r1, r2, got[0], got[1]
            elif s1 is not None:
                got2 = _circle_params(F, r2, k2)
                if got2 is None:
                    continue
                cx, cy, rad, a0, span = got2
                for a in s1:
                    for x, y in _seg_circle(a, cx, cy, rad, a0, span):
                        if _near((x, y), wx, wy, tol):
                            yield r1, r2, x, y
            elif s2 is not None:
                got = _circle_params(F, r1, k1)
                if got is None:
                    continue
                cx, cy, rad, a0, span = got
                for a in s2:
                    for x, y in _seg_circle(a, cx, cy, rad, a0, span):
                        if _near((x, y), wx, wy, tol):
                            yield r1, r2, x, y
            else:
                g1 = _circle_params(F, r1, k1)
                g2 = _circle_params(F, r2, k2)
                if g1 is None or g2 is None:
                    continue
                for x, y in _circle_circle(g1, g2):
                    if _near((x, y), wx, wy, tol):
                        yield r1, r2, x, y


def _near(p, x, y, tol) -> bool:
    return abs(p[0] - x) <= tol and abs(p[1] - y) <= tol


def _circle_params(F, row: int, kind: int):
    """→ (cx, cy, r, a0度, span度)；圆 span=360。"""
    cx = float(F.p0x[row]); cy = float(F.p0y[row])
    r = abs(float(F.radius[row]))
    if r <= 1e-12:
        return None
    if kind == 1:
        return cx, cy, r, 0.0, 360.0
    a0 = float(F.a0[row])
    span = (float(F.a1[row]) - a0) % 360.0
    if span < 1e-9:
        span = 360.0
    return cx, cy, r, a0, span


def _seg_seg(a, b, eps: float = 1e-12):
    """线段 × 线段。平行/共线返回 None（共线重叠有无穷多交点，跳过）。

    平行判据必须用**相对**量纲：`den` 是两方向向量的叉积，量纲是长度²。
    固定的 1e-18 在坐标只有 0.001 的图纸上会把明显相交的线判成平行；
    在坐标 1e6 的图纸上又可能把真平行判成相交。用 `|den| <= |d1||d2|·ε`
    才是无量纲的。
    """
    x1, y1, x2, y2 = a
    x3, y3, x4, y4 = b
    d1x, d1y = x2 - x1, y2 - y1
    d2x, d2y = x4 - x3, y4 - y3
    den = d1x * d2y - d1y * d2x
    scale = math.hypot(d1x, d1y) * math.hypot(d2x, d2y)
    if scale <= 0.0 or abs(den) <= scale * 1e-12:
        return None
    t = ((x3 - x1) * d2y - (y3 - y1) * d2x) / den
    u = ((x3 - x1) * d1y - (y3 - y1) * d1x) / den
    if -eps <= t <= 1.0 + eps and -eps <= u <= 1.0 + eps:
        return x1 + t * d1x, y1 + t * d1y
    return None


def _seg_circle(a, cx, cy, r, a0_deg, span_deg):
    """线段 × 圆/弧，返回落在弧段内的交点（最多 2 个）。"""
    x1, y1, x2, y2 = a
    dx, dy = x2 - x1, y2 - y1
    fx, fy = x1 - cx, y1 - cy
    A = dx * dx + dy * dy
    if A < 1e-20:
        return ()
    B = 2.0 * (fx * dx + fy * dy)
    C = fx * fx + fy * fy - r * r
    disc = B * B - 4.0 * A * C
    if disc < 0.0:
        return ()
    sq = math.sqrt(disc)
    out = []
    for t in ((-B - sq) / (2.0 * A), (-B + sq) / (2.0 * A)):
        if not (-1e-9 <= t <= 1.0 + 1e-9):
            continue
        x = x1 + t * dx
        y = y1 + t * dy
        if span_deg < 360.0 - 1e-9:
            ang = math.degrees(math.atan2(y - cy, x - cx))
            if ((ang - a0_deg) % 360.0) > span_deg + 1e-9:
                continue
        out.append((x, y))
    return out


def _circle_circle(g1, g2):
    cx1, cy1, r1, a01, s1 = g1
    cx2, cy2, r2, a02, s2 = g2
    dx, dy = cx2 - cx1, cy2 - cy1
    d = math.hypot(dx, dy)
    if d < 1e-15 or d > r1 + r2 or d < abs(r1 - r2):
        return ()
    a = (r1 * r1 - r2 * r2 + d * d) / (2.0 * d)
    h2 = r1 * r1 - a * a
    if h2 < 0.0:
        h2 = 0.0
    h = math.sqrt(h2)
    mx = cx1 + a * dx / d
    my = cy1 + a * dy / d
    out = []
    for sign in (1.0, -1.0):
        x = mx + sign * h * (-dy / d)
        y = my + sign * h * (dx / d)
        ok = True
        for (cx, cy, a0, span) in ((cx1, cy1, a01, s1), (cx2, cy2, a02, s2)):
            if span >= 360.0 - 1e-9:
                continue
            ang = math.degrees(math.atan2(y - cy, x - cx))
            if ((ang - a0) % 360.0) > span + 1e-9:
                ok = False
                break
        if ok:
            out.append((x, y))
    return out


# ══════════════════════════════════════════════════════════════════
# 垂足 / 切点 / 最近点
# ══════════════════════════════════════════════════════════════════

def foot_on_segment(px, py, x0, y0, x1, y1):
    """点到线段的垂足；投影落在线段外时返回 None。

    返回 None 而不是钳到端点：端点是 ENDPOINT 捕捉的职责，
    垂足若也返回端点会让「垂足」这个模式名不副实。
    """
    vx, vy = x1 - x0, y1 - y0
    L2 = vx * vx + vy * vy
    if L2 <= 1e-20:
        return None
    t = ((px - x0) * vx + (py - y0) * vy) / L2
    if not (0.0 <= t <= 1.0):
        return None
    return x0 + t * vx, y0 + t * vy


def _perpendicular_point(F, row: int, k: int, bx: float, by: float):
    """从基准点 (bx, by) 到实体的垂足。k 是 `_fast_kinds` 的类型码。"""
    if k == 0:                                     # LINE
        return foot_on_segment(bx, by,
                               float(F.p0x[row]), float(F.p0y[row]),
                               float(F.p1x[row]), float(F.p1y[row]))
    if k in (1, 2):                                # CIRCLE / ARC
        cx = float(F.p0x[row]); cy = float(F.p0y[row])
        r = abs(float(F.radius[row]))
        d = math.hypot(bx - cx, by - cy)
        if r <= 1e-12 or d <= 1e-12:
            return None
        # 圆心→基准点方向与圆的交点
        x = cx + (bx - cx) / d * r
        y = cy + (by - cy) / d * r
        if k == 2:
            a0 = float(F.a0[row])
            span = (float(F.a1[row]) - a0) % 360.0 or 360.0
            ang = math.degrees(math.atan2(y - cy, x - cx))
            if ((ang - a0) % 360.0) > span + 1e-9:
                return None
        return x, y
    if k in (4, 6, 7):                             # LWPOLYLINE / POLYLINE / SOLID
        slot = int((F.lwp_slot if k == 4 else F.poly_slot)[row])
        if slot < 0:
            return None
        a, b = int(F.vert_off[slot]), int(F.vert_off[slot + 1])
        if b <= a + 1:
            return None
        xs = F.vert_x[a:b].tolist()
        ys = F.vert_y[a:b].tolist()
        closed = bool(F.vert_closed[slot]) if F.vert_closed is not None else False
        n = len(xs)
        best = None
        best_d = math.inf
        for i in range(n if closed else n - 1):
            j = (i + 1) % n
            got = foot_on_segment(bx, by, xs[i], ys[i], xs[j], ys[j])
            if got is None:
                continue
            d = math.hypot(got[0] - bx, got[1] - by)
            if d < best_d:
                best_d = d
                best = got
        return best
    return None


def _tangent_points(F, row: int, k: int, bx: float, by: float):
    """从基准点到圆/弧的切点（最多 2 个）。"""
    if k not in (1, 2):
        return ()
    cx = float(F.p0x[row]); cy = float(F.p0y[row])
    r = abs(float(F.radius[row]))
    d = math.hypot(bx - cx, by - cy)
    if r <= 1e-12 or d <= r * (1.0 + 1e-12):
        return ()          # 基准点在圆内：无切点
    theta = math.atan2(by - cy, bx - cx)
    alpha = math.acos(max(-1.0, min(1.0, r / d)))
    a0 = float(F.a0[row]) if k == 2 else 0.0
    span = 360.0
    if k == 2:
        span = (float(F.a1[row]) - a0) % 360.0 or 360.0
    out = []
    for sgn in (1.0, -1.0):
        ang = theta + sgn * alpha
        x = cx + r * math.cos(ang)
        y = cy + r * math.sin(ang)
        if k == 2:
            deg = math.degrees(ang)
            if ((deg - a0) % 360.0) > span + 1e-9:
                continue
        out.append((x, y))
    return out


def _nearest_point(F, row: int, k: int, px: float, py: float):
    """实体上离 (px, py) 最近的点。"""
    if k == 0:                                     # LINE
        x0 = float(F.p0x[row]); y0 = float(F.p0y[row])
        x1 = float(F.p1x[row]); y1 = float(F.p1y[row])
        vx, vy = x1 - x0, y1 - y0
        L2 = vx * vx + vy * vy
        if L2 <= 1e-20:
            return x0, y0
        u = max(0.0, min(1.0, ((px - x0) * vx + (py - y0) * vy) / L2))
        return x0 + u * vx, y0 + u * vy

    if k in (1, 2):                                # CIRCLE / ARC
        cx = float(F.p0x[row]); cy = float(F.p0y[row])
        r = abs(float(F.radius[row]))
        d = math.hypot(px - cx, py - cy)
        if r <= 1e-12 or d <= 1e-12:
            return None
        x = cx + (px - cx) / d * r
        y = cy + (py - cy) / d * r
        if k == 2:
            a0 = float(F.a0[row])
            span = (float(F.a1[row]) - a0) % 360.0 or 360.0
            ang = math.degrees(math.atan2(y - cy, x - cx))
            if ((ang - a0) % 360.0) > span + 1e-9:
                # 落在弧外：取较近的端点
                best = None
                best_d = math.inf
                for deg in (a0, a0 + span):
                    a = math.radians(deg)
                    ex = cx + r * math.cos(a)
                    ey = cy + r * math.sin(a)
                    dd = math.hypot(px - ex, py - ey)
                    if dd < best_d:
                        best_d = dd
                        best = (ex, ey)
                return best
        return x, y

    if k in (4, 6, 7):                             # 多段线 / 填充
        slot = int((F.lwp_slot if k == 4 else F.poly_slot)[row])
        if slot < 0:
            return None
        a, b = int(F.vert_off[slot]), int(F.vert_off[slot + 1])
        if b <= a:
            return None
        xs = F.vert_x[a:b].tolist()
        ys = F.vert_y[a:b].tolist()
        if b - a == 1:
            return xs[0], ys[0]
        closed = bool(F.vert_closed[slot]) if F.vert_closed is not None else False
        n = len(xs)
        best = None
        best_d = math.inf
        for i in range(n if closed else n - 1):
            j = (i + 1) % n
            x0, y0, x1, y1 = xs[i], ys[i], xs[j], ys[j]
            vx, vy = x1 - x0, y1 - y0
            L2 = vx * vx + vy * vy
            u = 0.0 if L2 <= 1e-20 else max(
                0.0, min(1.0, ((px - x0) * vx + (py - y0) * vy) / L2))
            qx, qy = x0 + u * vx, y0 + u * vy
            d = math.hypot(px - qx, py - qy)
            if d < best_d:
                best_d = d
                best = (qx, qy)
        return best

    # 其它（文字/复合）：包围盒上离光标最近的点
    bb = F.aabb[row]
    x = min(max(px, float(bb[0])), float(bb[2]))
    y = min(max(py, float(bb[1])), float(bb[3]))
    return x, y
