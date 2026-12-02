"""偏移命令：按距离生成平行副本（直线 / 圆 / 圆弧 / 多段线）。

═══ 方向约定 ═══
`distance > 0` 向实体方向的左侧偏移（AutoCAD 的「左侧为正」约定），
负距离向右侧。多段线用 miter 连接（见 edit_geom.offset_polyline）。

只生成副本，不修改原实体；撤销靠 record_append 截断。
复合实体（INSERT/HATCH/DIMENSION/SPLINE）明确拒绝，不猜几何。
"""
from __future__ import annotations

import math

from .base import Command, CommandError
from .edit_geom import offset_line, offset_polyline
from .draw import (_append_rows, _geom_arc, _geom_circle,
                   _geom_line, _geom_lwpolyline)


class OffsetCommand(Command):
    name = "偏移"
    edits_entities = False          # 只生成副本，不动原实体

    def __init__(self, handles: list[str], distance: float) -> None:
        super().__init__()
        self.handles = list(handles)
        self.distance = float(distance)
        if abs(self.distance) < 1e-9:
            raise CommandError("偏移距离不能为 0")

    def target_handles(self):
        return []

    def _run(self, tx) -> str:
        t = self.table
        F = t.F
        if not self.handles:
            raise CommandError("没有选中实体")
        d = self.distance
        geoms = []
        n_before = t.n

        for h in self.handles:
            r = t.row_of(h)
            ty = t.type_of(r)
            x, y = float(F.p0x[r]), float(F.p0y[r])
            if ty == "LINE":
                p0, p1 = offset_line((x, y),
                                     (float(F.p1x[r]), float(F.p1y[r])), d)
                g = _geom_line(p0, p1)
            elif ty == "CIRCLE":
                nr = float(F.radius[r]) + d
                if nr <= 0:
                    raise CommandError("偏移后圆半径必须大于 0")
                g = _geom_circle((x, y), nr)
            elif ty == "ARC":
                nr = float(F.radius[r]) + d
                if nr <= 0:
                    raise CommandError("偏移后圆弧半径必须大于 0")
                g = _geom_arc((x, y), nr, float(F.a0[r]), float(F.a1[r]))
            elif ty in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE"):
                closed = bool(F.vert_closed[t.slot_of(r)[1]])
                # `edit_geom.offset_polyline` 只处理 (x,y)，返回二元组；
                # `_geom_lwpolyline` 要 (x,y,bulge)，这里补零凸度。
                raw = [(float(p[0]), float(p[1])) for p in t.vertices(r)]
                pts = offset_polyline(raw, closed, d)
                g = _geom_lwpolyline(
                    [(px, py, 0.0) for px, py in pts], closed)
                if ty in ("SOLID", "TRACE", "POLYLINE"):
                    g["type_str"] = ty
            else:
                raise CommandError(f"{ty} 暂不支持偏移（请先展开为普通图元）")
            geoms.append(g)

        _append_rows(tx, geoms)
        tx.record_append(n_before, geoms)
        return f"偏移 {len(geoms)} 个实体"
