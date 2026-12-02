"""对比「光栅缓存渲染」与「直接路径渲染」的像素一致性。

若两者在整数缩放下几乎逐像素相同，缓存就是安全的：
平移/缩放不改变几何，只是复用同一份光栅。
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app import config
from app.kernel.document import Document
from app.render.camera import Camera
from app.render.painter_backend import PainterBackend
from app.render.pipeline import RenderPipeline

VW, VH = 1200, 700


def make_doc(n):
    d = Document.new()
    m = d.modelspace()
    per_row, spacing = 60.0, 50.0
    for i in range(n):
        x = (i % 60) * spacing
        y = (i // 60) * spacing
        k = i % 5
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40))
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15)
        elif k == 2:
            m.add_arc((x + 20, y + 20), 14, 20, 250)
        elif k == 3:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb")
        else:
            m.add_line((x + 5, y + 40), (x + 45, y))
    return d


def paint(im, fn):
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    fn(p)
    p.end()


def gray(im):
    return np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        VH, VW, 4)[:, :, :3].astype(np.int16)


doc = make_doc(1200)
doc.rebuild_index()
pipe = RenderPipeline()
pipe.ensure_built(doc)

for scale_mult, label in ((1.0, "整数缩放 ×1"), (2.0, "整数缩放 ×2")):
    cam = Camera()
    cam.fit(*doc.bounds(), VW, VH)
    cam = Camera(cx=cam.cx, cy=cam.cy, scale=cam.scale * scale_mult)

    im_direct = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im_raster = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)

    pipe.rasters.clear()
    backend = PainterBackend()

    def direct(p):
        batches, st = pipe.build(doc, cam, VW, VH)
        backend.attach(p, cam, VW, VH)
        backend.set_antialias(True)
        for b in batches:
            backend.submit(b)
        backend.detach()

    paint(im_direct, direct)
    paint(im_raster, lambda p: pipe.render(p, doc, cam, VW, VH))

    a, b = gray(im_direct), gray(im_raster)
    diff = np.abs(a - b)
    mae = float(diff.mean())
    # 只统计「有笔画」的像素（任一图非背景），避免大片空白稀释误差
    ink = (a.max(axis=2) > config.BG_COLOR[0] + 8) | (b.max(axis=2) > config.BG_COLOR[0] + 8)
    n_ink = int(ink.sum())
    mae_ink = float(diff[ink].mean()) if n_ink else 0.0
    big = int((diff.max(axis=2) > 48).sum())
    print(f"{label}")
    print(f"  笔画像素 {n_ink:,}   全图 MAE {mae:.3f}   笔画区 MAE {mae_ink:.3f}")
    print(f"  差异 >48 级 {big:,} 像素（占笔画 {100.0*big/max(n_ink,1):.3f}%）")
    print(f"  光栅块 {pipe.rasters.count}  {pipe.rasters.nbytes/1e6:.1f}MB  "
          f"级别 {pipe.last_level}  瓦片 {pipe.last_keys}")
    print()
