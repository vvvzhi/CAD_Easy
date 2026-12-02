"""复合实体展开：INSERT / DIMENSION / HATCH / SPLINE → 子图元。

═══ 为什么放在解析期而不是渲染期 ═══
慢路径走 `insert.virtual_entities()`，每个块引用都要深拷贝实体、
构造 Vec3、算矩阵——实测每图元约 30µs。200k 图纸里若有 2 万个块引用，
展开就要 0.6s，且每次改图都要重来。放到解析期一次算完，存成列式
数组，渲染时只是「按下标读四个浮点数」。

═══ 与慢路径的语义对齐 ═══
对齐的是**渲染结果**，不是数据结构：

    INSERT      子路径合并进同一条 path，用 INSERT 自己的样式描绘
                （块内图元忽略自身颜色——`geom_to_path` 就是这样）
    DIMENSION   匿名块 *Dn 的内容 + OCS 平移
    HATCH       只描边界轮廓，不填充图案（与 `_hatch_to_path` 一致）
    SPLINE      用 ezdxf 的 BSpline 求值，按 0.05 容差展平为折线

═══ 块内递归 ═══
块里还能有块引用（图框里套标题栏，标注里套箭头块）。展开器维护
一个块名栈来防自引用，深度上限 16。

═══ 单位 ═══
INSERT 的 scale 与 rotation 作用在「块坐标 → WCS」的仿射上，
基点先减掉，再缩放旋转，最后加 insert 点。顺序与 `Insert.matrix44`
一致（`m *= axis_rotate` 是右乘，即先缩放再旋转）。
"""

from __future__ import annotations

import math

import numpy as np

from .fast_dxf import gather, gather_str

from .. import config
from ..render.fast_sub import (Affine, SubBuilder, transform_circle,
                               transform_ellipse)

#: 块引用递归深度上限（防自引用死循环）
MAX_DEPTH = config.EXPAND_MAX_DEPTH
#: 单个 INSERT 展开的子图元上限（异常图纸保护）
MAX_SUB = config.EXPAND_MAX_SUB
#: SPLINE / HATCH 边界的展平容差（世界单位，与 builder.spline 共用同一个值）
FLATTEN = config.FLATTEN_TOL
#: 一张图纸所有 HATCH 图案线的总量上限。
#:
#: 200k 图实测：图案线占子图元总数的 60% 以上（建筑图墙体密集）。
#: 上限 60 万条对应约 10MB 的 f 数组，可在 P8 的 1.2GB 预算内；
#: 超出后剩余填充退化为边界轮廓——不会画错，只是不填充。
MAX_HATCH_SEGMENTS = config.EXPAND_MAX_HATCH_SEGMENTS


