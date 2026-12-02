"""点降级阈值 T（屏幕像素）的视觉保真度测定。

对同一批实体，在「实体屏幕尺寸 = p 像素」的视图下渲染两版：
    A: 全部描边路径
    B: 全部降级为中心点
比较像素覆盖率与结构差异，找出 p 的临界值。

这是「点降级」能否作为通用 LOD 手段的唯一判据：
    p >= T 必须描边（否则图纸看起来变成散点）
    p <  T 可以画点（人眼分辨不出形状）
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QPainter, QPainterPath,
                           QPen, QPolygonF, QTransform)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

VW, VH = 1200, 700
BG = 30


def scene(n_side=26, spacing=3.2, kind="circle", r=1.0):
    """规则网格场景，实体世界尺寸 = 2r。"""
    out = []
    for iy in range(n_side):
        for ix in range(n_side):
            out.append((ix * spacing, iy * spacing))
    return out, 2 * r


def build_path(cx, cy, r, kind):
    p = QPainterPath()
    if kind == "circle":
        p.addEllipse(QPointF(cx, cy), r, r)
    elif kind == "square":
        p.addRect(cx - r, cy - r, 2 * r, 2 * r)
    else:  # 三角形
        p.moveTo(cx - r, cy - r)
        p.lineTo(cx + r, cy - r)
        p.lineTo(cx, cy + r)
        p.closeSubpath()
    return p


def render(centers, world_size, kind, px_size, mode, aa=True):
    """px_size: 实体的屏幕像素尺寸。"""
    scale = px_size / world_size
    w = max(VW / max(c[0] for c in centers) if centers else 1, 1)
    tr = QTransform()
    tr.translate(VW / 2, VH / 2)
    tr.scale(scale, -scale)
    tr.translate(-max(c[0] for c in centers) / 2, -max(c[1] for c in centers) / 2)

    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(BG, BG, BG))
    p = QPainter(im)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    p.setTransform(tr)
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    t0 = time.perf_counter()
    if mode == "path":
        merged = QPainterPath()
        r = world_size / 2
        for cx, cy in centers:
            merged.addPath(build_path(cx, cy, r, kind))
        p.drawPath(merged)
    else:
        poly = QPolygonF([QPointF(cx, cy) for cx, cy in centers])
        p.drawPoints(poly)
    ms = (time.perf_counter() - t0) * 1000
    p.end()
    return im, ms


def coverage(im):
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3]
    return a.max(axis=2).astype(np.int16) > BG + 25


def compare(im_a, im_b):
    ca, cb = coverage(im_a), coverage(im_b)
    na, nb = int(ca.sum()), int(cb.sum())
    both = int((ca & cb).sum())
    union = int((ca | cb).sum())
    iou = both / max(union, 1)
    # 覆盖率比：点版本 vs 路径版本
    ratio = nb / max(na, 1)
    return na, nb, iou, ratio


def structural(im):
    """结构度：覆盖像素的连通性代理（每行覆盖像素的方差之和）。

    散点图每行只有孤立点，线条图每行有连续段 → 结构度更高。
    """
    c = coverage(im)
    runs = []
    for row in c:
        if row.any():
            # 相邻覆盖像素构成游程
            d = np.diff(np.concatenate(([0], row.view(np.int8), [0])))
            runs.append(int((d == 1).sum()))
    return float(np.mean(runs)) if runs else 0.0


print("=" * 80)
print("点降级阈值测定：实体屏幕尺寸 p (px) × 图元类型")
print("=" * 80)
print("  IoU      = 点版本与路径版本的覆盖像素交并比（1.0 = 完全一致）")
print("  覆盖率比 = 点像素数 / 路径像素数（1.0 = 明暗一致）")
print("  结构度   = 每行平均连续段数（散点≈N，线条≈1）")
print()

for kind in ("circle", "square", "triangle"):
    centers, wsize = scene(n_side=26, spacing=3.2, kind=kind)
    print(f"  ── {kind} ({len(centers)} 个) ──")
    print(f"    {'p(px)':>7} {'路径ms':>8} {'点ms':>7} {'IoU':>7} {'覆盖比':>8} "
          f"{'结构比':>8}  判定")
    for p in (0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0):
        im_a, ms_a = render(centers, wsize, kind, p, "path")
        im_b, ms_b = render(centers, wsize, kind, p, "points")
        na, nb, iou, ratio = compare(im_a, im_b)
        sa, sb = structural(im_a), structural(im_b)
        sr = sb / max(sa, 1e-6)
        # 判定：覆盖与结构都接近才算「不可分辨」
        if iou > 0.75 and 0.8 < ratio < 1.25 and sr > 0.8:
            verdict = "不可分辨 ✓"
        elif iou > 0.5 and 0.6 < ratio < 1.6:
            verdict = "轻微差异"
        else:
            verdict = "明显 ✗"
        print(f"    {p:>7.1f} {ms_a:>8.2f} {ms_b:>7.2f} {iou:>7.3f} {ratio:>8.3f} "
              f"{sr:>8.2f}  {verdict}")
    print()

print("=" * 80)
print("结论取向：找 IoU 仍 > 0.75 且结构比 > 0.8 的最大 p")
print("=" * 80)
for kind in ("circle", "square", "triangle"):
    centers, wsize = scene(kind=kind)
    best = None
    for p in (0.5, 0.8, 1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0):
        im_a, _ = render(centers, wsize, kind, p, "path")
        im_b, _ = render(centers, wsize, kind, p, "points")
        na, nb, iou, ratio = compare(im_a, im_b)
        sr = structural(im_b) / max(structural(im_a), 1e-6)
        if iou > 0.75 and 0.8 < ratio < 1.25 and sr > 0.8:
            best = p
    print(f"  {kind:<10} 安全降级上限 p = {best} px")
