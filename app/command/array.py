"""阵列命令：矩形阵列 / 环形阵列。

═══ 实现策略 ═══
阵列 = 多次「复制 + 位移/旋转」。用 `CopyCommand` 的几何提取逻辑
（`_clone_composite` 处理复合实体），一次性构造所有副本的几何描述，
再批量 `_append_rows` —— 200k 图纸上画 100 个副本只付一次列拷贝。

撤销靠 `record_append` 截断；重做靠存下的 geoms 重放。
"""
from __future__ import annotations

import math

from .base import Command, CommandError


def _copies_simple(t, r: int, kind: str):
    """返回简单实体的几何提取函数所需参数（交给 compose_geoms 处理）。"""
    F = t.F
    ty = t.type_of(r)
    x, y = float(F.p0x[r]), float(F.p0y[r])
    if ty == "LINE":
        return dict(kind="LINE", p0=(x, y),
                    p1=(float(F.p1x[r]), float(F.p1y[r])))
    if ty == "CIRCLE":
        return dict(kind="CIRCLE", c=(x, y), r=float(F.radius[r]))
    if ty == "ARC":
        return dict(kind="ARC", c=(x, y), r=float(F.radius[r]),
                    a0=float(F.a0[r]), a1=float(F.a1[r]))
    if ty == "POINT":
        return dict(kind="POINT", p=(x, y))
    if ty in ("LWPOLYLINE", "SOLID", "TRACE"):
        return dict(kind="POLY",
                    pts=list(t.vertices(r)),
                    closed=bool(F.vert_closed[t.slot_of(r)[1]]),
                    type_str=ty)
    if ty in ("TEXT", "MTEXT", "ATTRIB"):
        txt = F.text[r] if F.text is not None else ""
        if isinstance(txt, bytes):
            txt = txt.decode("utf-8", "replace")
        return dict(kind="TEXT", p=(x, y), text=txt,
                    h=float(F.t_height[r]) if F.t_height is not None else 2.5,
                    rot=float(F.t_rot[r]) if F.t_rot is not None else 0.0,
                    type_str=ty)
    return None


def _make_geom(base: dict, transform, seq: int):
    """把一个副本描述变成可 append 的几何字典。"""
    from .draw import (_geom_arc, _geom_circle, _geom_line,
                       _geom_lwpolyline, _geom_point, _geom_text)

    kind = base["kind"]
    if kind == "LINE":
        return _geom_line(transform(*base["p0"]), transform(*base["p1"]))
    if kind == "CIRCLE":
        return _geom_circle(transform(*base["c"]), base["r"])
    if kind == "ARC":
        # 旋转角度增量由调用方写进 transform 的 rot_delta
        ang = transform.rotdelta if hasattr(transform, "rotdelta") else 0.0
        return _geom_arc(transform(*base["c"]), base["r"],
                         base["a0"] + ang, base["a1"] + ang)
    if kind == "POINT":
        return _geom_point(transform(*base["p"]))
    if kind == "POLY":
        pts = [(*transform(px, py), b2) for px, py, b2 in base["pts"]]
        g = _geom_lwpolyline(pts, base["closed"])
        if base["type_str"] in ("SOLID", "TRACE"):
            g["type_str"] = base["type_str"]
        return g
    if kind == "TEXT":
        ang = transform.rotdelta if hasattr(transform, "rotdelta") else 0.0
        g = _geom_text(transform(*base["p"]), base["text"],
                       base["h"], base["rot"] + ang)
        g["type_str"] = base["type_str"]
        return g
    return None


class _Translate:
    def __init__(self, dx: float, dy: float) -> None:
        self.dx, self.dy = dx, dy
        self.rotdelta = 0.0

    def __call__(self, x, y):
        return (x + self.dx, y + self.dy)


class _Rotate:
    def __init__(self, cx: float, cy: float, angle_deg: float) -> None:
        self.cx, self.cy = cx, cy
        self.ang = float(angle_deg)
        self.rotdelta = self.ang
        th = math.radians(self.ang)
        self.c, self.s = math.cos(th), math.sin(th)

    def __call__(self, x, y):
        dx, dy = x - self.cx, y - self.cy
        return (self.cx + dx * self.c - dy * self.s,
                self.cy + dx * self.s + dy * self.c)


class ArrayBase(Command):
    """阵列模板：子类提供 `iter_transforms()`。"""
    edits_entities = True
    name = "阵列"

    def __init__(self, handles: list[str]) -> None:
        super().__init__()
        self.handles = list(handles)

    def target_handles(self):
        # 阵列不修改源实体，只生成副本
        return []

    def iter_transforms(self):
        raise NotImplementedError

    def _run(self, tx) -> str:
        t = self.table
        from .draw import _append_rows

        if not self.handles:
            raise CommandError("没有选中实体")
        rows = [t.row_of(h) for h in self.handles]
        n_before = t.n
        geoms: list[dict] = []

        # 先提取一次源几何。复合实体（INSERT/HATCH/SPLINE/DIMENSION）
        # 的旋转副本要重写块/图案/节点矢量，保存链路复杂；阵列明确拒绝，
        # 不给出「内存看着对、重开丢一半」的假结果（同 DIMENSION 旋转）。
        sources = []
        for r in rows:
            ty = t.type_of(r)
            base = _copies_simple(t, r, ty)
            if base is None:
                raise CommandError(f"{ty} 暂不支持阵列（请先展开为普通图元）")
            sources.append(base)

        seq = 0
        for transform in self.iter_transforms():
            for base in sources:
                g = _make_geom(base, transform, seq)
                if g is None:
                    raise CommandError("不支持阵列的实体类型")
                geoms.append(g)
                seq += 1

        if not geoms:
            raise CommandError("阵列参数无效（没有生成副本）")
        _append_rows(tx, geoms)
        tx.record_append(n_before, geoms)
        return f"{self.name} {len(geoms)} 个实体"


class RectArrayCommand(ArrayBase):
    name = "矩形阵列"

    def __init__(self, handles: list[str], *, rows: int, cols: int,
                 row_spacing: float, col_spacing: float) -> None:
        super().__init__(handles)
        rows, cols = int(rows), int(cols)
        if rows < 1 or cols < 1 or rows * cols > 10000:
            raise CommandError("矩形阵列行列数非法（1 ≤ 行列积 ≤ 10000）")
        if rows == 1 and cols == 1:
            raise CommandError("矩形阵列至少要生成一个副本")
        self.rows, self.cols = rows, cols
        self.row_spacing = float(row_spacing)
        self.col_spacing = float(col_spacing)

    def iter_transforms(self):
        # (0,0) 是源实体本身，跳过；其余都是副本
        for i in range(self.rows):
            for j in range(self.cols):
                if i == 0 and j == 0:
                    continue
                yield _Translate(j * self.col_spacing, i * self.row_spacing)


class PolarArrayCommand(ArrayBase):
    name = "环形阵列"

    def __init__(self, handles: list[str], cx: float, cy: float, *,
                 count: int, angle: float = 360.0) -> None:
        super().__init__(handles)
        count = int(count)
        if count < 2 or count > 10000:
            raise CommandError("环形阵列数量必须在 2–10000 之间")
        self.cx, self.cy = float(cx), float(cy)
        self.count = count
        self.angle = float(angle)

    def iter_transforms(self):
        # 环阵列第一个副本在 angle/count 处（源实体保持原处）
        step = self.angle / self.count
        for i in range(1, self.count):
            yield _Rotate(self.cx, self.cy, step * i)