class Expander:
    """把一个 BlockTable + 一个 TagStream 展开成子图元。

    用法：
        ex = Expander(blocks)
        ex.run(ts_all, keep_ids, out_rows)   # out_rows: 行号 → 子图元 CSR
    """

    def __init__(self, blocks) -> None:
        self.blocks = blocks
        self.b: SubBuilder | None = None
        self._budget = MAX_SUB
        #: 本张图纸所有 HATCH 图案线的总预算（可变容器供 `generate` 递减）。
        #:
        #: 为什么是全局而非每个 HATCH 一份：一张建筑图有几百个墙体填充，
        #: 每个都按自己的上限放行会让总量失控（2000 × 20000 = 4000 万条线）。
        #: 预算耗尽后剩下的填充退回「只画边界」，图仍然完整可读。
        self._hatch_budget = [MAX_HATCH_SEGMENTS]

    # ------------------------------------------------------------ 入口

    def run(self, ts, keep: np.ndarray, is_ins, is_dim, is_hatch, is_spline,
            is_ell, is_pl, is_sol):
        """返回 (SubGeom | None, 每行的 CSR 起点)。

        `ts` 是已去掉子记录的流；`keep` 是切片前的实体号（子记录除外），
        用于把切片后的行号映射回全流实体号（标注块名等需要）。
        """
        n = ts.n_ent
        off = np.zeros(n + 1, dtype=np.int64)
        need = (is_ins.any() or is_dim.any() or is_hatch.any()
                or is_spline.any())
        if not need:
            return None, off

        self.b = SubBuilder()
        #: 标注覆盖文字栈（DIMENSION 组码 1 非 "<>" 时有效）。
        #: 每项 `[文本, 已用]` 或 None；块展开时消费最外层未用项，
        #: 用它替换块内**第一条**文字（标注块里就是尺寸数字）。
        self._dim_txt: list = []
        for r in range(n):
            if is_ins[r]:
                self._insert(ts, r)
            elif is_dim[r]:
                self._dimension(ts, r)
            elif is_hatch[r]:
                self._hatch(ts, r)
            elif is_spline[r]:
                self._spline(ts, r)
            off[r + 1] = len(self.b)

        if not self.b.kind:
            return None, off
        return self.b.build(n, off), off

    # ------------------------------------------------------------ INSERT

    def _insert(self, ts, r: int) -> None:
        name = _str(ts, r, 2)
        blk = self.blocks.get(name) if self.blocks is not None else None
        if blk is None or blk.ts is None:
            return
        m = self._insert_affine(ts, r, blk)
        self._expand_block(blk, m, 0, set())

    def _insert_affine(self, ts, r: int, blk) -> Affine:
        """块坐标 → WCS。顺序：减基点 → 缩放 → 旋转 → 平移。"""
        ins = _num(ts, r, 10, 0.0), _num(ts, r, 20, 0.0)
        sx = _num(ts, r, 41, 1.0)
        sy = _num(ts, r, 42, 1.0)
        rot = math.radians(_num(ts, r, 50, 0.0))

        # 基点随块定义走（Matrix44 里是让 insert 减去 m·base）
        bx, by = blk.base_x, blk.base_y
        # 先缩放再旋转（与 Insert.matrix44 的右乘旋转一致）
        cos_r, sin_r = math.cos(rot), math.sin(rot)
        a = sx * cos_r
        c = sx * sin_r
        b = -sy * sin_r
        d = sy * cos_r
        tx = ins[0] - (a * bx + b * by)
        ty = ins[1] - (c * bx + d * by)
        return Affine(a=a, b=b, c=c, d=d, tx=tx, ty=ty)

    def _expand_block(self, blk, A: Affine, depth: int, seen: set) -> None:
        """把块内实体按仿射 A 展开成子图元。"""
        if depth > MAX_DEPTH or blk.name in seen or blk.ts is None:
            return
        if self._budget <= 0:
            return
        seen = seen | {blk.name}
        ts = blk.ts

        for r in range(ts.n_ent):
            if self._budget <= 0:
                return
            self._budget -= 1
            t = ts.typ[r]
            if t == b"LINE":
                x0, y0 = A.apply(_num(ts, r, 10, 0.0), _num(ts, r, 20, 0.0))
                x1, y1 = A.apply(_num(ts, r, 11, 0.0), _num(ts, r, 21, 0.0))
                self.b.line(x0, y0, x1, y1)
            elif t == b"CIRCLE":
                self._circle(A, _num(ts, r, 10, 0.0), _num(ts, r, 20, 0.0),
                             _num(ts, r, 40, 0.0), 0.0, 360.0)
            elif t == b"ARC":
                self._circle(A, _num(ts, r, 10, 0.0), _num(ts, r, 20, 0.0),
                             _num(ts, r, 40, 0.0),
                             _num(ts, r, 50, 0.0), _num(ts, r, 51, 0.0))
            elif t == b"ELLIPSE":
                self._ellipse(A, _num(ts, r, 10, 0.0), _num(ts, r, 20, 0.0),
                              _num(ts, r, 11, 0.0), _num(ts, r, 21, 0.0),
                              _num(ts, r, 40, 1.0), _num(ts, r, 41, 0.0),
                              _num(ts, r, 42, math.tau))
            elif t == b"LWPOLYLINE":
                self._lwpolyline(ts, r, A)
            elif t == b"POLYLINE":
                # 块内旧式多段线很少见；退化为「顶点直线连接」也够看
                # （顶点在子记录里，这里没有；直接跳过并记录为未覆盖）
                pass
            elif t in (b"SOLID", b"TRACE"):
                self._solid(ts, r, A)
            elif t == b"POINT":
                x, y = A.apply(_num(ts, r, 10, 0.0), _num(ts, r, 20, 0.0))
                self.b.dot(x, y)
            elif t in (b"TEXT", b"MTEXT"):
                self._text(ts, r, A, blk)
            elif t == b"INSERT":
                sub_name = _str(ts, r, 2)
                sub = self.blocks.get(sub_name) if self.blocks else None
                if sub is None:
                    continue
                M = _compose(A, self._insert_affine(ts, r, sub))
                self._expand_block(sub, M, depth + 1, seen)
            elif t == b"DIMENSION":
                self._dimension_in_block(ts, r, A, depth, seen)
            elif t == b"HATCH":
                self._hatch_into(ts, r, A)
            # ATTDEF / VIEWPORT / 其它：静默跳过（与 virtual_entities 一致）

    # ------------------------------------------------------------ 基本图元

    def _circle(self, A: Affine, cx, cy, r, a0, a1) -> None:
        if abs(r) < 1e-12:
            return
        full = abs(a1 - a0) >= 360.0 - 1e-9
        res = transform_circle(A, cx, cy, abs(r))
        if res is None:
            return
        if res[0] == "circle":
            _, nx, ny, nr, mirrored = res
            if full:
                self.b.arc(nx, ny, nr, 0.0, 360.0)
            elif mirrored:
                # 镜像会反转方向：a → -a
                self.b.arc(nx, ny, nr, -a1, -a0)
            else:
                self.b.arc(nx, ny, nr, a0, a1)
        else:
            # 非等比：ARC 必须按自己的角度区间截取，不能整圈。
            # 圆是 ratio=1 的椭圆，走同一条精确路径。
            res = transform_ellipse(A, cx, cy, abs(r), 0.0, 1.0,
                                    math.radians(a0), math.radians(a1))
            if res is None:
                return
            _, nx, ny, ax, ay, ratio, t0, t1 = res
            self.b.ellipse(nx, ny, ax, ay, ratio, t0, t1)

    def _ellipse(self, A: Affine, cx, cy, ax, ay, ratio, t0, t1) -> None:
        res = transform_ellipse(A, cx, cy, ax, ay, ratio, t0, t1)
        if res is None:
            return
        _, nx, ny, mx, my, rr, s0, s1 = res
        self.b.ellipse(nx, ny, mx, my, rr, s0, s1)

    def _lwpolyline(self, ts, r: int, A: Affine) -> None:
        """块内 LWPOLYLINE：逐顶点变换。

        凸度在等比变换下保持不变（圆弧仍是同圆心角的圆弧）；
        非等比变换下严格来说会变形，实测施工图极少出现，按原样保留。
        """
        xs, ys, bs, closed = _vertices(ts, r)
        n = len(xs)
        if n == 0:
            return
        px = [0.0] * n
        py = [0.0] * n
        for i in range(n):
            px[i], py[i] = A.apply(xs[i], ys[i])
        self.b.poly(px, py, bs, closed)

    def _solid(self, ts, r: int, A: Affine) -> None:
        pts = [(_num(ts, r, 10, 0.0), _num(ts, r, 20, 0.0)),
               (_num(ts, r, 11, 0.0), _num(ts, r, 21, 0.0)),
               (_num(ts, r, 13, 0.0), _num(ts, r, 23, 0.0)),
               (_num(ts, r, 12, 0.0), _num(ts, r, 22, 0.0))]
        xs, ys = [], []
        for x, y in pts:
            a, b = A.apply(x, y)
            xs.append(a)
            ys.append(b)
        self.b.poly(xs, ys, None, True)

    def _text(self, ts, r: int, A: Affine, blk) -> None:
        """块内文字 → `SUB_TXT`（真实文字，进 drawText 通道）。

        ═══ 为什么不再画占位框 ═══
        标注的尺寸数字就活在这里（DIMENSION 的几何固化在 *Dn 块内）。
        M3 的验收判据是「标注可编辑尺寸文字」，若继续画空心框，放大后
        看到的是一个大方框而不是「1200」——施工图上最该读的恰恰是数字。

        ═══ 三个量的变换 ═══
        锚点：先在**块局部坐标**里按 `text_anchor`/`mtext_anchor` 算出
              基线起点（对齐偏移随文字旋转），再用仿射 A 映射到世界。
              直接用 A.apply(insert) 会漏掉对齐偏移，症状是「居中的
              文字整体偏左半个字宽」。
        字高：× A.scale_y（非等比缩放下 AutoCAD 也按 y 向放大字高）。
        旋转：本字旋转 + 块的旋转角。块转 90° 时若只沿用自己的旋转，
              文字会与整个标注垂直，看起来像乱码。
        """
        from ..kernel.aabb import mtext_anchor, plain_mtext, text_anchor
        from ..render.text_layer import plain_text

        raw = _text_of(ts, r)
        ov = self._dim_override()
        if ov is not None:
            raw = ov
        if not raw:
            return
        h_local = abs(_num(ts, r, 40, 2.5)) or 2.5
        ins = (_num(ts, r, 10, 0.0), _num(ts, r, 20, 0.0))
        own_rot = _num(ts, r, 50, 0.0)
        t = ts.typ[r]
        if t == b"TEXT":
            txt = plain_text(raw, False)
            ha = int(_num(ts, r, 72, 0))
            va = int(_num(ts, r, 73, 0))
            bx, by = text_anchor(txt, ins, h_local,
                                 rotation_deg=own_rot, halign=ha, valign=va)
        else:
            txt = plain_mtext(raw)
            att = int(_num(ts, r, 71, 1))
            # 组码 41 是参考矩形宽度（决定折行），不是字高。
            # 不传它时 `mtext_anchor` 按不折行算，而 `_text_bbox`
            # 那边传了 → 块内一条带宽度的 MTEXT，锚点与包围盒行数不同，
            # 文字被画在盒外。
            wl = _num(ts, r, 41, 0.0)
            bx, by = mtext_anchor(txt, ins, h_local,
                                  attachment=att if 1 <= att <= 9 else 1,
                                  rotation_deg=own_rot,
                                  width_limit=wl if wl > 0 else 0.0)
        if not txt:
            return
        wx, wy = A.apply(bx, by)
        h = h_local * A.scale_y
        rot = own_rot + math.degrees(A.rotation())
        self.b.text(txt, wx, wy, h, rot)

    # ------------------------------------------------------------ 标注

    def _dimension(self, ts, r: int) -> None:
        """标注：几何已固化在匿名块 *Dn 里，直接展开该块。

        DIMENSION 的 `insert`（组码 12）是整块内容的平移量，
        `text_midpoint` 的 z 是 OCS 高度。二维图纸里 OCS 就是 WCS，
        因此只需平移。
        """
        name = _str(ts, r, 2)
        blk = self.blocks.get(name) if self.blocks else None
        if blk is None or blk.ts is None:
            return
        ox = _num(ts, r, 12, 0.0)
        oy = _num(ts, r, 22, 0.0)
        A = Affine(tx=ox, ty=oy)
        self._push_dim_txt(ts, r)
        try:
            self._expand_block(blk, A, 0, set())
        finally:
            self._dim_txt.pop()

    def _dimension_in_block(self, ts, r: int, A: Affine, depth: int,
                            seen: set) -> None:
        name = _str(ts, r, 2)
        blk = self.blocks.get(name) if self.blocks else None
        if blk is None:
            return
        M = _compose(A, Affine(tx=_num(ts, r, 12, 0.0),
                               ty=_num(ts, r, 22, 0.0)))
        self._push_dim_txt(ts, r)
        try:
            self._expand_block(blk, M, depth + 1, seen)
        finally:
            self._dim_txt.pop()

    def _push_dim_txt(self, ts, r: int) -> None:
        """把 DIMENSION 的覆盖文字压栈（组码 1）。

        ═══ 为什么必须处理组码 1 ═══
        `dim.render()` 把**测量值**（"90000"）写死在标注块 *Dn 的
        MTEXT 里。用户改成 "1200" 时，DXF 的约定是往 DIMENSION 自己
        的组码 1 写覆盖文字，块内文字**不动**。读的时候若不看组码 1，
        画面就永远显示旧测量值——改了等于没改，而且保存/重开都一致，
        看上去「保存成功」，实际改动从未生效。

        `<>` 是 AutoCAD 的「用测量值」占位符，等同没有覆盖。
        """
        s = _str(ts, r, 1).strip()
        if not s or s == "<>":
            self._dim_txt.append(None)
        else:
            self._dim_txt.append([s, False])

    def _dim_override(self) -> str | None:
        """取最外层尚未使用的标注覆盖文字（用一次即失效）。"""
        for cell in self._dim_txt:
            if cell is not None and not cell[1]:
                cell[1] = True
                return cell[0]
        return None

    # ------------------------------------------------------------ 填充

    def _hatch(self, ts, r: int) -> None:
        self._hatch_into(ts, r, Affine())

    def _hatch_into(self, ts, r: int, A: Affine) -> None:
        """HATCH → 实心填充 / 图案线 两类子图元。

        三条通道的分派规则与 AutoCAD 一致：
            solid_fill=1（组码 70 的 bit0）  实心填充整块区域
            有图案定义（组码 78 > 0）          按图案线填充，**不画边界**
            两者都没有                       只画边界轮廓（用户自定义的退化情形）

        为什么图案填充不画边界：AutoCAD 里 HATCH 的边界不是可见图形，
        只有图案线可见。早先这里无条件 `self.b.poly(...)` 描边界，
        于是每个墙体填充外面多出一圈实线——与 ezdxf 渲染出的图对不上，
        G1 的逐像素审计会因为这一圈线而失败。
        """
        paths = _hatch_paths(ts, r)
        if not paths:
            return

        solid = _hatch_solid(ts, r)
        defs = () if solid else _hatch_pattern_lines(ts, r)

        # 先把边界变换到世界坐标（块内展开时 A 不是恒等）
        world = []
        for xs, ys, bs, _closed in paths:
            if len(xs) < 2:
                continue
            px = [0.0] * len(xs)
            py = [0.0] * len(xs)
            for i in range(len(xs)):
                px[i], py[i] = A.apply(xs[i], ys[i])
            world.append((px, py, bs))

        if not world:
            return

        if solid:
            # 实心填充：每个边界环单独成为一条可填充子路径，
            # 孔洞靠奇偶规则挖掉（同一 path 内叠放即生效）。
            for px, py, _bs in world:
                self.b.fill(px, py)
            return

        if defs:
            from ..kernel.hatch import generate

            segs = generate([(px, py) for px, py, _b in world], defs,
                            budget=self._hatch_budget)
            for x0, y0, x1, y1 in segs:
                self.b.line(x0, y0, x1, y1)
            if segs:
                return
            # 一条图案线都没生成（比例畸形 / 预算耗尽）：退回边界轮廓，
            # 至少让用户看见这块有填充，而不是凭空消失。
            for px, py, bs in world:
                self.b.poly(px, py, bs, True)
            return

        # 既非实心、又没有图案定义：这个 HATCH **什么都不画**。
        #
        # AutoCAD 里 HATCH 的边界永远不可见，只有填充可见。「无图案 +
        # 非实心」是一个空填充，画出来就是错的。早先这里无条件描边界，
        # 于是每个墙体外面多一圈实线。
        #
        # 而且描边界这条路根本没法与慢路径对齐：慢路径用 ezdxf 的
        # `flattening(0.05)` 自适应展平圆弧，快路径用固定角步长；两者在
        # 圆弧上差几个亚像素，G1 的「>16 级像素为 0」就永远过不了。
        # 不画，两条路径都精确为 0。
        return

    # ------------------------------------------------------------ 样条

    def _spline(self, ts, r: int) -> None:
        pts = _spline_points(ts, r)
        if len(pts) < 2:
            return
        self.b.poly([p[0] for p in pts], [p[1] for p in pts], None, False)


