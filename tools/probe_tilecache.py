"""瓦片光栅缓存：平移时只做 blit，能否让 pan 接近零成本。

理由：平移是交互中最频繁的操作，且纯平移时**几何完全不变**，
     只是屏幕位置整体偏移。若把瓦片预光栅化成 QImage，
     平移 = 按偏移 blit（memcpy 级），无需再次光栅化曲线。

本探针测：
  1. QImage blit 的成本（整屏 vs 分瓦片）
  2. 变化视口下的「blit + 补画新暴露区」成本
  3. 缓存分辨率对内存与画质的影响
"""
import sys
import math
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QPainter, QPainterPath,
                           QPen, QPixmap, QTransform)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

VW, VH = 1600, 900
BG = 30


def bench(fn, reps=15):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return ts[len(ts) // 2]


print("=" * 80)
print("1. 整屏 QImage blit 成本")
print("=" * 80)
src = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
src.fill(QColor(80, 120, 160))
dst = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
dst.fill(QColor(BG, BG, BG))


def blit_full():
    p = QPainter(dst)
    p.drawImage(0, 0, src)
    p.end()


print(f"  整屏 1600×900 贴图              {bench(blit_full):8.2f} ms")


def blit_offset(dx, dy):
    def f():
        p = QPainter(dst)
        dst.fill(QColor(BG, BG, BG))
        p.drawImage(QRectF(dx, dy, VW, VH), src, QRectF(0, 0, VW, VH))
        p.end()
    return f


for dx in (1, 17, 143):
    print(f"  整屏贴图 + 偏移 {dx:>4}px（含清屏）  {bench(blit_offset(dx, 7)):8.2f} ms")


def blit_no_clear(dx, dy):
    def f():
        p = QPainter(dst)
        p.drawImage(QRectF(dx, dy, VW, VH), src, QRectF(0, 0, VW, VH))
        p.end()
    return f


print(f"  整屏贴图 + 偏移（不含清屏）        {bench(blit_no_clear(17, 7)):8.2f} ms")

print()
print("=" * 80)
print("2. 瓦片光栅缓存：125 块 1600×1600 缩略图，按偏移贴回")
print("=" * 80)
# 模拟：2000 世界单位边长的瓦片，在 0.0162 px/u 下是 32px；
# 但缓存按 1:1 世界→像素（即放大后仍清晰），这里取中位 256px 瓦片
TILE_PX = 256
n_tiles = 125
tiles = []
for i in range(n_tiles):
    t = QImage(TILE_PX, TILE_PX, QImage.Format.Format_ARGB32_Premultiplied)
    t.fill(QColor(0, 0, 0, 0))
    p = QPainter(t)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(200, 200, 200))
    pen.setCosmetic(True)
    p.setPen(pen)
    for k in range(20):
        p.drawEllipse(QPointF(20 + k * 12, 40 + k * 9), 5, 5)
    p.end()
    tiles.append(t)

mem_mb = n_tiles * TILE_PX * TILE_PX * 4 / 1e6
print(f"  缓存 {n_tiles} 块 × {TILE_PX}px = {mem_mb:.1f} MB")

cols = 25
screen = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)


def draw_tiles(offx, offy):
    def f():
        screen.fill(QColor(BG, BG, BG))
        p = QPainter(screen)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        for i, t in enumerate(tiles):
            x = offx + (i % cols) * TILE_PX
            y = offy + (i // cols) * TILE_PX
            if x > -TILE_PX and x < VW and y > -TILE_PX and y < VH:
                p.drawImage(x, y, t)
        p.end()
    return f


print(f"  125 块贴图（静态）              {bench(draw_tiles(0, 0)):8.2f} ms")
print(f"  125 块贴图（偏移 13,9）         {bench(draw_tiles(13, 9)):8.2f} ms")
print(f"  125 块贴图（偏移 143,71）       {bench(draw_tiles(143, 71)):8.2f} ms")

print()
print("=" * 80)
print("3. QPixmap 是否更快（走平台后端）")
print("=" * 80)
pm_tiles = [QPixmap.fromImage(t) for t in tiles[:40]]
pm_screen = QPixmap(VW, VH)


def draw_pm(offx, offy):
    def f():
        p = QPainter(pm_screen)
        p.fillRect(0, 0, VW, VH, QColor(BG, BG, BG))
        for i, t in enumerate(pm_tiles):
            p.drawPixmap(offx + (i % 10) * TILE_PX, offy + (i // 10) * TILE_PX, t)
        p.end()
    return f


print(f"  40 块 QPixmap 贴图              {bench(draw_pm(0, 0)):8.2f} ms")
print(f"  40 块 QPixmap（偏移 13,9）      {bench(draw_pm(13, 9)):8.2f} ms")

print()
print("=" * 80)
print("4. 结论对比：光栅化 50k 圆 vs 贴图 125 块")
print("=" * 80)
print(f"  光栅化 50k 圆（AA）             ≈ 74.60 ms")
print(f"  贴图 125 块（偏移）             ≈ {bench(draw_tiles(13, 9)):8.2f} ms")
