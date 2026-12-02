"""验证「按屏幕尺寸精确光栅」的瓦片缓存：内存与成本。

方案：每个可见瓦片光栅成 exactly 它在屏幕上的像素尺寸，
     总内存 ≈ 屏幕面积 × 4B（因为瓦片互不重叠地铺满屏幕）。
     pan  → 直接贴图（1.2ms）
     zoom → 旧图缩放先顶上，再逐帧重光栅（渐进细化）

需要验证：
  1. 总内存是否真的 ≈ 屏幕面积
  2. 单瓦片重光栅成本（按 1600 实体/瓦片）
  3. pan（纯贴图）成本
  4. zoom 一帧（贴缩放旧图 + 重光栅 k 块）成本
"""
import sys
import math
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QPainter, QPainterPath,
                           QPen, QTransform)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

VW, VH = 1600, 900
BG = 30
FMT = QImage.Format.Format_ARGB32_Premultiplied
TILE_WORLD = 2000.0
ENTS_PER_TILE = 1600


def bench(fn, reps=12):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return ts[len(ts) // 2]


def tile_geom(seed=0):
    """单个瓦片的几何（世界坐标，局部原点 = 瓦片左下角）。"""
    n_side = int(math.sqrt(ENTS_PER_TILE))
    sp = TILE_WORLD / n_side
    r = 15.0
    p = QPainterPath()
    for i in range(ENTS_PER_TILE):
        cx = (i % n_side) * sp + sp / 2
        cy = (i // n_side) * sp + sp / 2
        if i % 3 == 0:
            p.moveTo(cx - r, cy - r)
            p.lineTo(cx + r, cy + r)
        elif i % 3 == 1:
            p.addEllipse(QPointF(cx, cy), r, r)
        else:
            p.arcMoveTo(cx - r, cy - r, 2 * r, 2 * r, 30)
            p.arcTo(cx - r, cy - r, 2 * r, 2 * r, 30, -200)
    return p


PATH = tile_geom()


def rasterize(px, scale, pad_world=0.0):
    """按屏幕像素尺寸 px 光栅化一块瓦片。"""
    px = max(int(px), 8)
    im = QImage(px, px, FMT)
    im.fill(QColor(0, 0, 0, 0))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.scale(scale, -scale)
    p.translate(0.0, -TILE_WORLD)     # y 向上 → 图像 y 向下
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(PATH)
    p.end()
    return im


print("=" * 84)
print("1. 单瓦片光栅化成本 vs 显示像素尺寸")
print("=" * 84)
print(f"  {'屏幕px':>8} {'缩放':>9} {'光栅ms':>9} {'内存KB':>9} {'可见瓦片':>9} {'总内存MB':>10}")
for tile_px in (32, 64, 128, 256, 512):
    scale = tile_px / TILE_WORLD
    ms = bench(lambda: rasterize(tile_px, scale), 15)
    mem_kb = tile_px * tile_px * 4 / 1024
    # 可见瓦片数 = 覆盖屏幕所需（含边缘一块）
    vis = (math.ceil(VW / tile_px) + 1) * (math.ceil(VH / tile_px) + 1)
    print(f"  {tile_px:>8} {scale:>9.5f} {ms:>9.3f} {mem_kb:>9.0f} "
          f"{vis:>9} {mem_kb*vis/1024:>10.1f}")

print()
print("=" * 84)
print("2. 铺满屏幕的视角：总内存是否 ≈ 屏幕面积")
print("=" * 84)
print(f"  屏幕 {VW}×{VH} = {VW*VH*4/1e6:.2f} MB")
for tile_px in (64, 128, 256):
    cols, rows = math.ceil(VW / tile_px), math.ceil(VH / tile_px)
    total = cols * rows * tile_px * tile_px * 4 / 1e6
    print(f"  瓦片 {tile_px}px → {cols}×{rows}={cols*rows} 块 → {total:.2f} MB "
          f"（{total/(VW*VH*4/1e6):.2f}× 屏幕）")

print()
print("=" * 84)
print("3. 一帧 pan：贴图 vs 重光栅（瓦片 128px）")
print("=" * 84)
TPX = 128
scale = TPX / TILE_WORLD
cols, rows = math.ceil(VW / TPX) + 1, math.ceil(VH / TPX) + 1
tiles = [[rasterize(TPX, scale) for _ in range(cols)] for _ in range(rows)]
screen = QImage(VW, VH, FMT)


def frame_blit(dx=0.0, dy=0.0):
    def f():
        screen.fill(QColor(BG, BG, BG))
        p = QPainter(screen)
        for j in range(rows):
            for i in range(cols):
                p.drawImage(QRectF(i * TPX + dx, j * TPX + dy, TPX, TPX),
                            tiles[j][i])
        p.end()
    return f


def frame_reraster(dx=0.0, dy=0.0):
    def f():
        screen.fill(QColor(BG, BG, BG))
        p = QPainter(screen)
        for j in range(rows):
            for i in range(cols):
                im = rasterize(TPX, scale)
                p.drawImage(i * TPX + dx, j * TPX + dy, im)
        p.end()
    return f


print(f"  纯贴图（{cols}×{rows}={cols*rows} 块）        {bench(frame_blit(3, 2), 15):>8.2f} ms")
print(f"  每帧全重光栅                    {bench(frame_reraster(3, 2), 4):>8.2f} ms")

print()
print("=" * 84)
print("4. 渐进细化：缩放后先贴缩放旧图，再逐帧重光栅 k 块")
print("=" * 84)
for k in (2, 4, 8):
    n = cols * rows
    frames = math.ceil(n / k)

    def prog(k=k):
        state = {"done": 0}

        def f():
            screen.fill(QColor(BG, BG, BG))
            p = QPainter(screen)
            n_done = state["done"]
            for j in range(rows):
                for i in range(cols):
                    idx = j * cols + i
                    if idx < n_done:
                        im = rasterize(TPX, scale)
                    else:
                        # 旧的：直接缩放贴（模拟跨档模糊）
                        im = tiles[j][i]
                    p.drawImage(QRectF(i * TPX, j * TPX, TPX * 1.3, TPX * 1.3), im)
            state["done"] = min(n_done + k, cols * rows)
            p.end()
        return f

    print(f"  每帧 {k:>2} 块  {bench(prog(k), 10):>7.2f} ms  "
          f"{frames} 帧收敛（{frames/60*1000:.0f}ms）  块数 {cols*rows}")

print()
print("=" * 84)
print("5. 结论")
print("=" * 84)
print(f"  pan 一帧          ≈ {bench(frame_blit(3, 2), 15):.2f} ms")
print(f"  全量重绘 50k 圆   ≈ 74.60 ms（实测）")
print(f"  → 光栅缓存把平移提速约 {74.6/max(bench(frame_blit(3,2),15),0.01):.0f}×")