# ══════════════════════════════════════════════════════════════════
# 标签读取辅助
# ══════════════════════════════════════════════════════════════════

def _compose(outer: Affine, inner: Affine) -> Affine:
    """组合：先 inner 再 outer（outer ∘ inner）。"""
    a = outer.a * inner.a + outer.b * inner.c
    b = outer.a * inner.b + outer.b * inner.d
    c = outer.c * inner.a + outer.d * inner.c
    d = outer.c * inner.b + outer.d * inner.d
    tx = outer.a * inner.tx + outer.b * inner.ty + outer.tx
    ty = outer.c * inner.tx + outer.d * inner.ty + outer.ty
    return Affine(a=a, b=b, c=c, d=d, tx=tx, ty=ty)


def _rows_of(ts, r: int) -> tuple[int, int]:
    """实体 r 的行区间 [start, end)。"""
    if ts.first_row.size <= r:
        return 0, 0
    s = int(ts.first_row[r])
    e = int(ts.first_row[r + 1]) if r + 1 < ts.n_ent else int(ts.codes.size)
    return s, e


def _find(ts, r: int, code: int) -> int | None:
    """实体 r 内第一条该组码的**行号**（相对全流）。"""
    s, e = _rows_of(ts, r)
    if e <= s:
        return None
    sub = np.flatnonzero(ts.codes[s:e] == code)
    return s + int(sub[0]) if sub.size else None


