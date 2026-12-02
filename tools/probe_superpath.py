"""决定性实验：QPainter 绘制「含大量屏幕外子路径的超级 path」的成本。

问题：如果把全图按样式合并成一条 QPainterPath（平移时零重建），
      QPainter 每帧仍要遍历所有子路径做裁剪。这个成本能接受吗？

这决定 M0 渲染架构：
  方案甲：每帧只装配可见实体（Python 循环慢，2.6us/实体）
  方案乙：全图合并成批次，平移零重建（依赖 QPainter 裁剪效率）
"""
import time
import numpy as np
from PySide6.QtCore import QPointF
from PySide6.QtGui import (QColor, QImage, QPainter, QPen, QPolygonF,
                           QTransform, QPainterPath)

W, H = 1600, 900
TOTAL = 10_000_000.0     # 图纸世界尺寸
SCALE = 0.08             # 每世界单位像素 -> 屏幕视野约 20000 世界单位


def bench(label, fn, reps=5):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t0)
    ts.sort()
    print(f"  {label:<50} {ts[len(ts)//2]*1000:8.2f} ms")
    return ts[len(ts)//2]


def make_path(n_ents, spread, seed=1, pts=4):
    """构造一条含 n_ents 个子路径的 path，分布在 spread 世界范围内。"""
    rng = np.random.default_rng(seed)
    p = QPainterPath()
    for i in range(n_ents):
        x = rng.uniform(0, spread)
        y = rng.uniform(0, spread)
        sz = rng.uniform(20, 120)
        poly = QPolygonF([QPointF(x, y), QPointF(x + sz, y),
                          QPointF(x + sz, y + sz), QPointF(x, y + sz)])
        p.addPolygon(poly)
    return p


def draw_path(path, tr, aa=True):
    im = QImage(W, H, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    pt = QPainter(im)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    pt.setTransform(tr)
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pt.setPen(pen)
    pt.setBrush(__import__("PySide6.QtCore", fromlist=["Qt"]).Qt.BrushStyle.NoBrush)
    pt.drawPath(path)
    pt.end()


def make_tr(cx, cy, scale=SCALE):
    tr = QTransform()
    tr.translate(W / 2, H / 2)
    tr.scale(scale, -scale)
    tr.translate(-cx, -cy)
    return tr


print("=" * 74)
print("实验：超级 path 的绘制成本（屏幕内 vs 屏幕外子路径）")
print("=" * 74)

for n in (5_000, 20_000, 50_000, 100_000):
    # 场景1：全部在视野内（密集，覆盖全屏）
    p_in = make_path(n, 8000, seed=2)
    tr_in = make_tr(4000, 4000)
    t_in = bench(f"{n:>7} 子路径 全部在视野内 (密集)", lambda: draw_path(p_in, tr_in))

    # 场景2：全部在屏幕外远处（QPainter 需遍历但无像素输出）
    p_out = make_path(n, 8000, seed=3)
    tr_out = make_tr(1_000_000, 1_000_000)   # 看向远处空白
    t_out = bench(f"{n:>7} 子路径 全部在屏幕外", lambda: draw_path(p_out, tr_out))

    # 场景3：分散在巨大图纸中，仅 1% 在视野内（最接近真实 CAD）
    p_spread = make_path(n, TOTAL, seed=4)
    tr_spread = make_tr(TOTAL / 2, TOTAL / 2)
    t_spread = bench(f"{n:>7} 子路径 散布全图 (仅少量可见)", lambda: draw_path(p_spread, tr_spread))
    print()

print("=" * 74)
print("对照：一次 drawPath vs 逐路径 drawPath（同样几何）")
print("=" * 74)
n = 20_000
paths = []
rng = np.random.default_rng(9)
for i in range(n):
    x, y = rng.uniform(0, 8000, 2)
    paths.append(QPainterPath())
    paths[-1].addPolygon(QPolygonF([QPointF(x, y), QPointF(x + 60, y),
                                    QPointF(x + 60, y + 60)]))


def draw_many():
    im = QImage(W, H, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    pt = QPainter(im)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pt.setTransform(make_tr(4000, 4000))
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pt.setPen(pen)
    for p in paths:
        pt.drawPath(p)
    pt.end()


merged = QPainterPath()
for p in paths:
    merged.addPath(p)


def draw_merged():
    draw_path(merged, make_tr(4000, 4000))


bench(f"{n} 条 逐条 drawPath", draw_many)
bench(f"{n} 条 合并后 单次 drawPath", draw_merged)
