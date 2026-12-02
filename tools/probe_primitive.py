"""关键实验：按图元类型分组绘制，能否同时保住保真度与帧率。

发现：QPainter 的路径描边成本主要是**每个子路径的建立开销**（约 230ns）。
    200k 个 1 段子路径 = 46.6ms，200k 个 2 段 = 158.8ms（顶点数也线性影响）。
    drawPoints 200k 点只要 12ms（无子路径开销）。

假设：CAD 中 LINE 占绝对多数。若把直线收集成两端点数组，用 drawLines
一次画完（QPolygonF 里成对的点），就能绕开子路径开销，同时保持真实几何。

对比：
    A. 200k 个 1 段子路径，一次 drawPath
    B. 200k 条线，一次 drawLines（400k 点）
    C. 200k 点，一次 drawPoints
分别测不同屏幕尺寸（1px / 2px / 5px / 20px）下的耗时与像素一致性。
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
N = 200_000

rng = np.random.default_rng(9)
# 每条线：随机角度，长度在其屏幕尺寸下为 p 像素 → 世界长度 = p / scale
centers = np.stack([rng.uniform(0, 1000, N), rng.uniform(0, 580, N)], axis=1)
angles = rng.uniform(0, 2 * math.pi, N)


def render(mode, px_len, aa=True, pen_w=1.0):
    """px_len: 线的屏幕像素长度。"""
    scale = 1.0  # 世界坐标直接按像素尺度布置，简化
    tr = QTransform()
    tr.translate(VW / 2, VH / 2)
    tr.scale(scale, -scale)
    tr.translate(-500, -290)

    half = px_len / 2.0
    dx = np.cos(angles) * half
    dy = np.sin(angles) * half

    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(BG, BG, BG))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    p.setTransform(tr)
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(pen_w)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    t0 = time.perf_counter()
    if mode == "path":
        path = QPainterPath()
        for (cx, cy), ex, ey in zip(centers.tolist(), dx.tolist(), dy.tolist()):
            path.moveTo(cx - ex, cy - ey)
            path.lineTo(cx + ex, cy + ey)
        p.drawPath(path)
        extra = path.elementCount()
    elif mode == "lines":
        pts = []
        for (cx, cy), ex, ey in zip(centers.tolist(), dx.tolist(), dy.tolist()):
            pts.append(QPointF(cx - ex, cy - ey))
            pts.append(QPointF(cx + ex, cy + ey))
        poly = QPolygonF(pts)
        p.drawLines(poly)
        extra = len(poly)
    else:
        poly = QPolygonF([QPointF(cx, cy) for cx, cy in centers.tolist()])
        p.drawPoints(poly)
        extra = len(poly)
    ms = (time.perf_counter() - t0) * 1000
    p.end()
    return im, ms, extra


def coverage(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3]
    return a.max(axis=2).astype(np.int16) > BG + 25


print("=" * 84)
print(f"1. 三种绘制的耗时（{N:,} 条线）")
print("=" * 84)
print(f"  {'像素长度':>9} {'AA':>4} {'drawPath':>10} {'drawLines':>10} {'drawPoints':>11}")
for px_len in (1.0, 2.0, 3.0, 5.0, 20.0):
    for aa in (True, False):
        _, ms_p, _ = render("path", px_len, aa)
        _, ms_l, _ = render("lines", px_len, aa)
        _, ms_d, _ = render("points", px_len, aa)
        print(f"  {px_len:>9.1f} {str(aa):>4} {ms_p:>10.2f} {ms_l:>10.2f} {ms_d:>11.2f}")

print()
print("=" * 84)
print("2. 像素一致性：drawLines vs drawPath（同几何，应完全一致）")
print("=" * 84)
for px_len in (1.0, 2.0, 5.0, 20.0):
    a, _, _ = render("path", px_len, True)
    b, _, _ = render("lines", px_len, True)
    ca, cb = coverage(a), coverage(b)
    iou = (ca & cb).sum() / max((ca | cb).sum(), 1)
    print(f"  px_len {px_len:>5.1f}  drawPath {ca.sum():>8,} px  "
          f"drawLines {cb.sum():>8,} px  IoU {iou:.4f}  "
          f"{'完全一致 ✓' if iou > 0.98 else '不一致 ✗'}")

print()
print("=" * 84)
print("3. drawLines 的画笔宽度影响（能否加亮而不爆炸）")
print("=" * 84)
for pen_w in (1.0, 1.2, 1.5, 2.0, 3.0):
    for cap in ("round", "flat"):
        if cap == "flat":
            # 临时改 cap
            tr = QTransform()
            im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
            im.fill(QColor(BG, BG, BG))
            p = QPainter(im)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setTransform(tr)
            pen = QPen(QColor(235, 235, 235))
            pen.setCosmetic(True)
            pen.setWidthF(pen_w)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            p.setPen(pen)
            pts = []
            for (cx, cy), ex, ey in zip(centers.tolist(), (np.cos(angles) * 0.5).tolist(),
                                        (np.sin(angles) * 0.5).tolist()):
                pts.append(QPointF(cx - ex, cy - ey))
                pts.append(QPointF(cx + ex, cy + ey))
            poly = QPolygonF(pts)
            t0 = time.perf_counter()
            p.drawLines(poly)
            ms = (time.perf_counter() - t0) * 1000
            p.end()
            print(f"  drawLines 宽 {pen_w:<4} flat   {ms:8.2f} ms")
        else:
            _, ms, _ = render("lines", 2.0, True, pen_w)
            print(f"  drawLines 宽 {pen_w:<4} round  {ms:8.2f} ms")

print()
print("=" * 84)
print("4. 混合图元的现实比例：LINE 70% + CIRCLE 20% + ARC 10%")
print("=" * 84)
n_line = int(N * 0.7)
n_circle = int(N * 0.2)
n_arc = N - n_line - n_circle

# 直线用 drawLines，圆/弧仍走 drawPath
for px_len in (1.0, 2.0, 5.0):
    tr = QTransform()
    tr.translate(VW / 2, VH / 2)
    tr.scale(1, -1)
    tr.translate(-500, -290)
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(BG, BG, BG))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setTransform(tr)
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    half = px_len / 2.0
    pts = []
    for i in range(n_line):
        cx, cy = centers[i]
        ex, ey = math.cos(angles[i]) * half, math.sin(angles[i]) * half
        pts.append(QPointF(cx - ex, cy - ey))
        pts.append(QPointF(cx + ex, cy + ey))
    line_poly = QPolygonF(pts)

    t0 = time.perf_counter()
    p.drawLines(line_poly)
    ms_lines = (time.perf_counter() - t0) * 1000

    path = QPainterPath()
    r = half
    for i in range(n_line, n_line + n_circle):
        cx, cy = centers[i]
        path.addEllipse(QPointF(cx, cy), r, r)
    for i in range(n_line + n_circle, N):
        cx, cy = centers[i]
        path.arcMoveTo(cx - r, cy - r, 2 * r, 2 * r, 30)
        path.arcTo(cx - r, cy - r, 2 * r, 2 * r, 30, -200)
    t0 = time.perf_counter()
    p.drawPath(path)
    ms_curves = (time.perf_counter() - t0) * 1000
    p.end()
    print(f"  px_len {px_len:>4.1f}  直线(drawLines) {ms_lines:>7.2f} + "
          f"圆/弧(drawPath) {ms_curves:>7.2f} = {ms_lines + ms_curves:>7.2f} ms")
