"""决定性诊断：贴图误差是「AA 边缘阈值效应」还是「几何位移」。"""
import sys
import math
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QPainter, QPainterPath,
                           QPen, QTransform)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app.render.camera import Camera
from app.render.raster_cache import raster_size, _EDGE_PX

VW, VH = 800, 600
BG = 30
FMT = QImage.Format.Format_ARGB32_Premultiplied


def arr(im):
    return np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        im.height(), im.width(), 4)[:, :, :3].astype(np.int16)


def pen():
    q = QPen(QColor(235, 235, 235))
    q.setCosmetic(True)
    q.setWidthF(1.0)
    q.setCapStyle(Qt.PenCapStyle.RoundCap)
    return q


W = 100.0


def make_geom(n=60):
    p = QPainterPath()
    r = W * 0.05
    k = int(math.sqrt(n))
    sp = W / k
    for i in range(n):
        cx = (i % k) * sp + sp / 2
        cy = (i // k) * sp + sp / 2
        if i % 2 == 0:
            p.addEllipse(QPointF(cx, cy), r, r)
        else:
            p.moveTo(cx - r, cy - r)
            p.lineTo(cx + r, cy + r)
    return p


def compare(scale, cam_off=(0.0, 0.0)):
    path = make_geom()
    cam = Camera(cx=W / 2 + cam_off[0], cy=W / 2 + cam_off[1], scale=scale)

    im_a = QImage(VW, VH, FMT)
    im_a.fill(QColor(BG, BG, BG))
    pa = QPainter(im_a)
    pa.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pa.setTransform(cam.qtransform(VW, VH))
    pa.setPen(pen())
    pa.setBrush(Qt.BrushStyle.NoBrush)
    pa.drawPath(path)
    pa.end()

    mw = _EDGE_PX / scale
    px = raster_size(W, scale)
    tile = QImage(px, px, FMT)
    tile.fill(QColor(0, 0, 0, 0))
    pb = QPainter(tile)
    pb.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    tr = QTransform()
    tr.scale(scale, -scale)
    tr.translate(mw, -(W + mw))
    pb.setTransform(tr)
    pb.setPen(pen())
    pb.setBrush(Qt.BrushStyle.NoBrush)
    pb.drawPath(path)
    pb.end()

    sx0, sy0 = cam.world_to_screen(-mw, W + mw, VW, VH)
    sx1, sy1 = cam.world_to_screen(W + mw, -mw, VW, VH)
    im_b = QImage(VW, VH, FMT)
    im_b.fill(QColor(BG, BG, BG))
    pc = QPainter(im_b)
    pc.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pc.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    pc.drawImage(QRectF(sx0, sy0, sx1 - sx0, sy1 - sy0), tile, QRectF(tile.rect()))
    pc.end()

    a, b = arr(im_a), arr(im_b)
    d = np.abs(a - b).max(axis=2)
    mae = float(np.abs(a - b).mean())
    maxe = int(d.max())
    # 显著差异像素（>16 级）及其位置分布
    bad = d > 16
    n_bad = int(bad.sum())
    # 差异是多像素位移导致的？用 ±1px 平移后比较
    best = None
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            bb = np.roll(np.roll(b, dy, axis=0), dx, axis=1)
            m = float(np.abs(a - bb).mean())
            if best is None or m < best[0]:
                best = (m, dx, dy)
    return mae, maxe, n_bad, best


print("=" * 80)
print("贴图误差分析：MAE / 最大误差 / 显著差异像素数 / 最佳亚像素位移")
print("=" * 80)
print(f"  {'scale':>8} {'MAE':>8} {'maxErr':>8} {'>16级像素':>11} {'最佳位移':>12} 结论")
for scale in (1.0, 2.0, 4.0, 6.37, 8.0, 11.3, 16.0, 32.0):
    mae, maxe, n_bad, (bm, dx, dy) = compare(scale)
    verdict = ("完全一致" if mae < 0.5 else
               "轻微 AA 差" if mae < 3 else
               "有明显差" if mae < 12 else "严重")
    print(f"  {scale:>8.2f} {mae:>8.3f} {maxe:>8} {n_bad:>11,} "
          f"({dx:>2},{dy:>2}) mae={bm:.3f}  {verdict}")

print()
print("=" * 80)
print("说明：若「最佳位移」的 mae 与不位移接近，说明不是整体位移，")
print("      而是抗锯齿边缘的细微差异（视觉不可辨）。")
print("=" * 80)
for scale in (4.0, 6.37, 11.3):
    mae, maxe, n_bad, (bm, dx, dy) = compare(scale)
    print(f"  scale {scale:>5.2f}  位移前 {mae:.3f}  位移后 {bm:.3f}  "
          f"{'→ 无整体位移 ✓' if abs(mae-bm) < 0.3 else '→ 疑似位移'}")
