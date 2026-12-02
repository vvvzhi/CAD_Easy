"""复合实体的子图元表：INSERT / DIMENSION / HATCH / POLYLINE / SPLINE 等。

═══ 为什么需要「子图元」 ═══
渲染层的契约是「一行实体 → 一条 QPainterPath」。但复合实体（块引用、
标注、填充）的真实几何在别处：块的实体在 BLOCKS 段，标注在匿名块里，
填充在边界路径里。直接把它们塞进 32 种 `emit_entity` 分支会让
`fast_geom` 变成一个巨大的类型分派器，且无法复用。

于是拆成两层：
    行 (row)     ←→ 模型空间实体（与 ezdxf 索引 1:1，选择/编辑靠它）
    子图元 (sub) ←→ 真正的画笔动作，按 CSR 挂在行下面

关键约束：**子图元不携带样式**。颜色/图层/线型一律取所属行的，
这与慢路径 `_insert_path` 把所有子路径 `addPath` 进同一条 path 后
用行样式描绘的行为完全一致（块内 Defpoints 图元也会被画出来）。

═══ 为什么用矩形 numpy 而不是对象列表 ═══
一张 200k 图纸的 INSERT 展开后可能有 50 万子图元。Python 对象列表
每个约 200 字节 → 100MB + 遍历开销；列式存储约 80 字节/个，
且 `sub_off` 让你能直接用切片取出某一行的全部子图元。

═══ 参数复用（f 的 8 个槽位） ═══
    LINE     f = x0, y0, x1, y1
    ARC      f = cx, cy, r, a0(deg), a1(deg)
    ELLIPSE  f = cx, cy, ax, ay, ratio, t0(rad), t1(rad)
    POLY     f = closed, -, -, -, -, -, -, -      顶点在 p_off/px/py/pb
    TEXT     f = x0, y0, x1, y1（轴对齐占位框，与慢路径 _text_box 一致）
    DOT      f = x, y
    FILL     f = 全零                               顶点在 p_off/px/py
    TXT      f = bx, by, h, rot, halign, valign, -, -
             文字串在 `txt` 列（与子图元同下标，见 SubGeom.txt）

═══ SUB_TXT 与 SUB_TEXT 的区别（两者都存在，不要合并）═══
`SUB_TEXT` 是**占位矩形**（x0,y0,x1,y1），用于「不知道真实文字时的
退化」，比如无法解析的标注文字。它画出来是一个空心框。

`SUB_TXT` 是**真实文字**：记基线锚点 + 字高 + 旋转 + 对齐，绘制时走
`text_layer.draw_items` 的 drawText 通道（字形轮廓 path 慢 4 倍，见
text_layer 文档串）。它**绝不进 QPainterPath**：`emit_sub_row` 里
显式 continue。

为什么标注内的文字必须用 SUB_TXT：M3 的验收判据是「标注可编辑尺寸
文字」。占位框既读不出尺寸值，也不随缩放变字高——放大后就是一个大
空框，而施工图上最该看清的恰恰是尺寸数字。

═══ FILL 为什么必须单列一类，而不是「closed 的 POLY」═══
描边与填充是两种画笔动作：闭合多段线用 `NoBrush` 描边，填充必须
`setBrush(颜色)`。若把实心填充写成 closed 的 POLY，它会被当成描边
（画出一圈轮廓、中间空着）；反过来让整条 path 都带上画刷，所有闭合
多段线都会被填实——那会把整张图的折线变成色块。

所以填充走**独立的 path**（`Tile.fills`），光栅时在描边之前用画刷
画一遍。顶点仍复用同一个池，`row_bounds` 与平移逻辑不必分叉。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QPainterPath, QTransform

from .fast_geom import _bulge_to

#: 子图元种类
SUB_LINE = 0
SUB_ARC = 1
SUB_ELLIPSE = 2
SUB_POLY = 3
SUB_TEXT = 4
SUB_DOT = 5
SUB_FILL = 6
SUB_TXT = 7

_N_F = 8


@dataclass(slots=True)
class SubGeom:
    """子图元表（列式）。`off` 是每行的 CSR 起点（长度 = 行数 + 1）。"""

    kind: np.ndarray        # int8
    f: np.ndarray           # (m, 8) float64
    p_off: np.ndarray       # int64 (m + 1) → px/py/pb
    px: np.ndarray          # float64 顶点池
    py: np.ndarray
    pb: np.ndarray          # 顶点凸度（多边形/多段线用）
    off: np.ndarray         # int64 (n_row + 1)
    #: 子图元文字（`SUB_TXT` 用）。与 kind/f 同下标，空串表示没有。
    #: 用 Python list 而不是 numpy：文字数量远少于几何（标注里每块
    #: 只有一两条），而定长 `<U` 数组会按**最长**字符串占满全部行。
    txt: list | None = None
    #: P-2b：凸度段控制点预计算（None = 未构建 / 编辑后失效）。
    #: 语义与 `fast_geom._bulge_tables` 一致；`emit_sub_row` 命中时
    #: 直接读控制点，未命中回退到 `_bulge_to`。
    bseg_off: np.ndarray = None
    bseg_cp: np.ndarray = None

    def __len__(self) -> int:
        return int(self.kind.size)

    @property
    def nbytes(self) -> int:
        total = sum(a.nbytes for a in
                    (self.kind, self.f, self.p_off, self.px, self.py,
                     self.pb, self.off))
        if self.txt:
            total += sum(len(t) * 2 + 64 for t in self.txt)
        return total

    def spans(self, row: int) -> tuple[int, int]:
        return int(self.off[row]), int(self.off[row + 1])

    def row_bounds(self, row: int) -> tuple[float, float, float, float] | None:
        """该行所有子图元的精确包围盒。无子图元时返回 None。

        必须先**解析式**求极值，不能靠 `QPainterPath.boundingRect()`：
        实测旋转椭圆的 boundingRect 会外扩约 0.3%（Qt 用控制点盒），
        而 AABB 要参与瓦片归属与 `fit` 视图，误差会被放大成伪影。
        """
        s, e = self.spans(row)
        if e <= s:
            return None
        x0 = y0 = math.inf
        x1 = y1 = -math.inf
        kind, f = self.kind, self.f
        for i in range(s, e):
            k = kind[i]
            v = f[i]
            if k == SUB_LINE:
                x0 = min(x0, v[0], v[2])
                y0 = min(y0, v[1], v[3])
                x1 = max(x1, v[0], v[2])
                y1 = max(y1, v[1], v[3])
            elif k == SUB_ARC:
                r = abs(v[2])
                if r < 1e-12:
                    continue
                a = _arc_bounds(v[0], v[1], r, v[3], v[4])
                x0, y0 = min(x0, a[0]), min(y0, a[1])
                x1, y1 = max(x1, a[2]), max(y1, a[3])
            elif k == SUB_ELLIPSE:
                a = _ellipse_bounds(v)
                if a is None:
                    continue
                x0, y0 = min(x0, a[0]), min(y0, a[1])
                x1, y1 = max(x1, a[2]), max(y1, a[3])
            elif k == SUB_POLY or k == SUB_FILL:
                a, b = int(self.p_off[i]), int(self.p_off[i + 1])
                if b <= a:
                    continue
                pxs, pys = self.px[a:b], self.py[a:b]
                x0, y0 = min(x0, float(pxs.min())), min(y0, float(pys.min()))
                x1, y1 = max(x1, float(pxs.max())), max(y1, float(pys.max()))
                # 凸度段的圆弧会越出顶点盒
                bb = _bulge_bounds(pxs, pys, self.pb[a:b], v[0] != 0.0)
                if bb is not None:
                    x0, y0 = min(x0, bb[0]), min(y0, bb[1])
                    x1, y1 = max(x1, bb[2]), max(y1, bb[3])
            elif k == SUB_TEXT:
                x0, y0 = min(x0, v[0]), min(y0, v[1])
                x1, y1 = max(x1, v[2]), max(y1, v[3])
            elif k == SUB_TXT:
                # 真实文字：包围盒必须与 `aabb.text_bbox` 同源，否则
                # 同一条文字在快慢两条路径的 AABB 不同 → 瓦片归属不同
                # → 两条路径把它画进不同的块，逐像素审计必然失败。
                box = _txt_bounds(self, i)
                if box is not None:
                    x0, y0 = min(x0, box[0]), min(y0, box[1])
                    x1, y1 = max(x1, box[2]), max(y1, box[3])
            elif k == SUB_DOT:
                # 点没有尺寸：与 `aabb.fast_aabb` 的 POINT 语义一致
                # （返回退化盒）。若在这里加半个十字宽，含 POINT 的
                # 标注块会把 AABB 撑大 0.5，与慢路径对不上。
                x0, y0 = min(x0, v[0]), min(y0, v[1])
                x1, y1 = max(x1, v[0]), max(y1, v[1])
        if not math.isfinite(x0):
            return None
        return (x0, y0, x1, y1)


# ══════════════════════════════════════════════════════════════════
# 构造器（小批量、按需追加）
# ══════════════════════════════════════════════════════════════════

class SubBuilder:
    """按行追加子图元。展开完成后 `build(off)` 转成 SubGeom。

    只在解析阶段使用，允许 Python 循环：复合实体数量通常远小于
    普通图元，而且每条只需几十次 append。
    """

    __slots__ = ("kind", "f", "p_off", "px", "py", "pb", "txt")

    def __init__(self) -> None:
        self.kind: list[int] = []
        self.f: list[tuple] = []
        self.p_off: list[int] = [0]
        self.px: list[float] = []
        self.py: list[float] = []
        self.pb: list[float] = []
        self.txt: list[str] = []

    def __len__(self) -> int:
        return len(self.kind)

    def _push(self, kind: int, vals) -> None:
        f = [0.0] * _N_F
        for i, v in enumerate(vals):
            f[i] = float(v)
        self.kind.append(kind)
        self.f.append(f)
        self.p_off.append(self.p_off[-1])
        self.txt.append("")

    def line(self, x0, y0, x1, y1) -> None:
        self._push(SUB_LINE, (x0, y0, x1, y1))

    def arc(self, cx, cy, r, a0, a1) -> None:
        self._push(SUB_ARC, (cx, cy, r, a0, a1))

    def ellipse(self, cx, cy, ax, ay, ratio, t0, t1) -> None:
        self._push(SUB_ELLIPSE, (cx, cy, ax, ay, ratio, t0, t1))

    def dot(self, x, y) -> None:
        self._push(SUB_DOT, (x, y))

    def text_box(self, x0, y0, x1, y1) -> None:
        self._push(SUB_TEXT, (x0, y0, x1, y1))

    def text(self, s: str, bx, by, h, rot, halign=0, valign=0) -> None:
        """真实文字（进 drawText 通道）。锚点是**基线起点**。"""
        if not s:
            return
        self._push(SUB_TXT, (bx, by, h, rot, halign, valign))
        self.txt[-1] = s

    def fill(self, xs, ys) -> None:
        """实心填充（SOLID 图案的 HATCH）。顶点进同一个池。"""
        if len(xs) < 3:
            return
        self._push(SUB_FILL, ())
        self.px.extend(xs)
        self.py.extend(ys)
        self.pb.extend([0.0] * len(xs))
        self.p_off[-1] = len(self.px)

    def poly(self, xs, ys, bulges=None, closed: bool = False) -> None:
        if len(xs) < 1:
            return
        self._push(SUB_POLY, (1.0 if closed else 0.0,))
        self.px.extend(xs)
        self.py.extend(ys)
        if bulges is None:
            self.pb.extend([0.0] * len(xs))
        else:
            self.pb.extend(bulges)
        self.p_off[-1] = len(self.px)

    # ------------------------------------------------------------ 收尾

    def build(self, n_row: int, row_off: np.ndarray) -> SubGeom | None:
        """row_off 是每行在子图元里的 CSR 起点（长度 n_row + 1）。"""
        if not self.kind:
            return None
        return SubGeom(
            txt=list(self.txt),
            kind=np.array(self.kind, dtype=np.int8),
            f=np.array(self.f, dtype=np.float64).reshape(-1, _N_F),
            p_off=np.array(self.p_off, dtype=np.int64),
            px=np.array(self.px, dtype=np.float64),
            py=np.array(self.py, dtype=np.float64),
            pb=np.array(self.pb, dtype=np.float64),
            off=row_off.astype(np.int64),
        )


def extend_sub(S: "SubGeom | None", delta: "SubGeom | None",
               n_new: int, n_old: int | None = None) -> "SubGeom | None":
    """在子图元表末尾追加 `n_new` 行，其中前几行取 `delta` 的子图元。

    ═══ 为什么必须 dedupe 一个单独的函数，而不是让 `SubBuilder` 重跑 ═══
    `SubBuilder.build()` 只在**解析期**跑一次：它拿的是「整张图的每一行」，
    而新增标注只对应末尾 1 行。重跑整个 builder 需要重新展开全图 20 万
    行（实测 1.2s），画一条标注就卡 1 秒。

    ═══ `off` 的长度契约 ═══
    `off.size` 必须恒等于 `行数 + 1`。渲染层用 `S.spans(r)` 读
    `off[r] / off[r+1]`，越界就是 IndexError；而 `row_bounds` 也靠它。
    所以这里先补足 `S` 里「缺的行」（新加的行可能是 `delta` 之前就
    存在的空行），再把 `delta` 的子图元接在后面。

    ═══ 参数 ═══
    S      现有子图元表（可为 None —— 源文件里没有复合实体时就是 None）
    delta  `delta` 一行的子图元（`off` = [0, m]，m = 子图元数）
    n_new  要追加的行数（≥ 1）。多于 1 时，只有最后一行有子图元，
           前面的行留空 —— 与「一次追加多条标注」的语义一致。
    n_old  `S is None` 时既有实体的行数。**必须给**：源文件没有复合
           实体时 `F.sub` 是 None，但图纸已有 20 万行；若从 0 起算，
           `off` 只有 2 项，渲染层按行号取 `off[r+1]` 立刻越界。
    """
    if n_new <= 0:
        return S

    if S is None:
        # 源文件没有任何子图元：整张表由 delta 起头，前面补空行。
        n_base = int(n_old or 0)
        n_total = n_base + n_new
        if delta is None or len(delta) == 0:
            return SubGeom(
                kind=np.zeros(0, dtype=np.int8),
                f=np.zeros((0, _N_F), dtype=np.float64),
                p_off=np.zeros(1, dtype=np.int64),
                px=np.zeros(0), py=np.zeros(0), pb=np.zeros(0),
                off=np.zeros(n_total + 1, dtype=np.int64), txt=None)
        m = len(delta)
        return SubGeom(
            kind=delta.kind.copy(),
            f=delta.f.copy(),
            p_off=delta.p_off.copy(),
            px=delta.px.copy(),
            py=delta.py.copy(),
            pb=delta.pb.copy(),
            off=np.concatenate([
                np.zeros(n_total, dtype=np.int64),
                np.full(1, m, dtype=np.int64)]),
            txt=list(delta.txt) if delta.txt else None,
        )

    # --- 现有表：先把 off 补齐到「旧行数 + n_new + 1」 ---
    m_old = int(S.off[-1])
    n_old = int(S.off.size) - 1
    # 新行在子图元里的起点：前 n_new-1 行为空，最后一行接 delta
    if delta is not None and len(delta) > 0:
        m_new = len(delta)
        tail = np.concatenate([
            np.full(n_new - 1, m_old, dtype=np.int64),
            np.full(1, m_old + m_new, dtype=np.int64)])
    else:
        m_new = 0
        tail = np.full(n_new, m_old, dtype=np.int64)

    off = np.concatenate([S.off, tail])
    if m_new == 0:
        # 纯空行：其它列原样（off 变了，但各列长度不变）
        return SubGeom(kind=S.kind, f=S.f, p_off=S.p_off, px=S.px,
                       py=S.py, pb=S.pb, off=off,
                       txt=list(S.txt) if S.txt else None)

    # 顶点池：delta 的 p_off 是相对自己的 0 起点，要整体平移 m_old
    shift = int(S.px.size)
    p_off = np.concatenate([S.p_off, delta.p_off[1:] + shift])
    txt_old = list(S.txt) if S.txt else None
    txt_new = list(delta.txt) if delta.txt else None
    if txt_old is None and txt_new is None:
        txt = None
    else:
        # 文字列按**子图元下标**对齐，必须补齐旧表里没有文字的那些位置
        base = txt_old or []
        if len(base) < len(S.kind):
            base = base + [""] * (len(S.kind) - len(base))
        add = txt_new or []
        if len(add) < len(delta.kind):
            add = add + [""] * (len(delta.kind) - len(add))
        txt = base + add

    return SubGeom(
        kind=np.concatenate([S.kind, delta.kind]),
        f=np.concatenate([S.f, delta.f]),
        p_off=p_off,
        px=np.concatenate([S.px, delta.px]),
        py=np.concatenate([S.py, delta.py]),
        pb=np.concatenate([S.pb, delta.pb]),
        off=off,
        txt=txt,
    )


def truncate_sub(S: "SubGeom | None", n_rows: int) -> "SubGeom | None":
    """把子图元表截断到 `n_rows` 行（撤销「追加实体」用）。

    ═══ 为什么必须与 `_truncate` 一起做 ═══
    撤销一条追加的标注时，`handles/types/aabb` 都截断到了 n，但
    `sub.off` 仍是 n+2 项。下一帧渲染用 `len(F)` 当行数去读
    `spans(r)`，`r+1` 可能越界；更隐蔽的是**重做**时 `extend_sub` 又
    接了一次，子图元数量凭空翻倍——结果是「标注画两遍、线条叠得发黑」。
    """
    if S is None:
        return None
    n_old = int(S.off.size) - 1
    if n_rows >= n_old:
        return S
    if n_rows <= 0:
        return None
    off = S.off[:n_rows + 1]
    m = int(off[-1])
    if m == 0:
        return None
    kind = S.kind[:m]
    f = S.f[:m]
    # 顶点池按最后保留的子图元的 p_off 截断
    keep_pts = int(S.p_off[m])
    p_off = S.p_off[:m + 1]
    if len(S.kind) == m:
        # 没删掉任何子图元，所有列原样（只截 off）
        return SubGeom(kind=S.kind, f=S.f, p_off=S.p_off, px=S.px,
                       py=S.py, pb=S.pb, off=off,
                       txt=list(S.txt) if S.txt else None)
    txt = None
    if S.txt:
        keep = list(S.txt[:m])
        if len(keep) < m:
            keep = keep + [""] * (m - len(keep))
        txt = keep
    return SubGeom(kind=kind, f=f, p_off=p_off,
                   px=S.px[:keep_pts], py=S.py[:keep_pts],
                   pb=S.pb[:keep_pts], off=off, txt=txt)


# ══════════════════════════════════════════════════════════════════
# 绘制
# ══════════════════════════════════════════════════════════════════
def emit_sub_row(path: QPainterPath, S: SubGeom, s: int, e: int) -> bool:
    """把第 s..e 个子图元写进 path。返回是否写入了内容。"""
    if e <= s:
        return False
    any_written = False
    kind, f = S.kind, S.f
    for i in range(s, e):
        k = kind[i]
        v = f[i]

        if k == SUB_LINE:
            path.moveTo(v[0], v[1])
            path.lineTo(v[2], v[3])
            any_written = True

        elif k == SUB_ARC:
            r = v[2]
            if abs(r) < 1e-12:
                continue
            span = (v[4] - v[3]) % 360.0
            if span < 1e-9:
                span = 360.0
            rect = QRectF(v[0] - r, v[1] - r, 2 * r, 2 * r)
            # DXF 逆时针（y 向上）→ Qt 顺时针（y 向下）：取负角
            path.arcMoveTo(rect, -v[3])
            path.arcTo(rect, -v[3], -span)
            any_written = True

        elif k == SUB_ELLIPSE:
            _emit_ellipse(path, v)
            any_written = True

        elif k == SUB_POLY:
            a, b = int(S.p_off[i]), int(S.p_off[i + 1])
            if b - a < 1:
                continue
            xs, ys, pb = S.px, S.py, S.pb
            path.moveTo(xs[a], ys[a])
            n = b - a
            if n >= 2:
                closed = v[0] != 0.0
                # 闭合时只画 n-1 段，最后一段交给 closeSubpath()。
                # 若把 n-1→0 也显式 lineTo 再 closeSubpath，尾边会被画
                # 两遍，角点的抗锯齿与慢路径不一致（实测 y=0 处有残差）。
                count = n - 1
                bseg_off = getattr(S, "bseg_off", None)
                bseg_cp = getattr(S, "bseg_cp", None)
                use_cache = (bseg_off is not None and bseg_cp is not None
                             and int(bseg_off.size) >= int(xs.size) + 1)
                for j in range(count):
                    k0 = a + j
                    k1 = a + j + 1
                    bu = pb[k0]
                    if abs(bu) < 1e-12:
                        path.lineTo(xs[k1], ys[k1])
                    elif use_cache:
                        c0, c1 = int(bseg_off[k0]), int(bseg_off[k0 + 1])
                        for m in range(c0, c1):
                            c = bseg_cp[m]
                            path.cubicTo(QPointF(c[0], c[1]),
                                         QPointF(c[2], c[3]),
                                         QPointF(c[4], c[5]))
                    else:
                        _bulge_to(path, xs[k0], ys[k0], xs[k1], ys[k1], bu)
                if closed:
                    path.closeSubpath()
            any_written = True

        elif k == SUB_TEXT:
            path.addRect(v[0], v[1], max(v[2] - v[0], 1e-9),
                         max(v[3] - v[1], 1e-9))
            any_written = True

        elif k == SUB_FILL:
            # 填充不进描边通道：见文档串。这里必须显式跳过，
            # 否则实心填充会被当成闭合多段线描一圈边。
            continue

        elif k == SUB_TXT:
            # 真实文字同样不进 path：字形轮廓 path 比 drawText 慢 4 倍，
            # 而且放大后要按像素字号重新取字形（path 只能整体缩放）。
            # 它由 `emit_sub_texts` 单独收集，光栅期走 drawText。
            continue

        elif k == SUB_DOT:
            d = 0.5
            path.moveTo(v[0] - d, v[1])
            path.lineTo(v[0] + d, v[1])
            path.moveTo(v[0], v[1] - d)
            path.lineTo(v[0], v[1] + d)
            any_written = True

    return any_written


def _txt_bounds(S: SubGeom, i: int):
    """SUB_TXT 的包围盒，**必须**与 `aabb.text_bbox` 同源。

    旋转 + 对齐的偏移量随文字一起转，自己算一遍必然与 aabb 分叉，
    而分叉的后果是点选框偏一截、瓦片归属不同、逐像素审计失败。
    """
    txt = S.txt[i] if S.txt else ""
    if not txt:
        return None
    from ..kernel.aabb import text_bbox

    v = S.f[i]
    return text_bbox(txt, (v[0], v[1]), v[2], v[3],
                     halign=int(v[4]), valign=int(v[5]))


def emit_sub_texts(out: list, S: SubGeom, s: int, e: int, style) -> None:
    """把 [s, e) 里的 SUB_TXT 转成 TextItem 追加到 out。

    为什么在这里转换而不是在 `text_item_of` 里：后者按**行**索引，
    而一条标注可能有编号 + 尺寸两个文字，行级接口无法表达「一行
    出多条文字」。所以子图元直接产出 TextItem，由调用方拼进瓦片。
    """
    if e <= s or not S.txt:
        return
    from .text_layer import TextItem

    kind, f = S.kind, S.f
    for i in range(s, e):
        if kind[i] != SUB_TXT:
            continue
        t = S.txt[i]
        if not t:
            continue
        v = f[i]
        out.append(TextItem(style=style, text=t, x=v[0], y=v[1],
                            h=v[2], rot=v[3]))


def emit_sub_fill(path: QPainterPath, S: SubGeom, s: int, e: int) -> bool:
    """把 [s, e) 里的 SUB_FILL 写成**可填充**的子路径。返回是否写入。

    所有边界环都进同一条 path，靠 Qt 默认的奇偶填充规则处理孔洞
    （DXF 的 HATCH 孔洞方向不保证与外环相反，用奇偶规则才稳）。
    """
    if e <= s:
        return False
    written = False
    kind = S.kind
    for i in range(s, e):
        if kind[i] != SUB_FILL:
            continue
        a, b = int(S.p_off[i]), int(S.p_off[i + 1])
        if b - a < 3:
            continue
        xs, ys = S.px, S.py
        path.moveTo(xs[a], ys[a])
        for j in range(a + 1, b):
            path.lineTo(xs[j], ys[j])
        path.closeSubpath()
        written = True
    return written


def _emit_ellipse(path: QPainterPath, v) -> None:
    """椭圆弧：局部构造轴对齐椭圆 + 旋转/平移映射。

    与 `GeometryBuilder.ellipse` 同一约定（arcMoveTo/arcTo 用负角）。
    """
    cx, cy, ax, ay, ratio = v[0], v[1], v[2], v[3], v[4]
    a = math.hypot(ax, ay)
    if a < 1e-12:
        return
    b = abs(a * ratio)
    t0, t1 = v[5], v[6]
    span = (t1 - t0) % math.tau
    full = span < 1e-9 or abs(span - math.tau) < 1e-9

    local = QPainterPath()
    if full:
        local.addEllipse(QPointF(0.0, 0.0), a, b)
    else:
        rect = QRectF(-a, -b, 2 * a, 2 * b)
        s0 = math.degrees(t0)
        local.arcMoveTo(rect, -s0)
        local.arcTo(rect, -s0, -math.degrees(span))

    tr = QTransform()
    tr.translate(cx, cy)
    if ay != 0.0 or ax < 0.0:
        tr.rotate(math.degrees(math.atan2(ay, ax)))
    path.addPath(tr.map(local))


# ══════════════════════════════════════════════════════════════════
# 解析式包围盒（必须精确：AABB 参与瓦片归属与 fit 视图）
# ══════════════════════════════════════════════════════════════════

def _arc_bounds(cx: float, cy: float, r: float, a0: float,
                a1: float) -> tuple[float, float, float, float]:
    """圆弧包围盒：两端点 + 落在扫掠范围内的四个象限点。"""
    span = (a1 - a0) % 360.0
    if span < 1e-9:
        span = 360.0
    r0 = math.radians(a0)
    rspan = math.radians(span)
    x0 = min(cx + r * math.cos(r0), cx + r * math.cos(r0 + rspan))
    x1 = max(cx + r * math.cos(r0), cx + r * math.cos(r0 + rspan))
    y0 = min(cy + r * math.sin(r0), cy + r * math.sin(r0 + rspan))
    y1 = max(cy + r * math.sin(r0), cy + r * math.sin(r0 + rspan))
    for k in range(4):
        qa = k * math.pi / 2
        if ((qa - r0) % math.tau) <= rspan:
            qx = cx + r * math.cos(qa)
            qy = cy + r * math.sin(qa)
            x0, x1 = min(x0, qx), max(x1, qx)
            y0, y1 = min(y0, qy), max(y1, qy)
    return (x0, y0, x1, y1)


def _ellipse_bounds(v) -> tuple[float, float, float, float] | None:
    """椭圆弧包围盒：极值在端点或 dX/dt=0 / dY/dt=0 的驻点处。"""
    cx, cy, ax, ay, ratio = v[0], v[1], v[2], v[3], v[4]
    a = math.hypot(ax, ay)
    if a < 1e-12:
        return None
    b = abs(a * ratio)
    phi = math.atan2(ay, ax)
    cp, sp = math.cos(phi), math.sin(phi)
    span = (v[6] - v[5]) % math.tau
    if span < 1e-12:
        span = math.tau

    x0 = y0 = math.inf
    x1 = y1 = -math.inf
    tx = math.atan2(-b * sp, a * cp)
    ty = math.atan2(b * cp, a * sp)
    for t in (v[5], v[5] + span, tx, tx + math.pi, ty, ty + math.pi):
        if ((t - v[5]) % math.tau) > span:
            continue
        ct, st = math.cos(t), math.sin(t)
        px = cx + a * ct * cp - b * st * sp
        py = cy + a * ct * sp + b * st * cp
        x0, x1 = min(x0, px), max(x1, px)
        y0, y1 = min(y0, py), max(y1, py)
    if not math.isfinite(x0):
        return None
    return (x0, y0, x1, y1)


def _bulge_bounds(xs: np.ndarray, ys: np.ndarray, bs: np.ndarray,
                  closed: bool):
    """多段线凸度段的包围盒（只考虑有凸度的段）。"""
    n = xs.size
    if n < 2:
        return None
    x0 = y0 = math.inf
    x1 = y1 = -math.inf
    count = n if closed else n - 1
    found = False
    for j in range(count):
        b = bs[j]
        if abs(b) < 1e-12:
            continue
        k = (j + 1) % n
        px0, py0 = xs[j], ys[j]
        px1, py1 = xs[k], ys[k]
        chord = math.hypot(px1 - px0, py1 - py0)
        if chord < 1e-12:
            continue
        theta = 4.0 * math.atan(b)
        ab = abs(b)
        r = chord * (1.0 + b * b) / (4.0 * ab)
        off = chord * (1.0 - b * b) / (4.0 * b)
        nx, ny = -(py1 - py0) / chord, (px1 - px0) / chord
        cx = (px0 + px1) * 0.5 + nx * off
        cy = (py0 + py1) * 0.5 + ny * off
        a0 = math.atan2(py0 - cy, px0 - cx)
        a1 = a0 + theta
        lo, hi = (a0, a1) if theta > 0 else (a1, a0)
        for q in range(4):
            qa = q * math.pi / 2
            # 归一到 [lo, lo+2π)
            d = (qa - lo) % math.tau
            if d <= (hi - lo):
                x0 = min(x0, cx + r * math.cos(qa))
                x1 = max(x1, cx + r * math.cos(qa))
                y0 = min(y0, cy + r * math.sin(qa))
                y1 = max(y1, cy + r * math.sin(qa))
        x0, x1 = min(x0, px0, px1), max(x1, px0, px1)
        y0, y1 = min(y0, py0, py1), max(y1, py0, py1)
        found = True
    return (x0, y0, x1, y1) if found else None


# ══════════════════════════════════════════════════════════════════
# 仿射变换（INSERT 展开用）
# ══════════════════════════════════════════════════════════════════

@dataclass(slots=True)
class Affine:
    """二维仿射：x' = m·x + t。m 为 2×2（行主序 a,b,c,d）。"""

    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 1.0
    tx: float = 0.0
    ty: float = 0.0

    def apply(self, x: float, y: float) -> tuple[float, float]:
        return (self.a * x + self.b * y + self.tx,
                self.c * x + self.d * y + self.ty)

    def apply_dir(self, x: float, y: float) -> tuple[float, float]:
        return (self.a * x + self.b * y, self.c * x + self.d * y)

    @property
    def det(self) -> float:
        return self.a * self.d - self.b * self.c

    @property
    def scale_x(self) -> float:
        return math.hypot(self.a, self.c)

    @property
    def scale_y(self) -> float:
        return math.hypot(self.b, self.d)

    def is_similarity(self, tol: float = 1e-9) -> bool:
        """是否「等比 + 旋转 + 平移」（无剪切、无非等比缩放）。

        这是绝大多数 INSERT 的情形（rotation ≠ 0 且 xscale == yscale），
        此时圆/弧仍是圆/弧，可以走精确的解析路径。
        """
        if abs(self.a * self.b + self.c * self.d) > tol * max(
                1.0, self.scale_x * self.scale_y):
            return False        # 两列不正交 → 有剪切
        sx, sy = self.scale_x, self.scale_y
        return abs(sx - sy) <= tol * max(sx, sy, 1e-12)

    def rotation(self) -> float:
        return math.atan2(self.c, self.a)


