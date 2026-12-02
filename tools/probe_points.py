"""亚像素实体：整条 path 描边 vs 单点绘制，成本对比。

背景：200k 实体在 fit 视图下每个约 0.7px，仍被逐子路径描边 → 116ms。
CAD 的常规做法是缩小时用「点」代替形状。测一下 drawPoints 的真实成本。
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
N = 200_000


def bench(label, fn, reps=5):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    print(f"  {label:<58} {ts[len(ts) // 2]:8.2f} ms")
    return ts[len(ts) // 2]


rng = np.random.default_rng(11)
# 模拟真实布局：网格 + 抖动
pts = np.stack([
    rng.uniform(0, 10_000, N),
    rng.uniform(0, 50_000, N),
], axis=1)

print("=" * 78)
print(f"1. {N:,} 个点的绘制成本（世界坐标 + setTransform）")
print("=" * 78)

scale = 0.0162
tr = QTransform()
tr.translate(VW / 2, VH / 2)
tr.scale(scale, -scale)
tr.translate(-5000, -25000)

im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)


def make_polys(chunks):
    """按 chunks 份切分点集，模拟按瓦片分批。"""
    out = []
    per = (N + chunks - 1) // chunks
    for i in range(chunks):
        sub = pts[i * per:(i + 1) * per]
        if len(sub):
            out.append(QPolygonF([QPointF(x, y) for x, y in sub]))
    return out


for chunks in (1, 125, 500):
    polys = make_polys(chunks)
    for aa in (True, False):
        for w in (1.0, 2.0):
            def draw(polys=polys, aa=aa, w=w):
                im.fill(QColor(30, 30, 30))
                p = QPainter(im)
                p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
                p.setTransform(tr)
                pen = QPen(QColor(230, 230, 230))
                pen.setCosmetic(True)
                pen.setWidthF(w)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                for poly in polys:
                    p.drawPoints(poly)
                p.end()
            bench(f"drawPoints {chunks:>3} 批  aa={str(aa):<5} 宽 {w}", draw)

print()
print("=" * 78)
print("2. 对照：全部路径描边（各瓦片 1600 个子路径）")
print("=" * 78)


def make_paths(n_sub, el_per_sub, chunks):
    """每瓦片一个 path，内含若干子路径。"""
    out = []
    per = (n_sub + chunks - 1) // chunks
    for c in range(chunks):
        p = QPainterPath()
        for i in range(c * per, min((c + 1) * per, n_sub)):
            cx, cy = pts[i]
            p.moveTo(cx, cy)
            for k in range(1, el_per_sub):
                p.lineTo(cx + k * 10, cy + k * 10)
        if not p.isEmpty():
            out.append(p)
    return out


for el in (2, 6):
    paths = make_paths(N, el, 125)
    for aa in (True, False):
        def draw(paths=paths, aa=aa):
            im.fill(QColor(30, 30, 30))
            p = QPainter(im)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
            p.setTransform(tr)
            pen = QPen(QColor(230, 230, 230))
            pen.setCosmetic(True)
            pen.setWidthF(1.0)
            p.setPen(pen)
            for path in paths:
                p.drawPath(path)
            p.end()
        bench(f"drawPath 125 批 ×{el} 元素/子路径 aa={str(aa):<5}", draw)

print()
print("=" * 78)
print("3. 亚像素阈值下的混合策略：模拟实体尺寸分布")
print("=" * 78)
# 实体世界尺寸 ~50 单位，scale 变化 → 屏幕尺寸变化
for scale in (0.0162, 0.05, 0.1, 0.3, 1.0):
    px = 50 * scale
    print(f"  scale {scale:>7.4f} px/u  实体 50 单位 → {px:6.2f} px  "
          f"{'→ 用点' if px < 1.5 else '→ 用路径'}")

print()
print("=" * 78)
print("4. 混合绘制：20% 大实体用路径 + 80% 小实体用点")
print("=" * 78)
n_big = N // 5
big_paths = make_paths(n_big, 6, 125)
small_polys = make_polys(125)


def hybrid(aa):
    im.fill(QColor(30, 30, 30))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    p.setTransform(tr)
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    p.setPen(pen)
    for path in big_paths:
        p.drawPath(path)
    for poly in small_polys:
        p.drawPoints(poly)
    p.end()


for aa in (True, False):
    bench(f"混合 40k 路径 + 200k 点  aa={aa}", lambda aa=aa: hybrid(aa))