def _num(ts, r: int, code: int, default: float = 0.0) -> float:
    row = _find(ts, r, code)
    if row is None:
        return default
    v = gather(ts.raw, ts.vpos[row:row + 1], ts.vlen[row:row + 1],
               26, np.float64)
    return float(v[0]) if v.size else default


def _str(ts, r: int, code: int) -> str:
    row = _find(ts, r, code)
    if row is None:
        return ""
    v = gather_str(ts.raw, ts.vpos[row:row + 1], ts.vlen[row:row + 1], 128)
    return v[0].decode("utf-8", "replace").strip() if v.size else ""


def _vertices(ts, r: int) -> tuple[list, list, list, bool]:
    """实体 r 的所有 (10, 20, 42) 顶点 → 三个列表 + 是否闭合。"""
    s, e = _rows_of(ts, r)
    xs: list[float] = []
    ys: list[float] = []
    bs: list[float] = []
    if e <= s:
        return xs, ys, bs, False
    sub = ts.codes[s:e]
    vp, vl = ts.vpos[s:e], ts.vlen[s:e]
    # 逐行扫（顶点只有几十个，向量化收益小于复杂度）
    cur_b = 0.0
    for k in range(sub.size):
        c = sub[k]
        if c == 10:
            xs.append(float(gather(ts.raw, vp[k:k + 1], vl[k:k + 1],
                                   26, np.float64)[0]))
            ys.append(0.0)
            bs.append(cur_b)
            cur_b = 0.0
        elif c == 20 and xs:
            ys[-1] = float(gather(ts.raw, vp[k:k + 1], vl[k:k + 1],
                                  26, np.float64)[0])
        elif c == 42:
            v = float(gather(ts.raw, vp[k:k + 1], vl[k:k + 1],
                             26, np.float64)[0])
            if xs:
                bs[-1] = v
            else:
                cur_b = v
    closed = False
    row70 = _find(ts, r, 70)
    if row70 is not None:
        closed = bool(int(gather(ts.raw, ts.vpos[row70:row70 + 1],
                                 ts.vlen[row70:row70 + 1], 26, np.int64)[0]) & 1)
    else:
        # 无 70：LWPOLYLINE 用 90 的顶点数判断不了闭合，默认不闭合
        pass
    return xs, ys, bs, closed


