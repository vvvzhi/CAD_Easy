"""小圆/小弧的绘制表达：贝塞尔 vs 低多边形，成本与保真度。

发现：绘制成本 ≈ 元素数 × 116ns（贝塞尔元素因需展平，实际更贵）。
    CIRCLE 原生 = 13 元素（4 个三次贝塞尔 + move）
    CIRCLE 8 段多边形 = 10 元素
    CIRCLE 4 段菱形 = 6 元素

若小圆在小尺寸下用多边形，能否把 50k 可见圆的 74.6ms 压到 18ms 内？
同时测「全部小圆合成单一 path 的连续折线」是否会更快。
"""
import sys
import math
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QPainter, QPainterPath,
                           QPen, QPolygonF, QTransform)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

VW, VH = 1600, 900
BG = 30


def bench(fn, reps=7):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return ts[len(ts) // 2]


def grid_pts(n):
    cols = int(math.sqrt(n * VW / VH)) or 1
    rows = (n + cols - 1) // cols
    sp = min(VW / (cols + 1), VH / (rows + 1))
    ox = (VW - (cols - 1) * sp) / 2
    oy = (VH - (rows - 1) * sp) / 2
    return [(ox + (i % cols) * sp, oy + (i // cols) * sp) for i in range(n)], sp


def make(kind, n, r, groups=125):
    pts, _ = grid_pts(n)
    per = (n + groups - 1) // groups
    out = []
    for g in range(groups):
        sub = pts[g * per:(g + 1) * per]
        if not sub:
            continue
        p = QPainterPath()
        for cx, cy in sub:
            if kind == "bezier":
                p.addEllipse(QPointF(cx, cy), r, r)
            elif kind.startswith("poly"):
                segs = int(kind[4:])
                p.moveTo(cx + r, cy)
                for i in range(1, segs):
                    a = 2 * math.pi * i / segs
                    p.lineTo(cx + r * math.cos(a), cy + r * math.sin(a))
                p.closeSubpath()
            elif kind == "diamond":
                p.moveTo(cx + r, cy)
                p.lineTo(cx, cy + r)
                p.lineTo(cx - r, cy)
                p.lineTo(cx, cy - r)
                p.closeSubpath()
        out.append(p)
    return out


im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)


def render(paths, aa):
    im.fill(QColor(BG, BG, BG))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    t0 = time.perf_counter()
    for path in paths:
        p.drawPath(path)
    ms = (time.perf_counter() - t0) * 1000
    p.end()
    return ms, im


def cov(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3]
    return a.max(axis=2).astype(np.int16) > BG + 25


N = 50_000
print("=" * 88)
print(f"1. {N:,} 个圆：表达方式 × 屏幕尺寸（AA 开）")
print("=" * 88)
print(f"  {'表达':>10} {'元素/个':>8} " + "".join(f"{f'{s}px':>10}" for s in (1, 2, 4, 8)))
for kind in ("bezier", "poly8", "poly6", "diamond"):
    row = []
    for size in (1.0, 2.0, 4.0, 8.0):
        paths = make(kind, N, size / 2)
        # 统计元素数
        el = paths[0].elementCount() / max(len(paths[0].toSubpathPolygons()), 1)
        ms, _ = render(paths, True)
        row.append(f"{ms:>10.1f}")
    el_total = sum(p.elementCount() for p in make(kind, 100, 1.0))
    print(f"  {kind:>10} {el_total/100:>8.1f} " + "".join(row))

print()
print("=" * 88)
print("2. 保真度：低多边形在多大屏幕尺寸下与贝塞尔不可分辨")
print("=" * 88)
n_ref = 4000
print(f"  {'尺寸':>6} {'bezier px':>10} " +
      "".join(f"{k:>12}" for k in ("poly8", "poly6", "diamond")))
for size in (1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0, 12.0):
    ref_paths = make("bezier", n_ref, size / 2, groups=40)
    _, im_ref = render(ref_paths, True)
    cr = cov(im_ref)
    row = []
    for kind in ("poly8", "poly6", "diamond"):
        ps = make(kind, n_ref, size / 2, groups=40)
        _, im_k = render(ps, True)
        ck = cov(im_k)
        iou = (cr & ck).sum() / max((cr | ck).sum(), 1)
        row.append(f"{iou:>12.3f}")
    print(f"  {size:>6.1f} {cr.sum():>10,} " + "".join(row))

print()
print("=" * 88)
print("3. 关键判据：poly8 在 2px 下的保真度与成本（相对 bezier）")
print("=" * 88)
for size in (1.5, 2.0, 3.0, 4.0, 6.0):
    b = make("bezier", N, size / 2)
    p8 = make("poly8", N, size / 2)
    ms_b, _ = render(b, True)
    ms_p, _ = render(p8, True)
    print(f"  尺寸 {size:>4.1f}px  bezier {ms_b:>7.2f} ms  poly8 {ms_p:>7.2f} ms  "
          f"{ms_b/max(ms_p,0.01):>4.2f}× 加速")

print()
print("=" * 88)
print("4. 圆弧（200°）同样对比")
print("=" * 88)
def make_arc(kind, n, r, groups=125):
    pts, _ = grid_pts(n)
    per = (n + groups - 1) // groups
    out = []
    for g in range(groups):
        sub = pts[g * per:(g + 1) * per]
        if not sub:
            continue
        p = QPainterPath()
        for cx, cy in sub:
            if kind == "bezier":
                p.arcMoveTo(cx - r, cy - r, 2 * r, 2 * r, 30)
                p.arcTo(cx - r, cy - r, 2 * r, 2 * r, 30, -200)
            else:
                segs = int(kind[4:])
                a0, a1 = math.radians(30), math.radians(230)
                p.moveTo(cx + r * math.cos(a0), cy + r * math.sin(a0))
                for i in range(1, segs + 1):
                    a = a0 + (a1 - a0) * i / segs
                    p.lineTo(cx + r * math.cos(a), cy + r * math.sin(a))
        out.append(p)
    return out


for size in (2.0, 4.0):
    b = make_arc("bezier", N, size / 2)
    p8 = make_arc("poly8", N, size / 2)
    ms_b, _ = render(b, True)
    ms_p, _ = render(p8, True)
    print(f"  尺寸 {size:>4.1f}px  bezier {ms_b:>7.2f} ms  poly8 {ms_p:>7.2f} ms  "
          f"{ms_b/max(ms_p,0.01):>4.2f}×")
