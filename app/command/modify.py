"""修改命令：移动 / 复制 / 旋转 / 缩放。

═══ 为什么旋转要用「矩阵」而不是「角度增减」═══
撤销靠记录原值精确还原，所以正向变换怎么算不影响正确性；但
**复制**没有原值可记（新行没有"旧值"），只能整行重建。
因此变换一律走「取参数 → 变换 → 写回」，两条路径共用同一份数学。

═══ 圆弧/椭圆的旋转是特例 ═══
圆弧只存圆心 + 半径 + 起止角，旋转时角度要加 rotation；
若按「变换三个点」处理，起止角与圆心会不一致。
"""

from __future__ import annotations

import math

import numpy as np

from .base import Command, CommandError


class TransformCommand(Command):
    """对一组实体做仿射变换（模板方法）。

    子类实现 `_xform_point`、`_xform_angle`、`_xform_scale`，
    由本类统一处理各类实体的列读写。
    """

    name = "变换"
    edits_entities = True

    def __init__(self, handles: list[str]) -> None:
        super().__init__()
        self.handles = handles

    def target_handles(self):
        return list(getattr(self, "handles", ()))

    # ---- 子类实现 ----
    def _xform_point(self, x: float, y: float) -> tuple[float, float]:
        raise NotImplementedError

    def _xform_delta(self, dx: float, dy: float) -> tuple[float, float]:
        """向量变换（平移不变，旋转/缩放与点不同）。"""
        return self._xform_point(dx, dy)

    def _angle_delta(self) -> float:
        """圆弧角度的增量（度）。"""
        return 0.0

    def _radius_scale(self) -> float:
        return 1.0

    def _xform_arc_angles(self, a0: float, a1: float):
        """圆弧起止角的变换（默认只加增量；镜像等翻向操作覆盖它）。"""
        d = self._angle_delta()
        return (a0 + d, a1 + d)

    def _center(self) -> tuple[float, float]:
        """变换中心。平移用不到；旋转/缩放各自覆盖。"""
        return (0.0, 0.0)

    # ---- 模板 ----
    def _run(self, tx) -> str:
        t = self.table
        if not self.handles:
            raise CommandError("没有选中实体")
        rows = [t.row_of(h) for h in self.handles]
        F = t.F
        rs = self._radius_scale()
        d_ang = self._angle_delta()

        for r in rows:
            ty = t.type_of(r)
            x, y = float(F.p0x[r]), float(F.p0y[r])

            if ty == "LINE":
                nx, ny = self._xform_point(x, y)
                ex, ey = float(F.p1x[r]), float(F.p1y[r])
                nex, ney = self._xform_point(ex, ey)
                tx.write("p0x", r, nx, row=r)
                tx.write("p0y", r, ny, row=r)
                tx.write("p1x", r, nex, row=r)
                tx.write("p1y", r, ney, row=r)
                tx.note_row(r, {10: float(nx), 20: float(ny),
                                11: float(nex), 21: float(ney)})

            elif ty in ("CIRCLE", "ARC"):
                nx, ny = self._xform_point(x, y)
                tx.write("p0x", r, nx, row=r)
                tx.write("p0y", r, ny, row=r)
                codes = {10: float(nx), 20: float(ny)}
                nr = float(F.radius[r]) * rs
                if rs != 1.0:
                    tx.write("radius", r, nr, row=r)
                    codes[40] = float(nr)
                if ty == "ARC":
                    a0, a1 = self._xform_arc_angles(
                        float(F.a0[r]), float(F.a1[r]))
                    if a0 != float(F.a0[r]) or a1 != float(F.a1[r]):
                        tx.write("a0", r, a0, row=r)
                        tx.write("a1", r, a1, row=r)
                        codes[50] = float(a0)
                        codes[51] = float(a1)
                tx.note_row(r, codes)

            elif ty == "POINT":
                nx, ny = self._xform_point(x, y)
                tx.write("p0x", r, nx, row=r)
                tx.write("p0y", r, ny, row=r)
                tx.note_row(r, {10: float(nx), 20: float(ny)})

            elif ty in ("TEXT", "MTEXT", "ATTRIB"):
                nx, ny = self._xform_point(x, y)
                tx.write("p0x", r, nx, row=r)
                tx.write("p0y", r, ny, row=r)
                codes = {10: float(nx), 20: float(ny)}
                if d_ang != 0.0:
                    rot = float(F.t_rot[r]) if F.t_rot is not None else 0.0
                    tx.write("t_rot", r, rot + d_ang, row=r)
                    codes[50] = float(rot + d_ang)
                if rs != 1.0:
                    h = float(F.t_height[r]) if F.t_height is not None else 2.5
                    tx.write("t_height", r, h * rs, row=r)
                    codes[40] = float(h * rs)
                tx.note_row(r, codes)

            elif ty in ("LWPOLYLINE", "POLYLINE"):
                self._xform_vertices(tx, r)

            elif ty in ("SOLID", "TRACE"):
                self._xform_vertices(tx, r)

            else:
                # 复合实体（INSERT/HATCH/SPLINE/DIMENSION）：整体平移即可，
                # 子图元表跟着走（`EditTable.translate` 已处理）。
                if isinstance(self, MoveCommand):
                    # 必须把 tx 传进去：`translate` 会改 p0x/p0y、子图元顶点池
                    # 和子图元的 f，全都要进撤销栈。早先这里是
                    # `t.translate(r, dx, dy)`（无 tx），`translate` 就直接写
                    # 数组、一条 Delta 都不记 —— 撤销后实体留在新位置，
                    # 撤销栈却以为成功了（返回「撤销：移动 1 个实体」）。
                    t.translate(r, float(self._dx), float(self._dy), tx)
                    tx.note_row(r, {10: float(F.p0x[r]), 20: float(F.p0y[r])})
                else:
                    # 旋转 / 缩放：绕 (cx, cy) 变换子图元，并把累计量记到
                    # `xform_a/xform_k`（保存时据此重写标签）。
                    # DIMENSION 在 transform_composite 里抛 EditError。
                    from .editable import EditError

                    cx, cy = self._center()
                    try:
                        t.transform_composite(
                            r, angle=self._angle_delta(),
                            factor=self._radius_scale(), cx=cx, cy=cy, tx=tx)
                    except EditError as exc:
                        raise CommandError(str(exc)) from exc
                    tx.note_row(r, {10: float(F.p0x[r]), 20: float(F.p0y[r])})

            t.recompute_aabb(r, tx)
        return f"{self.name} {len(rows)} 个实体"

    def _xform_vertices(self, tx, r: int) -> None:
        t = self.table
        _, slot = t.slot_of(r)
        a, b = t.slot_range(slot)
        F = t.F
        xs = F.vert_x[a:b].copy()
        ys = F.vert_y[a:b].copy()
        rs = self._radius_scale()
        for k in range(b - a):
            nx, ny = self._xform_point(float(xs[k]), float(ys[k]))
            xs[k] = nx
            ys[k] = ny
        # tx.write 记录的是整个切片（一个 Delta），比逐点记 2N 个 Delta 省
        tx.write("vert_x", slice(a, b), xs, row=r)
        tx.write("vert_y", slice(a, b), ys, row=r)
        if rs != 1.0 and F.vert_b is not None:
            # 凸度是「相对弦长的比例」，等比缩放时不变，无需处理。
            pass
        # 顶点坐标按序写回组码（10/20 重复出现，必须按序号）
        codes = {}
        for k in range(b - a):
            codes[(10, k)] = float(xs[k])
            codes[(20, k)] = float(ys[k])
        tx.note_row(r, codes)