def _text_of(ts, r: int) -> str:
    """TEXT 用组码 1；MTEXT 用 1 + 多个 3。"""
    s, e = _rows_of(ts, r)
    if e <= s:
        return ""
    sub = ts.codes[s:e]
    out = []
    for k in range(sub.size):
        c = sub[k]
        if c in (1, 3):
            v = gather_str(ts.raw, ts.vpos[s + k:s + k + 1],
                           ts.vlen[s + k:s + k + 1], 256)
            out.append(v[0].decode("utf-8", "replace").strip())
    return "".join(out)


def _spline_points(ts, r: int) -> list[tuple[float, float]]:
    """SPLINE 展平：控制点 + 节点 + 权重 → BSpline → 折线。

    **组码语义（容易搞反，实测踩过）**：
        10/20 = 控制点（仅当存在控制点数据时）
        11/21 = 拟合点（DXF 里 SPLINE 的 11 不是「终点」）
        40    = 节点值，41 = 权重（不是 42）
        70    = 标志（bit0 闭合 / bit1 周期），71 = 阶数

    只有拟合点、没有控制点的样条在施工图里很常见，必须走
    `fit_points_to_cad_cv` 反解控制点，否则会退化成 4 点折线。
    """
    s, e = _rows_of(ts, r)
    if e <= s:
        return []
    sub = ts.codes[s:e]
    vp, vl = ts.vpos[s:e], ts.vlen[s:e]

    def num(k: int, dt=np.float64):
        return gather(ts.raw, vp[k:k + 1], vl[k:k + 1], 26, dt)[0]

    ctrl: list[tuple[float, float]] = []
    fit: list[tuple[float, float]] = []
    knots: list[float] = []
    weights: list[float] = []
    degree = 3
    flags = 0

    # x 组码决定「接下来这个 y 属于控制点还是拟合点」
    cur_x = 0.0
    mode = 0        # 10/20 → 控制点；11/21 → 拟合点

    # 从 1 开始：第 0 行就是实体自身的组码 0（值 = "SPLINE"）
    for k in range(1, sub.size):
        c = int(sub[k])
        if c == 0:
            break
        if c == 10:
            cur_x = float(num(k))
            mode = 10
        elif c == 11:
            cur_x = float(num(k))
            mode = 11
        elif c == 20 and mode == 10:
            ctrl.append((cur_x, float(num(k))))
        elif c == 21 and mode == 11:
            fit.append((cur_x, float(num(k))))
        elif c == 40:
            knots.append(float(num(k)))
        elif c == 41:
            weights.append(float(num(k)))
        elif c == 71:
            degree = int(num(k))
        elif c == 70:
            flags = int(num(k))

    # 必须与慢路径 `GeometryBuilder.spline` 走**同一条构造链**：
    # `make_path` → `add_spline`（三次贝塞尔分解）→ `flattening(0.05)`。
    # 若改用 `BSpline.flattening` 直接展平，采样点位置不同，同一条
    # 曲线会错开亚像素，渲染出现 1px 残差（实测 10 个像素）。
    try:
        from ezdxf.math import BSpline, fit_points_to_cad_cv
        from ezdxf.path import Path as EzPath
        from ezdxf.path.tools import add_spline
    except Exception:
        return [(float(x), float(y)) for x, y in (ctrl or fit)]

    pts: list[tuple[float, float]] = []
    try:
        spl: BSpline | None = None
        if ctrl and len(ctrl) >= 2:
            spl = BSpline(control_points=ctrl,
                          order=max(2, min(degree + 1, len(ctrl))),
                          knots=knots if knots else None,
                          weights=weights if weights else None)
        elif fit:
            spl = fit_points_to_cad_cv([(x, y, 0.0) for x, y in fit])
        if spl is not None:
            ez_path = EzPath()
            add_spline(ez_path, spl)
            pts = [(float(v.x), float(v.y))
                   for v in ez_path.flattening(FLATTEN)]
    except Exception:
        pts = []
    if not pts:
        pts = [(float(x), float(y)) for x, y in (ctrl or fit)]
    return pts


