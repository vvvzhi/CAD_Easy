"""决定性测量：只计 drawPath/drawPoints，几何预先构建。

澄清规格（docs/ARCHITECTURE.md §2.1）：
    P2 = 200k 实体文档，**可见 50k**，≥ 55 fps（帧 ≤ 18ms）
    M0 = 100k 实体 DXF，平移缩放 ≥ 55 fps
之前的基准把 200k 全部塞进视口，被测的是最坏情况，不是 P2。

本探针测「可见实体数」与绘制耗时的关系（图元类型 × AA × 绘制方式），
找出 55fps（≤18ms）对应的可见实体上限。
"""
import sys
import math
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QPainter, QPainterPath,
                           QPen, QPolygonF, QTransform)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

VW, VH = 1600, 900
BG = 30
BUDGET = 18.0


def bench(fn, reps=7):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return ts[len(ts) // 2]


im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)


def render(items, mode, aa, groups=125):
    """items: 每实体 (cx, cy, size_px)。几何已提前构建。"""
    im.fill(QColor(BG, BG, BG))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    p.setTransform(QTransform())
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    t0 = time.perf_counter()
    for chunk in items:
        if mode == "path":
            p.drawPath(chunk)
        else:
            p.drawPoints(chunk)
    ms = (time.perf_counter() - t0) * 1000
    p.end()
    return ms


def make_items(n, size_px, kind, groups=125):
    """构建分组几何（不计入绘制计时）。"""
    cols = int(math.sqrt(n * VW / VH)) or 1
    rows = (n + cols - 1) // cols
    spacing = min(VW / (cols + 1), VH / (rows + 1))
    ox = (VW - (cols - 1) * spacing) / 2
    oy = (VH - (rows - 1) * spacing) / 2
    pts = [(ox + (i % cols) * spacing, oy + (i // cols) * spacing)
           for i in range(n)]
    r = size_px / 2.0
    per = (n + groups - 1) // groups
    out = []
    for g in range(groups):
        sub = pts[g * per:(g + 1) * per]
        if not sub:
            continue
        if kind == "points":
            out.append(QPolygonF([QPointF(x, y) for x, y in sub]))
            continue
        path = QPainterPath()
        for cx, cy in sub:
            if kind == "circle":
                path.addEllipse(QPointF(cx, cy), r, r)
            elif kind == "line":
                path.moveTo(cx - r, cy - r)
                path.lineTo(cx + r, cy + r)
            else:  # arc
                rect_x, rect_y = cx - r, cy - r
                path.arcMoveTo(rect_x, rect_y, 2 * r, 2 * r, 30)
                path.arcTo(rect_x, rect_y, 2 * r, 2 * r, 30, -200)
        if not path.isEmpty():
            out.append(path)
    return out


print("=" * 88)
print("1. 可见实体数 → 绘制耗时（几何预建，size=2px，125 组）")
print("=" * 88)
print(f"  {'图元':>7} {'AA':>5} " + "".join(f"{n//1000:>8}k" for n in
                                         (10_000, 25_000, 50_000, 100_000, 200_000)))
for kind in ("line", "circle", "arc", "points"):
    for aa in (True, False):
        cells = []
        for n in (10_000, 25_000, 50_000, 100_000, 200_000):
            items = make_items(n, 2.0, kind)
            mode = "points" if kind == "points" else "path"
            ms = bench(lambda: render(items, mode, aa))
            cells.append(f"{ms:>8.1f}")
        print(f"  {kind:>7} {str(aa):>5} " + "".join(cells))

print()
print("=" * 88)
print("2. 18ms 预算下的可见实体上限")
print("=" * 88)
print(f"  {'图元':>7} {'AA':>5} {'2px 上限':>10} {'5px 上限':>10} {'20px 上限':>11}")
for kind in ("line", "circle", "arc"):
    for aa in (True, False):
        row = []
        for size in (2.0, 5.0, 20.0):
            lo, hi = 1000, 400_000
            # 二分
            while lo < hi:
                mid = (lo + hi + 1) // 2
                items = make_items(mid, size, kind, groups=max(1, mid // 1600))
                ms = bench(lambda: render(items, "path", aa), reps=3)
                if ms <= BUDGET:
                    lo = mid
                else:
                    hi = mid - 1
            row.append(lo)
        print(f"  {kind:>7} {str(aa):>5} {row[0]:>10,} {row[1]:>10,} {row[2]:>11,}")

print()
print("=" * 88)
print("3. P2 场景：200k 文档、50k 可见（AA 关，规格要求的降级）")
print("=" * 88)
for kind in ("line", "circle"):
    for n in (50_000,):
        for aa in (True, False):
            for size in (1.0, 2.0, 4.0):
                items = make_items(n, size, kind)
                ms = bench(lambda: render(items, "path", aa))
                print(f"  {kind:>7} {n:,} 可见  AA={str(aa):<5} size={size:>4.1f}px  "
                      f"{ms:>7.2f} ms  {'达标' if ms <= BUDGET else '超标'}")
