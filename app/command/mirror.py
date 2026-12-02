"""镜像命令：关于任意轴翻转实体，或生成镜像副本。

═══ 实现策略 ═══
复用 `modify.TransformCommand` 的模板方法：镜像是一种仿射变换，
只需给出 `_xform_point`（点关于直线的反射）。

圆弧的角度方向在镜像后会翻转，通过 `_xform_arc_angles` 钩子取负。
copy=False 原地翻转（走 Delta 撤销）；copy=True 生成镜像副本。
"""
from __future__ import annotations

import math

from .base import Command, CommandError
from .modify import TransformCommand


def _reflect(x: float, y: float, ax: float, ay: float,
             bx: float, by: float) -> tuple[float, float]:
    """点 (x,y) 关于过 (ax,ay) 与 (bx,by) 的直线反射。"""
    dx, dy = bx - ax, by - ay
    n = math.hypot(dx, dy)
    if n < 1e-12:
        raise CommandError("镜像轴方向为零")
    ux, uy = dx / n, dy / n
    t = 2.0 * ((x - ax) * ux + (y - ay) * uy)
    return (x - t * ux, y - t * uy)


class MirrorCommand(TransformCommand):
    name = "镜像"
    edits_entities = True

    def __init__(self, handles: list[str], ax: float, ay: float,
                 dx: float, dy: float, *, copy: bool = False) -> None:
        super().__init__(handles)
        self.ax, self.ay = float(ax), float(ay)
        self.dx, self.dy = float(dx), float(dy)
        self.copy = bool(copy)
        if math.hypot(self.dx - self.ax, self.dy - self.ay) < 1e-12:
            raise CommandError("镜像轴方向为零")

    def _reflect_point(self, x, y):
        return _reflect(x, y, self.ax, self.ay, self.dx, self.dy)

    def _xform_point(self, x, y):
        return self._reflect_point(x, y)

    def _xform_delta(self, dx, dy):
        vx, vy = self.dx - self.ax, self.dy - self.ay
        n = math.hypot(vx, vy)
        ux, uy = vx / n, vy / n
        t = 2.0 * (dx * ux + dy * uy)
        return (dx - t * ux, dy - t * uy)

    def _angle_delta(self) -> float:
        return 0.0

    def _radius_scale(self) -> float:
        return 1.0

    def _xform_arc_angles(self, a0: float, a1: float):
        return (-a0, -a1)

    def _run(self, tx) -> str:
        if not self.copy:
            return super()._run(tx)

        # ---- copy=True：生成镜像副本，原实体不动 ----
        from .draw import (_append_rows, _geom_arc, _geom_circle,
                           _geom_line, _geom_lwpolyline, _geom_point,
                           _geom_text, _clone_composite)

        t = self.table
        F = t.F
        if not self.handles:
            raise CommandError("没有选中实体")
        rows = [t.row_of(h) for h in self.handles]
        rp = self._reflect_point
        geoms: list[dict] = []
        n_before = t.n
        made = 0

        for r in rows:
            ty = t.type_of(r)
            x, y = float(F.p0x[r]), float(F.p0y[r])
            if ty == "LINE":
                p0 = rp(x, y)
                p1 = rp(float(F.p1x[r]), float(F.p1y[r]))
                g = _geom_line(p0, p1)
            elif ty == "CIRCLE":
                g = _geom_circle(rp(x, y), float(F.radius[r]))
            elif ty == "ARC":
                a0, a1 = self._xform_arc_angles(
                    float(F.a0[r]), float(F.a1[r]))
                g = _geom_arc(rp(x, y), float(F.radius[r]), a0, a1)
            elif ty == "POINT":
                g = _geom_point(rp(x, y))
            elif ty in ("LWPOLYLINE", "SOLID", "TRACE"):
                pts = [(rp(px, py)[0], rp(px, py)[1], b)
                       for px, py, b in t.vertices(r)]
                g = _geom_lwpolyline(
                    pts, bool(F.vert_closed[t.slot_of(r)[1]]))
                if ty in ("SOLID", "TRACE"):
                    g["type_str"] = ty
            elif ty in ("TEXT", "MTEXT", "ATTRIB"):
                txt = F.text[r] if F.text is not None else ""
                if isinstance(txt, bytes):
                    txt = txt.decode("utf-8", "replace")
                hval = float(F.t_height[r]) if F.t_height is not None else 2.5
                rot = -(float(F.t_rot[r]) if F.t_rot is not None else 0.0)
                g = _geom_text(rp(x, y), txt, hval, rot)
                g["type_str"] = ty
            elif ty in ("DIMENSION", "INSERT", "HATCH", "SPLINE"):
                # 复合实体：镜像的几何在子图元里，保存要重写块/图案/节点。
                # 直接拒绝，不做「看着对、重开丢一半」的假镜像。
                raise CommandError(f"{ty} 暂不支持镜像复制（请先展开为普通图元）")
            else:
                raise CommandError(f"{ty} 暂不支持镜像复制")
            geoms.append(g)
            made += 1

        _append_rows(tx, geoms)
        tx.record_append(n_before, geoms)
        return f"镜像复制 {made} 个实体"
