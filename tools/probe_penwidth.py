"""点降级的亮度补偿：能否用方形笔帽 / 略大宽度把亮度补回来，且不爆炸。

之前测到 RoundCap + 宽 2.0 = 2400ms（退化为填充圆）。
这里测 FlatCap / SquareCap 在宽 1.0~3.0 下的成本与亮度。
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

VW, VH = 1200, 700
BG = 30
N = 200_000


def scene(n, spacing_px):
    cols = int(math.sqrt(n * VW / VH))
    rows = (n + cols - 1) // cols
    x0 = (VW - (cols - 1) * spacing_px) / 2
    y0 = (VH - (rows - 1) * spacing_px) / 2
    return [(x0 + (i % cols) * spacing_px, y0 + (i // cols) * spacing_px)
            for i in range(n)]


def render(poly=None, paths=None, aa=True, w=1.0, cap=Qt.PenCapStyle.RoundCap):
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(BG, BG, BG))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    p.setTransform(QTransform())
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(w)
    pen.setCapStyle(cap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    t0 = time.perf_counter()
    if poly is not None:
        p.drawPoints(poly)
    if paths:
        for path in paths:
            p.drawPath(path)
    ms = (time.perf_counter() - t0) * 1000
    p.end()
    return im, ms


def cov(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3]
    return a.max(axis=2).astype(np.int16) > BG + 25


def bright(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3]
    return float(a.mean())


centers = scene(N, 2.0)
poly = QPolygonF([QPointF(x, y) for x, y in centers])

print("=" * 84)
print(f"1. 点绘制：笔帽 × 宽度（{N:,} 点）")
print("=" * 84)
print(f"  {'笔帽':>10} {'宽':>5} {'AA':>5} {'ms':>9} {'覆盖px':>9} {'均亮':>7}")
for cap_name, cap in (("Round", Qt.PenCapStyle.RoundCap),
                      ("Square", Qt.PenCapStyle.SquareCap),
                      ("Flat", Qt.PenCapStyle.FlatCap)):
    for w in (1.0, 1.5, 2.0, 2.5, 3.0):
        for aa in (True, False):
            im, ms = render(poly=poly, aa=aa, w=w, cap=cap)
            print(f"  {cap_name:>10} {w:>5.1f} {str(aa):>5} {ms:>9.2f} "
                  f"{cov(im).sum():>9,} {bright(im):>7.2f}")

print()
print("=" * 84)
print("2. 基准：路径描边的亮度（密集 2.0px 间距，圆 r=1）")
print("=" * 84)
for p_px in (1.0, 2.0, 4.0):
    v = QPainterPath()
    for cx, cy in centers:
        v.addEllipse(QPointF(cx, cy), p_px / 2, p_px / 2)
    im, ms = render(paths=[v], aa=True)
    print(f"  路径 p={p_px:>4.1f}  {ms:>8.2f} ms  覆盖 {cov(im).sum():>9,}  "
          f"均亮 {bright(im):>7.2f}")

print()
print("=" * 84)
print("3. 折中方案：只对真正亚像素(<0.6px)用点，其余用路径")
print("=" * 84)
# 混合：30% 大实体（6px，路径）+ 70% 小实体（点）
n_big = int(N * 0.3)
small = QPolygonF([QPointF(x, y) for x, y in centers[:N - n_big]])
v = QPainterPath()
for cx, cy in centers[N - n_big:]:
    v.addEllipse(QPointF(cx, cy), 3, 3)
for aa in (True, False):
    im, ms = render(poly=small, paths=[v], aa=aa, w=1.0)
    print(f"  混合 AA={str(aa):<5}  {ms:>8.2f} ms  均亮 {bright(im):>7.2f}")
