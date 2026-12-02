"""密集场景下的点降级判据 + 抗锯齿策略。

之前的阈值探针用的是稀疏网格（间距 3.2px、实体 1px），点看起来是孤立散点。
真实 CAD 图纸里实体常常彼此紧邻，此时点降级保留的是「密度」而不是「散点」。

本探针：
  1. 稀疏 vs 密集两种布局，在 p = 0.5~3px 下比较 点/路径 的像素差异
  2. 抗锯齿开/关对路径绘制的影响（以及关掉后的视觉差）
  3. 缓存的几何（构建期构造，绘制期只计 draw 调用）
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

VW, VH = 1200, 700
BG = 30


def scene(n, spacing_px, r_px, groups=6):
    """在 VW×VH 内布置 n 个圆，返回世界坐标（直接用像素单位当世界单位）。"""
    out = []
    cols = int(math.sqrt(n * VW / VH))
    rows = (n + cols - 1) // cols
    # 网格铺满视口，间距由 spacing_px 控制
    x0 = (VW - (cols - 1) * spacing_px) / 2
    y0 = (VH - (rows - 1) * spacing_px) / 2
    for i in range(n):
        cx = x0 + (i % cols) * spacing_px
        cy = y0 + (i // cols) * spacing_px
        out.append((cx, cy))
    return out


def build_paths(centers, r_px, groups):
    """把实体分成 groups 组，每组一个 path（模拟瓦片）。"""
    per = (len(centers) + groups - 1) // groups
    out = []
    for g in range(groups):
        p = QPainterPath()
        for cx, cy in centers[g * per:(g + 1) * per]:
            p.addEllipse(QPointF(cx, cy), r_px, r_px)
        if not p.isEmpty():
            out.append(p)
    return out


def build_points(centers, groups):
    per = (len(centers) + groups - 1) // groups
    out = []
    for g in range(groups):
        sub = centers[g * per:(g + 1) * per]
        if sub:
            out.append(QPolygonF([QPointF(cx, cy) for cx, cy in sub]))
    return out


def render(paths=None, pts=None, aa=True):
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(BG, BG, BG))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    p.setTransform(QTransform())      # 世界 = 像素，简化
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    t0 = time.perf_counter()
    if paths:
        for path in paths:
            p.drawPath(path)
    if pts:
        for poly in pts:
            p.drawPoints(poly)
    ms = (time.perf_counter() - t0) * 1000
    p.end()
    return im, ms


def cov(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3]
    return a.max(axis=2).astype(np.int16) > BG + 25


def cmp(a, b):
    ca, cb = cov(a), cov(b)
    iou = (ca & cb).sum() / max((ca | cb).sum(), 1)
    return int(ca.sum()), int(cb.sum()), iou


N = 60_000
print("=" * 82)
print(f"1. 布局密度对点降级保真度的影响（{N:,} 个圆，分 40 组）")
print("=" * 82)
for label, spacing in (("稀疏 4.0px", 4.0), ("中密 2.4px", 2.4), ("密集 1.6px", 1.6)):
    print(f"\n  ── {label} ──")
    centers = scene(N, spacing, 1.0)
    print(f"     {'p(px)':>6} {'路径ms':>8} {'点ms':>7} {'路径px':>9} {'点px':>8} "
          f"{'IoU':>7}  亮度比")
    for p in (0.5, 0.8, 1.0, 1.5, 2.0, 3.0):
        r = p / 2.0
        paths = build_paths(centers, r, 40)
        pts = build_points(centers, 40)
        im_a, ms_a = render(paths=paths, aa=True)
        im_b, ms_b = render(pts=pts, aa=True)
        na, nb, iou = cmp(im_a, im_b)
        print(f"     {p:>6.1f} {ms_a:>8.2f} {ms_b:>7.2f} {na:>9,} {nb:>8,} "
              f"{iou:>7.3f}  {nb/max(na,1):>6.2f}")

print()
print("=" * 82)
print("2. 抗锯齿开/关（路径绘制，密集 2.4px）")
print("=" * 82)
centers = scene(N, 2.4, 1.0)
for p in (1.0, 2.0, 4.0):
    paths = build_paths(centers, p / 2, 40)
    im_on, ms_on = render(paths=paths, aa=True)
    im_off, ms_off = render(paths=paths, aa=False)
    na, nb, iou = cmp(im_on, im_off)
    print(f"  p={p:>4.1f}  AA开 {ms_on:>7.2f} ms   AA关 {ms_off:>7.2f} ms  "
          f"({ms_on/max(ms_off,0.01):>4.1f}× 加速)  IoU {iou:.3f}")

print()
print("=" * 82)
print("3. 抗锯齿关闭后的观感：平均亮度变化")
print("=" * 82)
for p in (1.0, 2.0, 4.0):
    paths = build_paths(centers, p / 2, 40)
    im_on, _ = render(paths=paths, aa=True)
    im_off, _ = render(paths=paths, aa=False)
    a = np.frombuffer(im_on.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3]
    b = np.frombuffer(im_off.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3]
    print(f"  p={p:>4.1f}  AA开均亮 {a.mean():>6.2f}  AA关均亮 {b.mean():>6.2f}  "
          f"差 {abs(a.mean()-b.mean()):.2f}")

print()
print("=" * 82)
print("4. 缩小时的真实帧成本曲线（200k 圆，缓存几何）")
print("=" * 82)
M = 200_000
centers_big = scene(M, 1.8, 1.0)
for p in (0.4, 0.7, 1.0, 1.5, 2.0, 3.0, 6.0):
    paths = build_paths(centers_big, p / 2, 125)
    pts = build_points(centers_big, 125)
    _, ms_path_aa = render(paths=paths, aa=True)
    _, ms_path_no = render(paths=paths, aa=False)
    _, ms_pt = render(pts=pts, aa=True)
    print(f"  p={p:>4.1f}px  路径AA {ms_path_aa:>7.2f}  路径noAA {ms_path_no:>7.2f}  "
          f"点 {ms_pt:>6.2f}   达标(≤18ms): "
          f"{'路径AA' if ms_path_aa <= 18 else '—':<8}"
          f"{'路径noAA' if ms_path_no <= 18 else '—':<10}"
          f"{'点' if ms_pt <= 18 else '—'}")