class MoveCommand(TransformCommand):
    name = "移动"

    def __init__(self, handles: list[str], dx: float, dy: float) -> None:
        super().__init__(handles)
        self._dx, self._dy = float(dx), float(dy)

    def _xform_point(self, x, y):
        return (x + self._dx, y + self._dy)

    def _xform_delta(self, dx, dy):
        return (dx, dy)


class RotateCommand(TransformCommand):
    name = "旋转"

    def __init__(self, handles: list[str], cx: float, cy: float,
                 angle_deg: float) -> None:
        super().__init__(handles)
        self._cx, self._cy = float(cx), float(cy)
        self._ang = float(angle_deg)
        self._cos = math.cos(math.radians(self._ang))
        self._sin = math.sin(math.radians(self._ang))

    def _xform_point(self, x, y):
        dx, dy = x - self._cx, y - self._cy
        return (self._cx + dx * self._cos - dy * self._sin,
                self._cy + dx * self._sin + dy * self._cos)

    def _xform_delta(self, dx, dy):
        return (dx * self._cos - dy * self._sin,
                dx * self._sin + dy * self._cos)

    def _angle_delta(self) -> float:
        return self._ang

    def _radius_scale(self) -> float:
        return 1.0

    def _center(self) -> tuple[float, float]:
        return (self._cx, self._cy)