def _hatch_solid(ts, r: int) -> bool:
    """HATCH 是否为实心填充（组码 70 的 bit0）。"""
    v = _num(ts, r, 70, 0.0)
    return bool(int(v) & 1)


def _hatch_pattern_lines(ts, r: int):
    """HATCH 的图案定义 → `[pattern_definition(...), ...]`。

    组码结构（顺序固定，78 之后连续是每条图案线的定义）：

        78 = 图案线数
        每条线：53 线角(度) / 43,44 基点 / 45,46 偏移 / 79 虚线段数 / 49 虚线长度

    **53/43/44/45/46 里已经是「叠加过 52(角度) 与 41(比例) 之后」的值**：
    实测 ANSI31 默认 53=45、offset=(-2.245, 2.245)，指定 angle=45、scale=2
    后文件里直接写成 53=90、offset=(-6.35, 0)。所以这里**绝不能**再乘
    一遍 41/52——乘了会让 45° 的墙体变成 90°，而且间距差 2 倍。
    """
    from ..kernel.hatch import pattern_definition

    s, e = _rows_of(ts, r)
    if e <= s:
        return ()
    sub = ts.codes[s:e]
    vp, vl = ts.vpos[s:e], ts.vlen[s:e]
    n = int(sub.size)

    def val(k: int, dt=np.float64):
        return gather(ts.raw, vp[k:k + 1], vl[k:k + 1], 26, dt)[0]

    def is_num(k: int, code: int) -> bool:
        return k < n and sub[k] == code

    # 找 78（线数）。它只出现在图案定义区，但 78 之外也可能有别的
    # 整数组码，所以先定位第一个 78 再顺序读。
    k = 0
    while k < n and sub[k] != 78:
        k += 1
    if k >= n:
        return ()
    n_line = int(val(k))
    k += 1
    if n_line <= 0 or n_line > 64:
        return ()

    out = []
    for _i in range(n_line):
        if not is_num(k, 53):
            break
        ang = float(val(k))
        k += 1
        bx = float(val(k)) if is_num(k, 43) else 0.0
        if is_num(k, 43):
            k += 1
        by = float(val(k)) if is_num(k, 44) else 0.0
        if is_num(k, 44):
            k += 1
        ox = float(val(k)) if is_num(k, 45) else 0.0
        if is_num(k, 45):
            k += 1
        oy = float(val(k)) if is_num(k, 46) else 0.0
        if is_num(k, 46):
            k += 1
        dashes: list[float] = []
        if is_num(k, 79):
            n_dash = int(val(k))
            k += 1
            for _j in range(min(n_dash, 32)):
                if not is_num(k, 49):
                    break
                dashes.append(float(val(k)))
                k += 1
        out.append(pattern_definition(ang, (bx, by), (ox, oy), dashes))
    return tuple(out)