def transform_circle(A: Affine, cx, cy, r):
    """圆/弧在仿射下的像 → ("circle", ...) 或 ("ellipse", ...)。

    等比变换下仍是圆/弧（精确）；否则按 SVD 求等价椭圆
    （与 ezdxf 把 ARC 转成 Ellipse 的做法同源）。

    圆弧必须**带参数区间**一起变换：非等比变换下椭圆的长短轴方向
    与参数起点无关，SVD 会引入参数旋转 φ，漏掉它会让弧段整体转错位置。
    因此这里直接复用 `transform_ellipse`（圆是 ratio=1 的椭圆）。
    """
    if A.is_similarity():
        nx, ny = A.apply(cx, cy)
        return ("circle", nx, ny, r * A.scale_x, A.det < 0)
    res = transform_ellipse(A, cx, cy, r, 0.0, 1.0, 0.0, math.tau)
    return res


def transform_ellipse(A: Affine, cx, cy, ax, ay, ratio, t0, t1):
    """椭圆（弧）在一般仿射下的像。

    P(t) = c + B·(cos t, sin t)，B = [a·û, ρ·a·v̂]（v̂ ⊥ û）。
    仿射后 B' = L·B，需要重新分解成

        B' = R(β) · diag(s0, s1) · （参数变换 θ(t)）

    因为对椭圆而言，只有「主轴方向 β、长短轴比 s1/s0、参数区间」
    是可表达的（QPainterPath 只能画轴对齐椭圆再旋转）：

        P(t) = c' + R(β)(s0·cos θ, s1·sin θ)

    θ(t) 由「像点在新椭圆上的角度」直接反解，不依赖 SVD 的符号：

        v(t) = R(-β)·M·(cos t, sin t)
        θ(t) = atan2(v_y/s1, v_x/s0)

    由于 M = U·S·Vᵀ，θ(t) 恰是仿射函数，斜率 = sign(det M)（±1），
    因此只需算 θ(t0)，再按 ε·(t1-t0) 推出 θ(t1)，天然不会跨 ±π 回绕。
    """
    amag = math.hypot(ax, ay)
    if amag < 1e-12:
        return None
    ux, uy = ax / amag, ay / amag
    vx, vy = -uy, ux
    bmag = abs(amag * ratio)
    B = np.array([[amag * ux, bmag * vx],
                  [amag * uy, bmag * vy]], dtype=np.float64)
    L = np.array([[A.a, A.b], [A.c, A.d]], dtype=np.float64)
    M = L @ B
    det_m = float(np.linalg.det(M))
    if abs(det_m) < 1e-18:
        return None

    u, s, _vt = np.linalg.svd(M)
    s0, s1 = float(s[0]), float(s[1])
    if s0 < 1e-12:
        return None

    # 主轴方向取 U 首列（椭圆关于主轴正负对称，U 含反射不影响主轴）。
    beta = math.atan2(u[1, 0], u[0, 0])
    cb, sb = math.cos(beta), math.sin(beta)

    def _theta(t: float) -> float:
        ct, st = math.cos(t), math.sin(t)
        mx = M[0, 0] * ct + M[0, 1] * st
        my = M[1, 0] * ct + M[1, 1] * st
        px = cb * mx + sb * my
        py = -sb * mx + cb * my
        return math.atan2(py / s1 if s1 > 1e-12 else 0.0,
                          px / s0 if s0 > 1e-12 else 1.0)

    theta0 = _theta(t0)
    eps = 1.0 if det_m > 0.0 else -1.0
    theta1 = theta0 + eps * (t1 - t0)

    nx, ny = A.apply(cx, cy)

    # 保证 ratio ≤ 1（长短轴语义）：若第二主轴更长则交换半轴，
    # 并把参数整体平移 -π/2（cos/sin 轴互换）。
    if s1 > s0:
        s0, s1 = s1, s0
        major = (u[0, 1] * s0, u[1, 1] * s0)
        theta0 -= math.pi / 2.0
        theta1 -= math.pi / 2.0
    else:
        major = (u[0, 0] * s0, u[1, 0] * s0)

    lo, hi = (theta0, theta1) if theta0 <= theta1 else (theta1, theta0)
    return ("ellipse", nx, ny, float(major[0]), float(major[1]), s1 / s0, lo, hi)

