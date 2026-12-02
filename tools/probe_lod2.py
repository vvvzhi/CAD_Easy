"""原型验证：新瓦片结构（路径桶 + 点桶）能否达到 55fps。

设计：
    桶 i = 实体世界尺寸落在 [ladder[i], ladder[i+1])
    每帧选 level L：
        buckets >= L  → 画路径（形状够大）
        buckets <  L  → 画点  （亚像素，退化为中心点）

对比旧设计（丢弃 buckets < L）：
    旧：level=1 时丢掉所有 extent<31.25 的实体（圆 r15 → 整批消失）
    新：这些实体退化为点，保留视觉密度
"""
import sys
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
LOD = 4


def bench(label, fn, reps=7):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    print(f"  {label:<56} {ts[len(ts) // 2]:8.2f} ms")
    return ts[len(ts) // 2]


rng = np.random.default_rng(5)
# 每实体：中心点 + 世界尺寸
centers = np.stack([rng.uniform(0, 40_000, N), rng.uniform(0, 50_000, N)], axis=1)
extents = rng.choice([30.0, 45.0, 56.0, 300.0], size=N,
                     p=[0.34, 0.33, 0.30, 0.03])

ladder = (0.0, 31.25, 125.0, 500.0)
bucket = np.searchsorted(np.array(ladder[1:]), extents, side="right")

print("=" * 78)
print(f"1. QPolygonF 构造成本（{N:,} 点，分 125 瓦片）")
print("=" * 78)
TILES = 125
per = (N + TILES - 1) // TILES
idx_by_tile = [np.arange(i * per, min((i + 1) * per, N)) for i in range(TILES)]


def build_polys_numpy():
    out = []
    for idx in idx_by_tile:
        if idx.size == 0:
            continue
        arr = centers[idx]
        out.append(QPolygonF([QPointF(x, y) for x, y in arr.tolist()]))
    return out


t0 = time.perf_counter()
polys = build_polys_numpy()
print(f"  从 numpy.tolist() 构造      {(time.perf_counter()-t0)*1000:8.2f} ms  "
      f"({sum(len(p) for p in polys):,} 点)")

print()
print("=" * 78)
print("2. 每帧成本：level → 路径桶 + 点桶")
print("=" * 78)

tr = QTransform()
tr.translate(VW / 2, VH / 2)
tr.scale(0.0162, -0.0162)
tr.translate(-20000, -25000)

im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)

# 每个瓦片：每个桶一组路径 + 一组累积点
paths_by_bucket = [[QPainterPath() for _ in range(TILES)] for _ in range(LOD)]
for b in range(LOD):
    sel = np.nonzero(bucket == b)[0]
    if sel.size == 0:
        continue
    for ti, idx in enumerate(idx_by_tile):
        rows = np.intersect1d(sel, idx)
        if rows.size == 0:
            continue
        p = QPainterPath()
        for cx, cy in centers[rows]:
            p.moveTo(cx, cy)
            p.lineTo(cx + 20, cy + 20)
            p.lineTo(cx + 20, cy + 40)
        paths_by_bucket[b][ti] = p

# 累积点：pts_up_to[L] = 桶 0..L-1 的点
pts_up_to = {}
for L in range(1, LOD):
    mask = bucket < L
    rowset = np.nonzero(mask)[0]
    arr = [QPolygonF([QPointF(x, y) for x, y in centers[idx[np.isin(idx, rowset)]].tolist()])
           for idx in idx_by_tile]
    pts_up_to[L] = arr
    print(f"  pts_up_to[{L}]: {sum(len(a) for a in arr):,} 点")


def draw_frame(level, aa=True):
    im.fill(QColor(30, 30, 30))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    p.setTransform(tr)
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    p.setPen(pen)
    n_calls = 0
    for b in range(level, LOD):
        for path in paths_by_bucket[b]:
            if not path.isEmpty():
                p.drawPath(path)
                n_calls += 1
    if level > 0:
        for poly in pts_up_to[level]:
            if len(poly):
                p.drawPoints(poly)
                n_calls += 1
    p.end()
    return n_calls


for level in range(LOD):
    n_paths = sum(1 for b in range(level, LOD)
                  for pp in paths_by_bucket[b] if not pp.isEmpty())
    n_pts = sum(len(a) for a in pts_up_to.get(level, []))
    for aa in (True, False):
        bench(f"level={level} 路径批 {n_paths:>3} 点 {n_pts:>7} aa={str(aa):<5}",
              lambda l=level, a=aa: draw_frame(l, a))

print()
print("=" * 78)
print("3. 各缩放级别下的选择")
print("=" * 78)
for scale in (0.0162, 0.05, 0.2, 1.0):
    min_world = 1.0 / scale
    level = 0
    for i in range(1, len(ladder)):
        if ladder[i] <= min_world:
            level = i
        else:
            break
    n_paths = sum(1 for b in range(level, LOD)
                  for pp in paths_by_bucket[b] if not pp.isEmpty())
    n_pts = sum(len(a) for a in pts_up_to.get(level, []))
    print(f"  scale {scale:>7.4f}  1px={min_world:>8.1f} 单位  level={level}  "
          f"路径 {n_paths:>3} 批  点 {n_pts:>7}")