class ScaleCommand(TransformCommand):
    name = "缩放"

    def __init__(self, handles: list[str], cx: float, cy: float,
                 factor: float) -> None:
        super().__init__(handles)
        if factor <= 0:
            raise CommandError("缩放比例必须大于 0")
        self._cx, self._cy = float(cx), float(cy)
        self._k = float(factor)

    def _xform_point(self, x, y):
        return (self._cx + (x - self._cx) * self._k,
                self._cy + (y - self._cy) * self._k)

    def _xform_delta(self, dx, dy):
        return (dx * self._k, dy * self._k)

    def _radius_scale(self) -> float:
        return self._k

    def _center(self) -> tuple[float, float]:
        return (self._cx, self._cy)


#: 复制时走「整段克隆」的复合实体类型。这些类型的几何不在
#: `p0x/p1x/...` 这些标量列里：标注固化在 `*Dn` 块、块引用要展开块、
#: 填充的边界是重复组码。早先它们全部抛 `CommandError("暂不支持复制")`
#: —— 而实际使用里「复制一条标注再改尺寸」比「重新点六次」常见得多。
_CLONE_KINDS = frozenset(("DIMENSION", "INSERT", "HATCH", "SPLINE"))


class CopyCommand(Command):
    """复制实体（新行，不是改原行）。

    与变换命令的区别：副本是**新行**，撤销时要把它们摘掉，
    所以必须 `mark_structural()`（复制的撤销改变了实体数）。
    """

    name = "复制"

    def __init__(self, handles: list[str], dx: float = 0.0,
                 dy: float = 0.0) -> None:
        super().__init__()
        self.handles = handles
        self._dx, self._dy = float(dx), float(dy)

    def _run(self, tx) -> str:
        from .draw import (_clone_composite, _geom_arc, _geom_circle,
                           _geom_line, _geom_lwpolyline, _geom_point,
                           _geom_text, _append_row)

        t = self.table
        if not self.handles:
            raise CommandError("没有选中实体")
        rows = [t.row_of(h) for h in self.handles]
        F = t.F
        dx, dy = self._dx, self._dy
        made = 0
        geoms: list[dict] = []
        n_before = t.n

        for r in rows:
            ty = t.type_of(r)
            if ty == "LINE":
                g = _geom_line((float(F.p0x[r]) + dx, float(F.p0y[r]) + dy),
                               (float(F.p1x[r]) + dx, float(F.p1y[r]) + dy))
            elif ty == "CIRCLE":
                g = _geom_circle((float(F.p0x[r]) + dx,
                                  float(F.p0y[r]) + dy),
                                 float(F.radius[r]))
            elif ty == "ARC":
                g = _geom_arc((float(F.p0x[r]) + dx, float(F.p0y[r]) + dy),
                              float(F.radius[r]),
                              float(F.a0[r]), float(F.a1[r]))
            elif ty == "POINT":
                g = _geom_point((float(F.p0x[r]) + dx, float(F.p0y[r]) + dy))
            elif ty in ("LWPOLYLINE", "SOLID", "TRACE"):
                pts = [(x + dx, y + dy, b2) for x, y, b2
                       in t.vertices(r)]
                g = _geom_lwpolyline(pts, bool(F.vert_closed[
                    t.slot_of(r)[1]]))
                if ty in ("SOLID", "TRACE"):
                    g["type_str"] = ty
            elif ty in ("TEXT", "MTEXT", "ATTRIB"):
                txt = F.text[r] if F.text is not None else ""
                if isinstance(txt, bytes):
                    txt = txt.decode("utf-8", "replace")
                h = float(F.t_height[r]) if F.t_height is not None else 2.5
                rot = float(F.t_rot[r]) if F.t_rot is not None else 0.0
                g = _geom_text((float(F.p0x[r]) + dx,
                                float(F.p0y[r]) + dy), txt, h, rot)
                g["type_str"] = ty
            elif ty in _CLONE_KINDS:
                # 复合实体（标注/块引用/填充/样条）：几何在子图元表里，
                # 保存字节也要成三段克隆（DIMENSION / 块定义 / 表记录）。
                g = _clone_composite(t, r, dx, dy, len(geoms))
                if g is None:
                    raise CommandError(f"{ty} 复制失败（缺少展开几何）")
            else:
                raise CommandError(f"{ty} 暂不支持复制")

            _append_row(tx, g)
            geoms.append(g)
            made += 1

        # 与绘制一致：存几何描述，使「撤销复制 → 重做」能把副本画回来
        tx.record_append(n_before, geoms)
        return f"复制 {made} 个实体"
