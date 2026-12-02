"""验证：LOD 亚像素剔除对缩小视图的影响。

0.015 px/u 时，10~80 世界单位的实体只有 0.15~1.2 像素。
这些实体画出来也看不见，应该直接剔除。
"""
import time
import numpy as np
from PySide6.QtCore import QPointF
from PySide6.QtGui import (QColor, QImage, QPainter, QPen, QPolygonF,
                           QTransform, QPainterPath)

W, H = 1600, 900
WORLD = 100_000.0


def bench(label, fn, reps=3):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t0)
    ts.sort()
    print(f"  {label:<48} {ts[len(ts)//2]*1000:8.2f} ms")


rng = np.random.default_rng(11)
N = 200_000
xs = rng.uniform(0, WORLD, N)
ys = rng.uniform(0, WORLD, N)
szs = rng.uniform(10, 80, N)


def build(scale, min_px=1.0):
    """按 LOD 阈值构造 path：屏幕尺寸小于 min_px 的实体跳过。"""
    p = QPainterPath()
    kept = 0
    for x, y, sz in zip(xs, ys, szs):
        if sz * scale < min_px:
            continue
        kept += 1
        p.addPolygon(QPolygonF([QPointF(x, y), QPointF(x + sz, y),
                                QPointF(x + sz, y + sz), QPointF(x, y + sz),
                                QPointF(x, y)]))
    return p, kept


def render(p, scale):
    im = QImage(W, H, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    pt = QPainter(im)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    tr = QTransform()
    tr.translate(W / 2, H / 2)
    tr.scale(scale, -scale)
    tr.translate(-WORLD / 2, -WORLD / 2)
    pt.setTransform(tr)
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pt.setPen(pen)
    pt.drawPath(p)
    pt.end()


print("=" * 72)
print("对比：有无 LOD 亚像素剔除")
print("=" * 72)
for scale, label in ((0.015, "缩小 0.015px/u"), (0.05, "中等 0.05px/u"),
                     (0.2, "0.2px/u"), (1.0, "放大 1.0px/u")):
    p_all, n_all = build(scale, min_px=0.0)      # 不剔除
    p_lod, n_lod = build(scale, min_px=1.0)      # 剔除亚像素
    p_lod2, n_lod2 = build(scale, min_px=3.0)    # 更激进

    print(f"\n  --- {label} ---")
    print(f"      不剔除: {n_all:>7} 实体")
    bench("        绘制全部", lambda: render(p_all, scale))
    print(f"      剔除<1px: {n_lod:>7} 实体（省 {100*(1-n_lod/max(n_all,1)):.1f}%）")
    bench("        绘制 LOD", lambda: render(p_lod, scale))
    if n_lod2 > 0:
        print(f"      剔除<3px: {n_lod2:>7} 实体（省 {100*(1-n_lod2/max(n_all,1)):.1f}%）")
        bench("        绘制 LOD3", lambda: render(p_lod2, scale))
