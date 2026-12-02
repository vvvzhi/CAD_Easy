"""三种渲染方式的墨量对比，判定谁是基准、谁有多余/缺失。

  ① 单瓦片直绘  —— 每条几何只画一次 → 墨量基准
  ② 多瓦片直绘  —— 现有 build()（实体按 AABB 复制进每个相交瓦片）
  ③ 光栅缓存    —— render()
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

VW, VH = 900, 600


def ink_of(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, 0]
    return np.clip(a.astype(np.float64) - config.BG_COLOR[0], 0, None)


def make_doc():
    d = Document.new()
    m = d.modelspace()
    for i in range(60):
        x = 100.0 + i * 47.0
        m.add_line((x, 100.0), (x + 30.0, 1800.0))
    for i in range(30):
        y = 150.0 + i * 61.0
        m.add_line((100.0, y), (2900.0, y))
    m.add_circle((1500, 900), 400)
    return d


doc = make_doc()
doc.rebuild_index()
im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
cam = Camera()
cam.fit(*doc.bounds(), VW, VH)


def direct_draw(pipe):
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
    return ink_of(im), st, len(batches)


def raster_draw(pipe):
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    pipe.rasters.clear()
    st = pipe.render(p, doc, cam, VW, VH)
    p.end()
    return ink_of(im), st


# ① 单瓦片：把瓦片边长推到超过图纸尺寸
p1 = RenderPipeline()
p1.ensure_built(doc)
p1.grid.configure(doc.bounds(), len(doc.registry), target_per_tile=10 ** 9)
p1.grid.build(doc, p1.builder)
print(f"单瓦片 mode: tile {p1.grid.tile_size}  瓦片数 {len(p1.grid)}")
w1, st1, nb1 = direct_draw(p1)
print(f"① 单瓦片直绘   墨量 {w1.sum():12,.0f}   批次 {nb1}  可见 {st1.visible_entities}")

# ② 多瓦片直绘
p2 = RenderPipeline()
p2.ensure_built(doc)
w2, st2, nb2 = direct_draw(p2)
print(f"② 多瓦片直绘   墨量 {w2.sum():12,.0f}   批次 {nb2}  可见 {st2.visible_entities}  "
      f"瓦片 {p2.last_keys}  比 ① {w2.sum()/w1.sum():.3f}")

# ③ 光栅缓存
p3 = RenderPipeline()
p3.ensure_built(doc)
w3, st3 = raster_draw(p3)
print(f"③ 光栅缓存     墨量 {w3.sum():12,.0f}   块 {p3.rasters.count}  可见 {st3.visible_entities}  "
      f"比 ① {w3.sum()/w1.sum():.3f}")

# 逐像素：③ 相对 ① 的误差
for name, w in (("② 多瓦片直绘", w2), ("③ 光栅缓存", w3)):
    d = np.abs(w - w1)
    print(f"\n{name} vs ① :  MAE {d.mean():.3f}  最大 {d.max():.0f}  "
          f">32 级 {int((d>32).sum())} 像素  "
          f"过墨 {np.clip(w-w1,0,None).sum():,.0f}  缺墨 {np.clip(w1-w,0,None).sum():,.0f}")
