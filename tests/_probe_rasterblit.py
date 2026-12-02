"""验证：瓦片光栅图在世界变换下贴回，是否与直接绘制像素一致。

这是光栅缓存方案的正确性核心。若 blit 与 drawPath 的结果不同，
说明世界矩形→屏幕矩形的映射有误（y 翻转、边距、半像素偏移）。
"""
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


def gray(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        im.height(), im.width(), 4)[:, :, :3]
    return a.mean()


def make_geom(tile_world, n=60):
    """瓦片局部几何（世界坐标，原点在瓦片左下角）。"""
    p = QPainterPath()
    r = tile_world * 0.04
    k = int(math.sqrt(n))
    sp = tile_world / k
    for i in range(n):
        cx = (i % k) * sp + sp / 2
        cy = (i // k) * sp + sp / 2
        if i % 2 == 0:
            p.addEllipse(QPointF(cx, cy), r, r)
        else:
            p.moveTo(cx - r, cy - r)
            p.lineTo(cx + r, cy + r)
    return p


def pen():
    q = QPen(QColor(235, 235, 235))
    q.setCosmetic(True)
    q.setWidthF(1.0)
    q.setCapStyle(Qt.PenCapStyle.RoundCap)
    return q


TILE_WORLD = 100.0


def test_at(scale, cam_cx=None, cam_cy=None):
    """在给定缩放下比较：直接绘制 vs 光栅贴图。"""
    tile_x0, tile_y0 = 0.0, 0.0
    path = make_geom(TILE_WORLD)

    cam = Camera(cx=cam_cx if cam_cx is not None else TILE_WORLD / 2,
                 cy=cam_cy if cam_cy is not None else TILE_WORLD / 2,
                 scale=scale)

    # ---------- A: 直接绘制 ----------
    im_a = QImage(VW, VH, FMT)
    im_a.fill(QColor(BG, BG, BG))
    pa = QPainter(im_a)
    pa.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pa.setTransform(cam.qtransform(VW, VH))
    pa.setPen(pen())
    pa.setBrush(Qt.BrushStyle.NoBrush)
    pa.translate(tile_x0, tile_y0)
    pa.drawPath(path)
    pa.end()

    # ---------- B: 光栅 + 贴图 ----------
    mw = _EDGE_PX / scale
    px = raster_size(TILE_WORLD, scale)
    tile_im = QImage(px, px, FMT)
    tile_im.fill(QColor(0, 0, 0, 0))
    pb = QPainter(tile_im)
    pb.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    tr = QTransform()
    tr.scale(scale, -scale)
    top = tile_y0 + TILE_WORLD + mw
    tr.translate(-(tile_x0 - mw), -top)
    pb.setTransform(tr)
    pb.setPen(pen())
    pb.setBrush(Qt.BrushStyle.NoBrush)
    pb.drawPath(path)
    pb.end()

    # 贴回：图像覆盖的世界矩形
    world_rect = QRectF(tile_x0 - mw, tile_y0 - mw,
                        TILE_WORLD + 2 * mw, TILE_WORLD + 2 * mw)

    im_b = QImage(VW, VH, FMT)
    im_b.fill(QColor(BG, BG, BG))
    pc = QPainter(im_b)
    pc.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pc.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    pc.setTransform(cam.qtransform(VW, VH))
    pc.drawImage(world_rect, tile_im, QRectF(tile_im.rect()))
    pc.end()

    ca, cb = cov(im_a), cov(im_b)
    iou = (ca & cb).sum() / max((ca | cb).sum(), 1)
    return ca.sum(), cb.sum(), iou, gray(im_a), gray(im_b)


print("=" * 78)
print("光栅贴图 vs 直接绘制（瓦片 100 世界单位，60 图元）")
print("=" * 78)
print(f"  {'scale':>9} {'直接px':>9} {'贴图px':>9} {'IoU':>7} {'亮度A':>8} {'亮度B':>8} 判定")
for scale in (1.0, 2.0, 4.0, 8.0, 16.0, 32.0):
    na, nb, iou, ga, gb = test_at(scale)
    ok = "✓" if iou > 0.90 else ("~" if iou > 0.7 else "✗")
    print(f"  {scale:>9.1f} {na:>9,} {nb:>9,} {iou:>7.3f} {ga:>8.2f} {gb:>8.2f} {ok}")

print()
print("=" * 78)
print("2. 相机偏移（瓦片在屏幕不同位置，验证映射无偏移）")
print("=" * 78)
print(f"  {'相机中心':>20} {'scale':>7} {'IoU':>7} {'Δpx':>7}")
for cx, cy in ((50, 50), (48, 52), (52.5, 47.5), (45, 55)):
    na, nb, iou, _, _ = test_at(4.0, cx, cy)
    print(f"  ({cx:>6},{cy:>6}) {4.0:>7.1f} {iou:>7.3f} {abs(na-nb):>7}")

print()
print("=" * 78)
print("3. 拼接：4 块瓦片拼接处是否出现缝隙（相邻瓦片各画一条跨界线）")
print("=" * 78)


def split_test(scale=8.0, half_world=100.0):
    """两个横向相邻瓦片，各画满边界线，检查拼接处像素。"""
    tiles = [(0.0, 0.0), (half_world, 0.0)]
    cam = Camera(cx=half_world, cy=half_world / 2, scale=scale)

    def geom(x0):
        p = QPainterPath()
        # 横向长线跨越整个瓦片 + 一条竖线在边界
        p.moveTo(0, half_world / 2)
        p.lineTo(half_world, half_world / 2)
        p.moveTo(half_world, 0)
        p.lineTo(half_world, half_world)
        return p

    def tile_img(x0):
        mw = _EDGE_PX / scale
        px = raster_size(half_world, scale)
        im = QImage(px, px, FMT)
        im.fill(QColor(0, 0, 0, 0))
        p = QPainter(im)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        tr = QTransform()
        tr.scale(scale, -scale)
        tr.translate(-(x0 - mw), -(half_world + mw))
        p.setTransform(tr)
        p.setPen(pen())
        p.drawPath(geom(x0))
        p.end()
        return im, mw

    # 直接绘制全图
    im_a = QImage(VW, VH, FMT)
    im_a.fill(QColor(BG, BG, BG))
    pa = QPainter(im_a)
    pa.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pa.setTransform(cam.qtransform(VW, VH))
    pa.setPen(pen())
    for x0, y0 in tiles:
        pa.save()
        pa.translate(x0, y0)
        pa.drawPath(geom(x0))
        pa.restore()
    pa.end()

    # 光栅贴图
    im_b = QImage(VW, VH, FMT)
    im_b.fill(QColor(BG, BG, BG))
    pc = QPainter(im_b)
    pc.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pc.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    pc.setTransform(cam.qtransform(VW, VH))
    for x0, y0 in tiles:
        im, mw = tile_img(x0)
        pc.drawImage(QRectF(x0 - mw, y0 - mw, half_world + 2 * mw, half_world + 2 * mw),
                     im, QRectF(im.rect()))
    pc.end()

    ca, cb = cov(im_a), cov(im_b)
    iou = (ca & cb).sum() / max((ca | cb).sum(), 1)
    # 拼接处：世界 x=half_world 对应的屏幕列
    sx = (half_world - cam.cx) * cam.scale + VW / 2
    col_b = cov(im_b)[:, max(int(sx) - 2, 0):int(sx) + 3].sum()
    col_a = cov(im_a)[:, max(int(sx) - 2, 0):int(sx) + 3].sum()
    return iou, int(col_a), int(col_b), sx


for sc in (2.0, 4.0, 8.0, 16.0):
    iou, ca, cb_, sx = split_test(sc)
    print(f"  scale {sc:>5.1f}  IoU {iou:.3f}  接缝处像素 直接 {ca:>6} 贴图 {cb_:>6}  "
          f"{'✓' if iou > 0.9 else '✗'}  (接缝列 x={sx:.0f})")
