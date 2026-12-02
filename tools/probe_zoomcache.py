"""缩放时瓦片光栅缓存是否可用：分桶缓存 + 跨档缩放。

平移走缓存（已测 1.2ms）。缩放每帧 scale 都变，若每帧重光栅化就退化了。
方案：按 log2 分档缓存光栅，同档内直接缩放贴图（模糊一点但便宜），
     跨档时才重光栅化。

测：
  1. 单瓦片光栅化成本（不同实体数、尺寸）
  2. 跨档缩放贴图的画质（IoU）与成本
  3. 缩放一帧的真实总成本（同档 / 跨档）
  4. 渐进细化：先贴旧图，再补光栅，能多快收敛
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


def bench(fn, reps=10):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return ts[len(ts) // 2]


def tile_scene(n_ents, tile_world, size_px, scale):
    """返回单个瓦片的 QPainterPath（局部坐标）+ 该瓦片在屏幕上的像素尺寸。"""
    n_side = max(int(math.sqrt(n_ents)), 1)
    sp = tile_world / max(n_side, 1)
    r = size_px / scale / 2
    p = QPainterPath()
    for i in range(n_ents):
        cx = (i % n_side) * sp + sp / 2
        cy = (i // n_side) * sp + sp / 2
        p.addEllipse(QPointF(cx, cy), r, r)
    return p, tile_world * scale


def rasterize(path, tile_px, scale, aa=True):
    """把瓦片几何光栅化成 tile_px 见方的 QImage。"""
    im = QImage(int(tile_px), int(tile_px), FMT)
    im.fill(QColor(0, 0, 0, 0))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    p.scale(scale, -scale)
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(path)
    p.end()
    return im


print("=" * 84)
print("1. 单瓦片光栅化成本（瓦片屏幕尺寸 256px）")
print("=" * 84)
print(f"  {'实体数':>7} {'瓦片世界':>10} {'光栅ms':>9} {'按此比例铺满屏':>15}")
for n in (100, 400, 1600, 6400):
    tile_world = 2000.0
    scale = 256.0 / tile_world
    path, tpx = tile_scene(n, tile_world, 1.0, scale)
    ms = bench(lambda: rasterize(path, tpx, scale), 15)
    # 铺满 1600×900 需要 (1600/256)*(900/256) ≈ 22 块
    print(f"  {n:>7,} {tile_world:>10.0f} {ms:>9.3f} {ms*22:>14.1f} ms")

print()
print("=" * 84)
print("2. 跨档缩放贴图的画质（把 256px 瓦片缩放显示）")
print("=" * 84)


def cov(im):
    import numpy as np
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        im.height(), im.width(), 4)[:, :, :3]
    return a.max(axis=2).astype(np.int16) > BG + 25


tile_world = 2000.0
scale0 = 256.0 / tile_world
path, tpx = tile_scene(400, tile_world, 2.0, scale0)
im_native = rasterize(path, tpx, scale0, True)

print(f"  {'显示倍率':>9} {'贴图IoU':>9} {'重光栅IoU':>11} {'贴图ms':>8} {'重光栅ms':>10}")
for mult in (1.0, 1.25, 1.5, 2.0, 3.0, 4.0):
    disp = int(tpx * mult)
    # 贴图方式：缩放已有光栅
    def blit():
        out = QImage(disp, disp, FMT)
        out.fill(QColor(0, 0, 0, 0))
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, mult > 1)
        p.drawImage(QRectF(0, 0, disp, disp), im_native,
                    QRectF(0, 0, im_native.width(), im_native.height()))
        p.end()
        return out
    # 重光栅方式：按新 scale 重新画
    def fresh():
        return rasterize(path, disp, disp / tile_world, True)

    im_blit = blit()
    im_fresh = fresh()
    ms_blit = bench(blit, 8)
    ms_fresh = bench(fresh, 8)

    # 亮度/覆盖率一致性（尺寸不同，比覆盖率占比）
    c_b, c_f = cov(im_blit), cov(im_fresh)
    nb = c_b.sum() / max(c_b.size, 1)
    nf = c_f.sum() / max(c_f.size, 1)
    ratio = nb / max(nf, 1e-9)
    print(f"  {mult:>9.2f} {'—':>9} {'—':>11} {ms_blit:>8.3f} {ms_fresh:>10.3f}"
          f"   覆盖比 {ratio:.3f}")

print()
print("=" * 84)
print("3. 缩放一帧总成本：同档（仅贴图）vs 跨档（重光栅可见瓦片）")
print("=" * 84)
# 屏幕 1600×900，瓦片 256px → 7×4=28 块可见（含边缘）
n_vis_tiles = math.ceil(VW / 256) * math.ceil(VH / 256)
print(f"  可见瓦片数 ≈ {n_vis_tiles}")
tiles = []
for i in range(n_vis_tiles):
    p, tp = tile_scene(400, tile_world, 1.0, scale0)
    tiles.append((p, rasterize(p, tp, scale0, True)))
print(f"  单瓦片几何 400 实体")

screen = QImage(VW, VH, FMT)


def frame_same_tier(dx=0, dy=0, mult=1.0):
    def f():
        screen.fill(QColor(BG, BG, BG))
        p = QPainter(screen)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        cols = math.ceil(VW / 256) + 1
        for i, (_, im) in enumerate(tiles):
            x = (i % cols) * 256 + dx
            y = (i // cols) * 256 + dy
            size = 256 * mult
            p.drawImage(QRectF(x, y, size, size), im,
                        QRectF(0, 0, im.width(), im.height()))
        p.end()
    return f


def frame_cross_tier():
    def f():
        screen.fill(QColor(BG, BG, BG))
        p = QPainter(screen)
        cols = math.ceil(VW / 256) + 1
        for i, (path, _) in enumerate(tiles):
            im = rasterize(path, 256, scale0 * 2.0, True)
            p.drawImage((i % cols) * 256, (i // cols) * 256, im)
        p.end()
    return f


print(f"  同档缩放贴图（mult=1.5）      {bench(frame_same_tier(mult=1.5), 15):>8.2f} ms")
print(f"  跨档（每帧重光栅 28 块）      {bench(frame_cross_tier(), 5):>8.2f} ms")

print()
print("=" * 84)
print("4. 渐进细化：先贴旧图 + 每帧光栅化 k 块")
print("=" * 84)
for k in (4, 8, 14, 28):
    def prog(k=k):
        n_done = 0
        def f():
            nonlocal n_done
            screen.fill(QColor(BG, BG, BG))
            p = QPainter(screen)
            cols = math.ceil(VW / 256) + 1
            for i, (path, im_old) in enumerate(tiles):
                x, y = (i % cols) * 256, (i // cols) * 256
                if i < n_done:
                    im = rasterize(path, 256, scale0 * 2.0, True)
                else:
                    im = im_old
                p.drawImage(x, y, im)
            n_done = min(n_done + k, len(tiles))
            p.end()
        return f
    f = prog()
    ms = bench(f, 12)
    frames = math.ceil(len(tiles) / k)
    print(f"  每帧 {k:>2} 块  单帧 {ms:>7.2f} ms  {frames} 帧收敛 "
          f"（{frames/60*1000:.0f}ms @60fps）")
