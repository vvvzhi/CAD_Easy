"""夹点编辑：拖动一个夹点把几何改成新位置。

═══ 夹点语义（与 AutoCAD 对齐）═══
LINE     0=起点  1=终点  2=中点（中点拖动 = 整体平移）
CIRCLE   0=圆心  1..4=四象限点（拖动改半径）
ARC      0=圆心（整体平移）  1=起点角  2=终点角
PL       0..n-1 = 各顶点
POINT    0 = 点本身（平移）
TEXT     0 = 插入点（平移）
复合实体  0 = 包围盒中心（整体平移）

═══ 为什么夹点编辑必须自己算而不是「转成 MoveCommand」═══
拖线段终点不等于平移线段：只动一个端点，另一端点必须留原处。
转成平移会让整条线跑掉，用户会觉得「拖了一下，线飞了」。

═══ 圆弧拖端点只能改角度 ═══
圆弧没有「起点坐标」这个自由度——它的端点是（圆心, 半径, 角度）
算出来的。拖动端点时若同时改半径，圆心到端点的距离可能不一致，
画出来的弧会跳。因此只取新端点相对圆心的**角度**，半径保持不变。
"""

from __future__ import annotations

import math

from .base import Command, CommandError


class GripCommand(Command):
    """把实体的第 `grip` 个夹点移到 (x, y)。"""

    name = "夹点编辑"
    edits_entities = True

    def __init__(self, handle: str, grip: int, x: float, y: float) -> None:
        super().__init__()
        self.handle = handle
        self.grip = int(grip)
        self.x = float(x)
        self.y = float(y)

    def target_handles(self):
        return [self.handle]

    def _run(self, tx) -> str:
        t = self.table
        F = t.F
        r = t.row_of(self.handle)
        ty = t.type_of(r)
        g = self.grip
        nx, ny = self.x, self.y

        if ty == "LINE":
            if g == 0:
                tx.write("p0x", r, nx, row=r, codes={10: nx})
                tx.write("p0y", r, ny, row=r, codes={20: ny})
            elif g == 1:
                tx.write("p1x", r, nx, row=r, codes={11: nx})
                tx.write("p1y", r, ny, row=r, codes={21: ny})
            elif g == 2:
                # 中点拖动 = 整体平移（保持长度与方向）
                cx = (float(F.p0x[r]) + float(F.p1x[r])) * 0.5
                cy = (float(F.p0y[r]) + float(F.p1y[r])) * 0.5
                return self._translate_whole(tx, r, ty, nx - cx, ny - cy)
            else:
                raise CommandError(f"LINE 没有第 {g} 个夹点")

        elif ty == "CIRCLE":
            cx, cy = float(F.p0x[r]), float(F.p0y[r])
            if g == 0:
                return self._translate_whole(tx, r, ty, nx - cx, ny - cy)
            # 象限点：新半径 = 圆心到光标的距离
            rad = math.hypot(nx - cx, ny - cy)
            if not (rad > 1e-9):
                raise CommandError("圆半径不能为 0")
            tx.write("radius", r, rad, row=r, codes={40: rad})
        elif ty == "ARC":
            cx, cy = float(F.p0x[r]), float(F.p0y[r])
            if g == 0:
                return self._translate_whole(tx, r, ty, nx - cx, ny - cy)
            ang = math.degrees(math.atan2(ny - cy, nx - cx)) % 360.0
            if g == 1:
                tx.write("a0", r, ang, row=r, codes={50: ang})
            elif g == 2:
                tx.write("a1", r, ang, row=r, codes={51: ang})
            else:
                raise CommandError(f"ARC 没有第 {g} 个夹点")
        elif ty in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE"):
            return self._grip_vertex(tx, r, ty, g, nx, ny)
        elif ty in ("POINT", "TEXT", "MTEXT", "ATTRIB"):
            cx, cy = float(F.p0x[r]), float(F.p0y[r])
            return self._translate_whole(tx, r, ty, nx - cx, ny - cy)
        else:
            # 复合实体：只有「整体平移」这一个自由度
            bb = F.aabb[r]
            cx = (float(bb[0]) + float(bb[2])) * 0.5
            cy = (float(bb[1]) + float(bb[3])) * 0.5
            return self._translate_whole(tx, r, ty, nx - cx, ny - cy)

        t.recompute_aabb(r)
        return f"夹点编辑 {ty}"

    # ------------------------------------------------------------ 子路径

    def _translate_whole(self, tx, r: int, ty: str, dx: float, dy: float) -> str:
        """整体平移（夹点没有别的自由度时）。"""
        t = self.table
        F = t.F
        if ty in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE"):
            _, slot = t.slot_of(r)
            a, b = t.slot_range(slot)
            tx.write("vert_x", slice(a, b), F.vert_x[a:b] + dx, row=r)
            tx.write("vert_y", slice(a, b), F.vert_y[a:b] + dy, row=r)
            codes = {}
            for k in range(b - a):
                codes[(10, k)] = float(F.vert_x[a + k])
                codes[(20, k)] = float(F.vert_y[a + k])
            tx.note_row(r, codes)
        elif ty in ("INSERT", "DIMENSION", "HATCH", "SPLINE"):
            # ═══ 复合实体交给 `EditTable.translate`，且必须**独自**走这条路 ═══
            #
            # 早先这里写的是 `S.row_spans(r)` / `S.x` / `S.y` —— 三个名字
            # **都不存在**（`SubGeom` 提供 `spans` / `px` / `py`，坐标还
            # 分散在顶点池和每条的 `f` 里）。`hasattr` 全返回 False，
            # 一次 `tx.write` 都没执行，函数却照样返回「移动 DIMENSION」。
            # 用户看到的是「拖夹点，标注纹丝不动，也没有任何报错」。
            #
            # 另一个更隐蔽的坑：**不能**先在外面把 p0x 加一次 dx、再调
            # `translate`。`translate` 自己就会写 p0x，两处都写就变成
            # +2·dx，「拖一格，标注跳两格」。所以复合实体必须在 else 之外
            # 单独分支，直接返回。
            t.translate(r, dx, dy, tx)
            t.recompute_aabb(r, tx)
            return f"移动 {ty}"
        else:
            tx.write("p0x", r, float(F.p0x[r]) + dx, row=r,
                     codes={10: float(F.p0x[r]) + dx})
            tx.write("p0y", r, float(F.p0y[r]) + dy, row=r,
                     codes={20: float(F.p0y[r]) + dy})
            if ty == "LINE":
                tx.write("p1x", r, float(F.p1x[r]) + dx, row=r,
                         codes={11: float(F.p1x[r]) + dx})
                tx.write("p1y", r, float(F.p1y[r]) + dy, row=r,
                         codes={21: float(F.p1y[r]) + dy})
        t.recompute_aabb(r)
        return f"移动 {ty}"

    def _grip_vertex(self, tx, r: int, ty: str, g: int, nx: float, ny: float) -> str:
        """多段线顶点夹点。"""
        t = self.table
        F = t.F
        _, slot = t.slot_of(r)
        a, b = t.slot_range(slot)
        n = b - a
        if not (0 <= g < n):
            raise CommandError(f"{ty} 没有第 {g} 个顶点夹点")
        # 逐元素写（列对象不变）：撤销靠记录原值，不需要新数组。
        # 先写 vert_x 再写 vert_y，行号 + 顶点序号一起进 patch，
        # 保证增量保存能同时替换 10/20 两组重复组码。
        tx.write("vert_x", a + g, nx, row=r, codes={(10, g): nx})
        tx.write("vert_y", a + g, ny, row=r, codes={(20, g): ny})
        t.recompute_aabb(r)
        return f"夹点编辑 {ty} 顶点 {g}"
