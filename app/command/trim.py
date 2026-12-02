"""修剪命令：以 cutter 为边界，截掉目标实体的指定一侧。

═══ 判据 ═══
把 cutter 当无限延伸的剪切边，求它与目标实体的交点，把目标拆成若干段，
保留「包含点击点 (px,py) 的那一段」。这与 AutoCAD 的 TRIM 直觉一致：
点哪段留哪段。

支持 LINE / ARC / LWPOLYLINE；CIRCLE 请先用 BREAK 打断（修剪圆会把
类型从 CIRCLE 改成 ARC，需要重写 100 子类标记，不在本命令范围内）。
DIMENSION / INSERT / HATCH / SPLINE 明确拒绝。

撤销靠 tx.write / set_vertices 的 Delta，精确还原原顶点。
"""
from __future__ import annotations

import math

import numpy as np

from .base import Command, CommandError
from .edit_geom import (EPS, ang_between, arc_contains,
                        line_circle_intersections, line_intersection,
                        norm_angle)


class TrimCommand(Command):
    name = "修剪"
    edits_entities = True

    def __init__(self, targets: list[str], cutters: list[str],
                 px: float, py: float) -> None:
        super().__init__()
        self.targets = list(targets)
        self.cutters = list(cutters)
        self.px, self.py = float(px), float(py)

    def target_handles(self):
        return list(self.targets)

    def _cutter_segments(self, t):
        F = t.F
        segs = []
        for h in self.cutters:
            r = t.row_of(h)
            ty = t.type_of(r)
            if ty == "LINE":
                segs.append(((float(F.p0x[r]), float(F.p0y[r])),
                             (float(F.p1x[r]), float(F.p1y[r]))))
            elif ty == "LWPOLYLINE":
                pts = [(x, y) for x, y, _ in t.vertices(r)]
                segs.extend(zip(pts[:-1], pts[1:]))
            else:
                raise CommandError(f"{ty} 不能作为修剪边界")
        if not segs:
            raise CommandError("没有有效的修剪边界")
        return segs

    def _run(self, tx):
        if not self.targets:
            raise CommandError("没有要修剪的实体")
        t = self.table
        F = t.F
        cutters = self._cutter_segments(t)
        click = (self.px, self.py)
        touched = 0

        for h in self.targets:
            r = t.row_of(h)
            ty = t.type_of(r)
            if ty == "LINE":
                touched += self._trim_line(tx, r, cutters, click)
            elif ty == "LWPOLYLINE":
                touched += self._trim_polyline(tx, r, cutters, click)
            elif ty == "ARC":
                touched += self._trim_arc(tx, r, cutters, click)
            elif ty == "CIRCLE":
                raise CommandError("圆的修剪请先用打断命令转成圆弧")
            else:
                raise CommandError(f"{ty} 暂不支持修剪")
        if not touched:
            return "修剪：没有交点（边界不相交）"
        return f"修剪 {touched} 个实体"

    # ------------------------------------------------------------ LINE
    def _trim_line(self, tx, r, cutters, click) -> int:
        t = self.table
        F = t.F
        a = (float(F.p0x[r]), float(F.p0y[r]))
        b = (float(F.p1x[r]), float(F.p1y[r]))
        dx, dy = b[0] - a[0], b[1] - a[1]
        L2 = dx * dx + dy * dy
        if L2 < EPS:
            return 0
        ts = [0.0, 1.0]
        for c0, c1 in cutters:
            p = line_intersection(a, b, c0, c1)
            if p is None:
                continue
            tt = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2
            if EPS < tt < 1.0 - EPS:
                ts.append(tt)
        ts = sorted(set(round(x, 12) for x in ts))
        if len(ts) < 3:
            return 0                        # 没有真正切断
        tc = ((click[0] - a[0]) * dx + (click[1] - a[1]) * dy) / L2
        lo, hi = 0.0, 1.0
        for i in range(len(ts) - 1):
            if ts[i] - EPS <= tc <= ts[i + 1] + EPS:
                lo, hi = ts[i], ts[i + 1]
                break
        if abs(hi - lo) < EPS or (abs(lo) < EPS and abs(hi - 1.0) < EPS):
            return 0
        p0 = (a[0] + lo * dx, a[1] + lo * dy)
        p1 = (a[0] + hi * dx, a[1] + hi * dy)
        tx.write("p0x", r, p0[0], row=r, codes={10: p0[0]})
        tx.write("p0y", r, p0[1], row=r, codes={20: p0[1]})
        tx.write("p1x", r, p1[0], row=r, codes={11: p1[0]})
        tx.write("p1y", r, p1[1], row=r, codes={21: p1[1]})
        t.recompute_aabb(r, tx)
        return 1

    # ------------------------------------------------------------ ARC
    def _trim_arc(self, tx, r, cutters, click) -> int:
        t = self.table
        F = t.F
        c = (float(F.p0x[r]), float(F.p0y[r]))
        rad = float(F.radius[r])
        a0 = norm_angle(float(F.a0[r]))
        a1 = norm_angle(float(F.a1[r]))
        span = norm_angle(a1 - a0) or 360.0
        angles = [a0, a1]
        for ca, cb in cutters:
            for _, p in line_circle_intersections(ca, cb, c, rad):
                ang = ang_between(p, c)
                if arc_contains(a0, a1, ang):
                    angles.append(ang)
        angles = sorted(set(round(a, 10) for a in angles))
        if len(angles) < 3:
            return 0
        ac = ang_between(click, c)
        # 沿弧从 a0 逆时针走到 a1，找点击角落在哪两个交点之间
        lo, hi = a0, a1
        for i in range(len(angles) - 1):
            left, right = angles[i], angles[i + 1]
            s = norm_angle(right - left) or 360.0
            if norm_angle(ac - left) <= s + 1e-8:
                lo, hi = left, right
                break
        if abs(norm_angle(hi - lo)) < EPS:
            return 0
        nlo, nhi = norm_angle(lo), norm_angle(hi)
        if nhi < nlo:
            nhi += 360.0
        if nlo == float(F.a0[r]) and abs(nhi - float(F.a1[r])) < EPS:
            return 0
        tx.write("a0", r, nlo, row=r, codes={50: nlo})
        tx.write("a1", r, nhi, row=r, codes={51: nhi})
        t.recompute_aabb(r, tx)
        return 1

    # ------------------------------------------------------------ LWPOLYLINE
    def _trim_polyline(self, tx, r, cutters, click) -> int:
        t = self.table
        verts = t.vertices(r)      # [(x, y, bulge), ...]
        closed = bool(t.F.vert_closed[t.slot_of(r)[1]])
        segs = [(verts[i], verts[i + 1]) for i in range(len(verts) - 1)]
        if closed:
            segs.append((verts[-1], verts[0]))

        # 为每一段收集交点参数 t
        cuts: dict[int, list[float]] = {i: [] for i in range(len(segs))}
        for i, (v0, v1) in enumerate(segs):
            a = (v0[0], v0[1])
            b = (v1[0], v1[1])
            dx, dy = b[0] - a[0], b[1] - a[1]
            L2 = dx * dx + dy * dy
            if L2 < EPS:
                continue
            for c0, c1 in cutters:
                p = line_intersection(a, b, c0, c1)
                if p is None:
                    continue
                tt = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2
                if EPS < tt < 1.0 - EPS:
                    cuts[i].append(tt)
        if not any(cuts.values()):
            return 0

        # 选离点击点最近的顶点段作为保留基准
        best = min(range(len(verts)), key=lambda i:
                   (verts[i][0] - click[0]) ** 2 +
                   (verts[i][1] - click[1]) ** 2)
        # 从最近的顶点往前后各走一段，遇到交点停止
        forward: list[tuple[float, float, float]] = [verts[best]]
        for k in range(len(segs)):
            i = (best + k) % len(segs)
            if cuts[i]:
                v0, v1 = segs[i]
                tt = min(cuts[i])
                fx = v0[0] + tt * (v1[0] - v0[0])
                fy = v0[1] + tt * (v1[1] - v0[1])
                forward.append((fx, fy, 0.0))
                break
            forward.append((segs[i][1][0], segs[i][1][1], segs[i][1][2]))
        backward: list[tuple[float, float, float]] = []
        for k in range(len(segs)):
            i = (best - 1 - k) % len(segs)
            if cuts[i]:
                v0, v1 = segs[i]
                tt = max(cuts[i])
                bx = v0[0] + tt * (v1[0] - v0[0])
                by = v0[1] + tt * (v1[1] - v0[1])
                backward.append((bx, by, 0.0))
                break
            backward.append((segs[i][0][0], segs[i][0][1], segs[i][0][2]))
        kept = list(reversed(backward)) + forward[1:]
        if len(kept) < 2:
            return 0
        # 去重（交点在相邻两段上可能重复）
        dedup = [kept[0]]
        for p in kept[1:]:
            if math.hypot(p[0] - dedup[-1][0], p[1] - dedup[-1][1]) > EPS:
                dedup.append(p)
        if len(dedup) < 2:
            return 0
        self._replace_vertices_tx(tx, r, dedup)
        return 1

    # ------------------------------------------------------------ 顶点池替换
    def _replace_vertices_tx(self, tx, r: int,
                             pts: list[tuple[float, float, float]]) -> None:
        """替换顶点数量可变的折线，且**全部经 tx 写**以便精确撤销。

        `EditTable.set_vertices` 会直接拼接整列、不记 Delta，命令里调它
        「改完看着对，撤销回不去」。这里用整列切片（slice(None)）让
        `tx.write` 把新旧顶点池都记进撤销栈——比逐顶点记省，且长度可变。
        """
        t = tx.table
        F = t.F
        _, slot = t.slot_of(r)
        a, b = t.slot_range(slot)
        xs = np.array([p[0] for p in pts], dtype=F.vert_x.dtype)
        ys = np.array([p[1] for p in pts], dtype=F.vert_y.dtype)
        bs = np.array([p[2] for p in pts], dtype=F.vert_b.dtype)
        tx.write("vert_x", slice(None),
                 np.concatenate([F.vert_x[:a], xs, F.vert_x[b:]]), row=r)
        tx.write("vert_y", slice(None),
                 np.concatenate([F.vert_y[:a], ys, F.vert_y[b:]]), row=r)
        tx.write("vert_b", slice(None),
                 np.concatenate([F.vert_b[:a], bs, F.vert_b[b:]]), row=r)
        delta = len(pts) - (b - a)
        if delta:
            off = F.vert_off.copy()
            off[slot + 1:] += delta
            tx.write("vert_off", slice(None), off, row=r)
        codes = {}
        for k, (x, y, _) in enumerate(pts):
            codes[(10, k)] = float(x)
            codes[(20, k)] = float(y)
        tx.note_row(r, codes)
        t.recompute_aabb(r, tx)
