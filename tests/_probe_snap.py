"""验证：贴图目标吸附到整数像素，是否消除重采样模糊。"""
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


def cov(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        im.height(), im.width(), 4)[:, :, :3]
    return a.max(axis=2).astype(np.int16) > BG + 25


def pen():
    q = QPen(QColor(235, 235, 235))
    q.setCosmetic(True)
    q.setWidthF(1.0)
    q.setCapStyle(Qt.PenCapStyle.RoundCap)
    return q


def make_geom(W, n=60):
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


def run(W, scale, snap, cam_off=(0.0, 0.0)):
    path = make_geom(W)
    cam = Camera(cx=W / 2 + cam_off[0], cy=W / 2 + cam_off[1], scale=scale)
    tr_cam = cam.qtransform(VW, VH)

    # 直接绘制
    im_a = QImage(VW, VH, FMT)
    im_a.fill(QColor(BG, BG, BG))
    pa = QPainter(im_a)
    pa.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pa.setTransform(tr_cam)
    pa.setPen(pen())
    pa.setBrush(Qt.BrushStyle.NoBrush)
    pa.drawPath(path)
    pa.end()

    # 光栅化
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

    # 目标屏幕矩形
    wx0, wy0 = -mw, -mw
    wx1, wy1 = W + mw, W + mw
    sx0, sy0 = cam.world_to_screen(wx0, wy1, VW, VH)   # 左上
    sx1, sy1 = cam.world_to_screen(wx1, wy0, VW, VH)   # 右下
    if snap:
        sx0, sy0 = round(sx0), round(sy0)
        sx1, sy1 = round(sx1), round(sy1)

    im_b = QImage(VW, VH, FMT)
    im_b.fill(QColor(BG, BG, BG))
    pc = QPainter(im_b)
    pc.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pc.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, not snap)
    pc.drawImage(QRectF(sx0, sy0, sx1 - sx0, sy1 - sy0), tile,
                 QRectF(tile.rect()))
    pc.end()

    ca, cb = cov(im_a), cov(im_b)
    iou = (ca & cb).sum() / max((ca | cb).sum(), 1)
    return iou, int(ca.sum()), int(cb.sum())


print("=" * 84)
print("吸附到整数像素 vs 不吸附")
print("=" * 84)
for W, scale in ((100.0, 4.0), (100.0, 8.0), (100.0, 16.0),
                 (100.0, 6.37), (100.0, 11.3), (250.0, 3.7)):
    print(f"\n  瓦片 {W:.0f} 世界单位，scale {scale}")
    for snap in (False, True):
        iou, na, nb = run(W, scale, snap)
        print(f"    snap={str(snap):<5}  IoU {iou:.3f}  直接 {na:>6}  贴图 {nb:>6}  "
              f"{'✓' if iou > 0.9 else '✗'}")

print()
print("=" * 84)
print("相机亚像素偏移（模拟平移中的分数位置）")
print("=" * 84)
for off in ((0.0, 0.0), (0.13, 0.27), (0.5, 0.5), (0.73, 0.41)):
    print(f"\n  相机偏移 {off}")
    for snap in (False, True):
        iou, _, _ = run(100.0, 8.0, snap, off)
        print(f"    snap={str(snap):<5}  IoU {iou:.3f}")
