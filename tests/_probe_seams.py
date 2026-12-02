"""接缝检测：一层均匀细线，检查渲染结果是否出现周期性暗带/亮带。

不变量：
  ① 每行的墨量应大致恒定（瓦片接缝处若重复混合会出现尖峰）
  ② 平移整数像素后，墨量分布应整体平移（形状不变）
  ③ 平移后总墨量恒定（无丢失、无叠加）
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
from app.render.pipeline import RenderPipeline

VW, VH = 900, 600


def ink(im, w, h):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(h, w, 4)[:, :, 0]
    return np.clip(a.astype(np.float64) - config.BG_COLOR[0], 0, None)


def make_doc():
    d = Document.new()
    m = d.modelspace()
    # 一批等距竖线（跨越多个瓦片），外加一个斜线网格
    for i in range(80):
        x = 100.0 + i * 37.0
        m.add_line((x, 100.0), (x, 1500.0))
    for i in range(40):
        y = 100.0 + i * 37.0
        m.add_line((100.0, y), (2000.0, y))
    return d


doc = make_doc()
doc.rebuild_index()
pipe = RenderPipeline()
pipe.ensure_built(doc)
print(f"瓦片边长 {pipe.grid.tile_size}  瓦片数 {len(pipe.grid)}  "
      f"级别梯子 {tuple(round(v,2) for v in pipe.grid.ladder)}")

cam = Camera()
cam.fit(*doc.bounds(), VW, VH)
print(f"scale {cam.scale:.6f}")

im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)


def render_at(camx, camy):
    c = Camera(cx=camx, cy=camy, scale=cam.scale)
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    pipe.render(p, doc, c, VW, VH)
    p.end()
    return ink(im, VW, VH)


w0 = render_at(cam.cx, cam.cy)
tot0 = w0.sum()
print(f"总墨量 {tot0:,.0f}")

# ---- 列/行剖面：找周期性尖峰 ----
cols = w0.sum(axis=0)
rows = w0.sum(axis=1)

# 瓦片在屏幕上的宽度
tile_px = pipe.grid.tile_size * cam.scale
print(f"瓦片屏幕尺寸 {tile_px:.2f} px")

def report(name, sig):
    med = float(np.median(sig))
    print(f"  {name}: 中位 {med:.0f}  最小 {sig.min():.0f}  最大 {sig.max():.0f}  "
          f"CV {sig.std()/max(med,1):.4f}")

print("剖面统计（竖线场景，列剖面应大致均匀）")
report("列", cols[cols > 0])
report("行", rows[rows > 0])

# 检查是否有整列异常（>1.5 倍中位）
med = float(np.median(cols[cols > 0]))
spikes = np.where(cols > med * 1.5)[0]
print(f"  列尖峰(>1.5×中位) {len(spikes)} 列: {spikes[:12].tolist()}")

medr = float(np.median(rows[rows > 0]))
spikes_r = np.where(rows > medr * 1.5)[0]
print(f"  行尖峰(>1.5×中位) {len(spikes_r)} 行: {spikes_r[:12].tolist()}")
if spikes_r.size:
    print(f"  行尖峰间距 {np.diff(spikes_r)[:12].tolist()}")

# ---- 平移不变量 ----
print("\n平移不变量（整数像素平移，总墨量应恒定）")
for step in (1, 2, 5, 13, 40):
    c2 = Camera(cx=cam.cx, cy=cam.cy, scale=cam.scale)
    c2.pan_pixels(float(step), 0.0)
    w = render_at(c2.cx, c2.cy)
    ratio = w.sum() / tot0
    # 与 w0 的比较（不要求像素一致，只看总量与剖面形状）
    cols2 = w.sum(axis=0)
    shape_err = np.abs(np.sort(cols) - np.sort(cols2)).mean()
    print(f"  右移 {step:2d}px: 墨量比 {ratio:.4f}  剖面分布差异 {shape_err:.1f}")
