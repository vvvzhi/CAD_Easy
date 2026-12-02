"""三方对照：不分瓦片真值 vs build()（分瓦片直绘）vs render()（光栅缓存）。"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPainterPath

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app import config
from app.kernel.document import Document
from app.render.camera import Camera
from app.render.painter_backend import PainterBackend
from app.render.pipeline import RenderPipeline

VW, VH = 900, 600


def ink_of(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, 0]
    return np.clip(a.astype(np.float64) - config.BG_COLOR[0], 0, None)


def make_doc(kind):
    d = Document.new()
    m = d.modelspace()
    if kind == "h":
        for i in range(30):
            m.add_line((100.0, 150.0 + i * 61.0), (2900.0, 150.0 + i * 61.0))
    elif kind == "c":
        for i in range(6):
            m.add_circle((400 + i * 400, 900), 150)
    else:
        for i in range(60):
            m.add_line((100.0 + i * 47.0, 100.0), (100.0 + i * 47.0, 1800.0))
    return d


for kind, label in (("h", "横线"), ("c", "圆"), ("v", "竖线")):
    doc = make_doc(kind)
    doc.rebuild_index()
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    cam = Camera()
    cam.fit(*doc.bounds(), VW, VH)
    pipe = RenderPipeline()
    pipe.ensure_built(doc)

    # ---- 真值：所有实体路径合成一个 QPainterPath，只画一次，不裁剪 ----
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setTransform(cam.qtransform(VW, VH))
    all_path = QPainterPath()
    for tile in list(pipe.grid.tiles.values()) + [pipe.grid.oversized]:
        for b in range(4):
            for style, path in tile.buckets[b].items():
                if not all_path.isEmpty() and tile is not list(pipe.grid.tiles.values())[0]:
                    pass
        break
    # 直接按实体取路径，避免瓦片复制
    handles = doc.registry.handle_of
    for i in range(len(doc.registry)):
        ent = doc.get_entity(handles(i))
        if ent is None:
            continue
        pth = doc.geom_to_path(ent, pipe.builder)
        if pth is not None and not pth.isEmpty():
            all_path.addPath(pth)
    from app.render.raster_cache import make_pen
    p.setPen(make_pen((255, 255, 255), 1.0, ()))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(all_path)
    p.end()
    w_true = ink_of(im)

    # ---- build() 分瓦片直绘 ----
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    batches, st = pipe.build(doc, cam, VW, VH)
    be = PainterBackend()
    be.attach(p, cam, VW, VH)
    be.set_antialias(st.antialias)
    for b in batches:
        be.submit(b)
    be.detach()
    p.end()
    w_build = ink_of(im)

    # ---- render() 光栅缓存 ----
    pipe.rasters.clear()
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    pipe.render(p, doc, cam, VW, VH)
    p.end()
    w_raster = ink_of(im)

    t = w_true.sum()
    print(f"\n{label}  瓦片 {pipe.last_keys}  边长 {pipe.grid.tile_size}")
    print(f"  真值(不裁剪)   {t:12,.0f}")
    print(f"  build()        {w_build.sum():12,.0f}  比 {w_build.sum()/t:.4f}")
    print(f"  render()       {w_raster.sum():12,.0f}  比 {w_raster.sum()/t:.4f}")
    for nm, w in (("build()", w_build), ("render()", w_raster)):
        d = np.abs(w - w_true)
        print(f"    {nm} vs 真值: MAE {d.mean():.3f}  >16级 {int((d>16).sum())}  最大 {d.max():.0f}")