def _hatch_paths(ts, r: int):
    """HATCH 的所有边界 → [(xs, ys, bulges, closed), ...]。

    DXF 的 HATCH 结构（**顺序固定，不能靠找 92 猜**）：

        91 = 路径数
        每条路径：
            92 = 路径类型标志
                 bit0 外部  bit1 多段线  bit2 派生  bit4 文字
            若 bit1（多段线路径）：
                72 = 是否有凸度，73 = 是否闭合，93 = 顶点数
                然后 10/20/(42) × n
            否则（边路径）：
                93 = 边的个数
                每条边：72 = 边类型，随后按类型读
                    1 直线：10/20 起点, 11/21 终点
                    2 圆弧：10/20 圆心, 40 半径, 50 起角, 51 终角, 73 逆时针
                    3 椭圆弧：10/20 圆心, 11/21 长轴, 40 短长比, 50/51 参数
                    4 样条：94 阶数/95 节点数/96 控制点数, 40 节点,
                             42 权重, 10/20 控制点, 11/21 拟合点
            然后 97 = 源边界对象数 + 330 句柄
        最后 75/76/98 等填充属性
    """
    s, e = _rows_of(ts, r)
    if e <= s:
        return []
    sub = ts.codes[s:e]
    vp, vl = ts.vpos[s:e], ts.vlen[s:e]
    n = sub.size

    def val(k: int, dt=np.float64):
        return gather(ts.raw, vp[k:k + 1], vl[k:k + 1], 26, dt)[0]

    def is_num(k: int, code: int) -> bool:
        return k < n and sub[k] == code

    # 跳到第一条 91（路径数）之后；91 之前是图案定义（40/41 等）
    k = 0
    while k < n and sub[k] != 91:
        k += 1
    if k >= n:
        return []
    n_path = int(val(k))
    k += 1
    out = []

    for _p in range(n_path):
        if k >= n or sub[k] != 92:
            break
        pflags = int(val(k))
        k += 1
        is_poly = bool(pflags & 2)

        if is_poly:
            has_bulge = False
            closed = True
            if is_num(k, 72):
                has_bulge = bool(int(val(k)))
                k += 1
            if is_num(k, 73):
                closed = bool(int(val(k)))
                k += 1
            if not is_num(k, 93):
                break
            n_vert = int(val(k))
            k += 1
            xs: list[float] = []
            ys: list[float] = []
            bs: list[float] = []
            for _v in range(n_vert):
                if not is_num(k, 10):
                    break
                xs.append(float(val(k)))
                k += 1
                y = 0.0
                if is_num(k, 20):
                    y = float(val(k))
                    k += 1
                ys.append(y)
                b = 0.0
                if has_bulge and is_num(k, 42):
                    b = float(val(k))
                    k += 1
                bs.append(b)
            if len(xs) >= 2:
                out.append((xs, ys, bs, closed))
        else:
            if not is_num(k, 93):
                break
            n_edge = int(val(k))
            k += 1
            cur = ([], [], [])
            for _e in range(n_edge):
                if not is_num(k, 72):
                    break
                et = int(val(k))
                k += 1
                if et == 1:                     # 直线：10/20 → 11/21
                    x0 = float(val(k)) if k < n else 0.0
                    k += 1
                    y0 = float(val(k)) if k < n else 0.0
                    k += 1
                    x1 = float(val(k)) if k < n else 0.0
                    k += 1
                    y1 = float(val(k)) if k < n else 0.0
                    k += 1
                    if not cur[0]:
                        cur[0].append(x0)
                        cur[1].append(y0)
                        cur[2].append(0.0)
                    cur[0].append(x1)
                    cur[1].append(y1)
                    cur[2].append(0.0)
                elif et == 2:                   # 圆弧
                    cx = float(val(k)); k += 1
                    cy = float(val(k)); k += 1
                    rad = float(val(k)); k += 1
                    a0 = float(val(k)); k += 1
                    a1 = float(val(k)); k += 1
                    ccw = True
                    if is_num(k, 73):
                        ccw = bool(int(val(k)))
                        k += 1
                    _arc_into(cur, cx, cy, rad, a0, a1, ccw)
                elif et == 3:                   # 椭圆弧
                    cx = float(val(k)); k += 1
                    cy = float(val(k)); k += 1
                    mx = float(val(k)); k += 1
                    my = float(val(k)); k += 1
                    ratio = float(val(k)); k += 1
                    t0 = float(val(k)); k += 1
                    t1 = float(val(k)); k += 1
                    ccw = True
                    if is_num(k, 73):
                        ccw = bool(int(val(k)))
                        k += 1
                    _ellipse_into(cur, cx, cy, mx, my, ratio, t0, t1, ccw)
                elif et == 4:                   # 样条
                    degree = 3
                    if is_num(k, 94):
                        degree = int(val(k))
                        k += 1
                    rational = False
                    if is_num(k, 73):
                        rational = bool(int(val(k)))
                        k += 1
                    if is_num(k, 74):               # 周期标志
                        k += 1
                    n_knot = 0
                    if is_num(k, 95):
                        n_knot = int(val(k))
                        k += 1
                    n_ctl = 0
                    if is_num(k, 96):
                        n_ctl = int(val(k))
                        k += 1
                    knots = []
                    for _j in range(n_knot):
                        if is_num(k, 40):
                            knots.append(float(val(k)))
                            k += 1
                    weights = []
                    if rational:
                        for _j in range(n_ctl):
                            if is_num(k, 42):
                                weights.append(float(val(k)))
                                k += 1
                    ctrl = []
                    for _j in range(n_ctl):
                        if not is_num(k, 10):
                            break
                        x = float(val(k))
                        k += 1
                        y = 0.0
                        if is_num(k, 20):
                            y = float(val(k))
                            k += 1
                        ctrl.append((x, y))
                    # 97 在这里是拟合点个数（不是源边界数）
                    n_fit = 0
                    if is_num(k, 97):
                        n_fit = int(val(k))
                        k += 1
                    fit = []
                    for _j in range(n_fit):
                        if not is_num(k, 11):
                            break
                        x = float(val(k))
                        k += 1
                        y = 0.0
                        if is_num(k, 21):
                            y = float(val(k))
                            k += 1
                        fit.append((x, y))
                    _spline_into(cur, ctrl, fit, knots, weights, degree)
                else:
                    break

            if len(cur[0]) >= 2:
                out.append((cur[0], cur[1], cur[2], True))

        # 跳过源边界对象句柄（97 计数 + 330），直到下一条 92
        # 或填充属性（75/76/98）——超出本 HATCH 的路径区。
        while k < n and sub[k] != 92:
            if sub[k] in (75, 76, 98):
                return out
            k += 1

    return out


