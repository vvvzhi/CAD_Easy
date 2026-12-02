"""决定性实验：原生曲线（arcTo/cubicTo）vs 多边形近似。

问题：几何只构建一次并缓存 → 多边形近似的段数无法随缩放提升，
     放大后圆弧会变成可见的多边形。用 Qt 原生曲线可做到分辨率无关。

测三件事：
  1. 放大到 2000 px/u 时，多边形近似需要多少段才不露棱角（内存代价）
  2. 同一几何，原生曲线 vs 高段数多边形，绘制耗时对比
  3. 原生曲线在不同缩放下的绘制耗时是否稳定
"""
import sys
import time
import math
import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QImage, QPainter, QPainterPath, QPen,
                           QGuiApplication)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

W, H = 1600, 900


def bench(label, fn, reps=5):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t0)
    ts.sort()
    print(f"  {label:<52} {ts[len(ts)//2]*1000:8.2f} ms")
    return ts[len(ts)//2]


def poly_circle(cx, cy, r, segs):
    p = QPainterPath()
    pts = [QPointF(cx + r * math.cos(2 * math.pi * i / segs),
                   cy + r * math.sin(2 * math.pi * i / segs)) for i in range(segs)]
    p.addPolygon(__import__("PySide6.QtGui", fromlist=["QPolygonF"]).QPolygonF(pts))
    p.closeSubpath()
    return p


def native_circle(cx, cy, r):
    p = QPainterPath()
    p.addEllipse(QPointF(cx, cy), r, r)
    return p


def arc_path_native(cx, cy, r, a0, a1):
    """原生圆弧：arcTo 需要 rect + 角度（度，逆时针，y 轴向上坐标系）。"""
    p = QPainterPath()
    rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)
    p.arcMoveTo(rect, a0)
    p.arcTo(rect, a0, a1 - a0)
    return p


def arc_path_poly(cx, cy, r, a0, a1, segs):
    from PySide6.QtGui import QPolygonF
    p = QPainterPath()
    pts = []
    for i in range(segs + 1):
        t = math.radians(a0 + (a1 - a0) * i / segs)
        pts.append(QPointF(cx + r * math.cos(t), cy + r * math.sin(t)))
    p.addPolygon(QPolygonF(pts))
    return p


def draw(path, scale, aa=True):
    im = QImage(W, H, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    pt = QPainter(im)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    from PySide6.QtGui import QTransform
    tr = QTransform()
    tr.translate(W / 2, H / 2)
    tr.scale(scale, -scale)
    pt.setTransform(tr)
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pt.setPen(pen)
    pt.setBrush(Qt.BrushStyle.NoBrush)
    pt.drawPath(path)
    pt.end()


print("=" * 78)
print("1. 多边形近似圆：在不同缩放下露棱角所需段数")
print("=" * 78)
print("  弦高 = r(1-cos(pi/segs))，要求 ≤ 0.35px → segs ≥ pi / acos(1 - 0.35/(r*scale))")
for scale in (1.0, 10.0, 100.0, 1000.0, 2000.0):
    r_world = 50.0
    r_px = r_world * scale
    tol = 0.35
    if r_px > tol:
        need = math.ceil(math.pi / math.acos(max(-1.0, 1.0 - tol / r_px)))
    else:
        need = 8
    capped = min(need, 256)
    print(f"  缩放 {scale:>7.0f} px/u  半径 {r_world} → {r_px:>9.0f} px  "
          f"需要 {need:>6} 段  按 MAX 256 截断后弦高 "
          f"{r_px*(1-math.cos(math.pi/capped)):.3f}px"
          f"{'  ← 露棱角' if capped < need else ''}")

print()
print("=" * 78)
print("2. 同一批几何：原生曲线 vs 多边形（2000 个圆，半径 50，散布视野内）")
print("=" * 78)
rng = np.random.default_rng(3)
N = 2000
centers = [(rng.uniform(0, 3000), rng.uniform(0, 2000)) for _ in range(N)]

for segs in (32, 64, 128, 256):
    p = QPainterPath()
    for cx, cy in centers:
        p.addPath(poly_circle(cx, cy, 50, segs))
    for scale in (0.2, 1.0, 8.0):
        bench(f"多边形 {segs:>3} 段  缩放 {scale:>4}  ({p.elementCount()} 元素)",
              lambda p=p, s=scale: draw(p, s))

p_nat = QPainterPath()
for cx, cy in centers:
    p_nat.addPath(native_circle(cx, cy, 50))
for scale in (0.2, 1.0, 8.0):
    bench(f"原生曲线      缩放 {scale:>4}  ({p_nat.elementCount()} 元素)",
          lambda s=scale: draw(p_nat, s))

print()
print("=" * 78)
print("3. 内存/元素数对比（2000 个圆）")
print("=" * 78)
for segs in (32, 64, 128, 256):
    p = QPainterPath()
    for cx, cy in centers:
        p.addPath(poly_circle(cx, cy, 50, segs))
    print(f"  多边形 {segs:>3} 段: {p.elementCount():>8} 元素  "
          f"≈ {p.elementCount()*16/1e6:.2f} MB")
print(f"  原生曲线    : {p_nat.elementCount():>8} 元素  "
      f"≈ {p_nat.elementCount()*16/1e6:.2f} MB")

print()
print("=" * 78)
print("4. 挑战场景：200k 实体，大量小圆分散，缩小时")
print("=" * 78)
for total in (100_000, 200_000):
    rng2 = np.random.default_rng(7)
    cs = [(rng2.uniform(0, 50_000), rng2.uniform(0, 50_000)) for _ in range(total)]
    pp = QPainterPath()
    for cx, cy in cs:
        pp.addPath(native_circle(cx, cy, 30))
    # 缩小时全部 200k 都在视野内，逐个 addEllipse 后单次 drawPath
    for scale in (0.02, 0.05, 1.0):
        bench(f"{total:>7} 原生圆  缩放 {scale:>5} ({pp.elementCount()} 元素)",
              lambda s=scale: draw(pp, s), reps=3)

print()
print("=" * 78)
print("5. 高缩放下原生圆弧的视觉正确性（元素数恒定 = 分辨率无关）")
print("=" * 78)
p_arc = arc_path_native(0, 0, 100, 30, 120)
print(f"  原生圆弧 30°–120°: {p_arc.elementCount()} 元素  bounds={p_arc.boundingRect()}")
p_arc_poly = arc_path_poly(0, 0, 100, 30, 120, 64)
print(f"  多边形 64 段      : {p_arc_poly.elementCount()} 元素  "
      f"bounds={p_arc_poly.boundingRect()}")