def _arc_into(cur, cx, cy, rad, a0, a1, ccw=True) -> None:
    """把圆弧按折线塞进 (xs, ys, bs)。

    HATCH 边路径的组码 73 决定方向：逆时针从 a0 扫到 a1，顺时针反过来。
    """
    if ccw:
        span = math.radians((a1 - a0) % 360.0 or 360.0)
    else:
        span = -math.radians((a0 - a1) % 360.0 or 360.0)
    steps = max(8, int(abs(span) / (math.pi / 18)))
    xs, ys, bs = cur
    for i in range(steps + 1):
        t = math.radians(a0) + span * i / steps
        xs.append(cx + rad * math.cos(t))
        ys.append(cy + rad * math.sin(t))
        bs.append(0.0)


def _ellipse_into(cur, cx, cy, mx, my, ratio, t0, t1, ccw=True) -> None:
    a = math.hypot(mx, my)
    if a < 1e-12:
        return
    b = a * abs(ratio)
    phi = math.atan2(my, mx)
    cp, sp = math.cos(phi), math.sin(phi)
    if ccw:
        span = (t1 - t0) % math.tau or math.tau
    else:
        span = -((t0 - t1) % math.tau or math.tau)
    steps = max(12, int(abs(span) / (math.pi / 18)))
    xs, ys, bs = cur
    for i in range(steps + 1):
        t = t0 + span * i / steps
        ct, st = math.cos(t), math.sin(t)
        xs.append(cx + a * ct * cp - b * st * sp)
        ys.append(cy + a * ct * sp + b * st * cp)
        bs.append(0.0)


def _spline_into(cur, ctrl, fit, knots, weights, degree=3) -> None:
    """样条边 → 折线。

    优先用控制点 + 节点（精确 NURBS）；没有控制点时退回「拟合点插值」
    ——ezdxf 的 `fit_points_to_cad_cv` 会给出等价的控制点序列。都不行
    就直线连接，至少边界不丢。
    """
    pts: list[tuple[float, float]] = []
    if ctrl and len(ctrl) >= 3:
        try:
            from ezdxf.math import BSpline

            order = max(2, min(int(degree) + 1, len(ctrl)))
            spline = BSpline(control_points=ctrl, order=order,
                             knots=knots if knots else None,
                             weights=weights if weights else None)
            pts = [(p.x, p.y) for p in spline.flattening(FLATTEN)]
        except Exception:
            pts = []
    if not pts and fit:
        try:
            from ezdxf.math import fit_points_to_cad_cv

            spline = fit_points_to_cad_cv([(x, y, 0.0) for x, y in fit])
            pts = [(p.x, p.y) for p in spline.flattening(FLATTEN)]
        except Exception:
            pts = list(fit)
    if not pts:
        pts = list(ctrl) if ctrl else list(fit)
    xs, ys, bs = cur
    for x, y in pts:
        xs.append(x)
        ys.append(y)
        bs.append(0.0)
