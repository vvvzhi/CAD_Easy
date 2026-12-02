"""平移优化验证：后备缓冲 + 只重绘暴露条带（裁剪）。

原理：纯平移时几何不变，屏幕内容整体位移。
    blit 旧内容按偏移贴回（0.84ms），再用 setClipRect 限制只光栅化
    新暴露的 L 形条带（通常 1~3% 屏幕面积）。

关键待测：
    1. setClipRect 后，50k 圆的绘制成本是否降到与面积成比例
    2. 新建 QImage 缓冲的成本（每帧分配）
    3. 完整一帧（blit + 裁剪绘制 + 拷贝到屏幕）的总耗时
"""
import sys
import math
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (QColor, QGuiApplication, QImage, QPainter, QPainterPath,
                           QPen, QTransform)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

VW, VH = 1600, 900
BG = 30
FMT = QImage.Format.Format_ARGB32_Premultiplied


def bench(fn, reps=10):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    ts.sort()
    return ts[len(ts) // 2]


def build_scene(n, size_px, kind="circle", groups=125):
    cols = int(math.sqrt(n * VW / VH)) or 1
    rows = (n + cols - 1) // cols
    sp = min(VW / (cols + 1), VH / (rows + 1))
    ox = (VW - (cols - 1) * sp) / 2
    oy = (VH - (rows - 1) * sp) / 2
    pts = [(ox + (i % cols) * sp, oy + (i // cols) * sp) for i in range(n)]
    r = size_px / 2
    per = (n + groups - 1) // groups
    out = []
    for g in range(groups):
        sub = pts[g * per:(g + 1) * per]
        if not sub:
            continue
        p = QPainterPath()
        for cx, cy in sub:
            if kind == "circle":
                p.addEllipse(QPointF(cx, cy), r, r)
            else:
                p.moveTo(cx - r, cy)
                p.lineTo(cx + r, cy)
        out.append(p)
    return out


def draw_all(p, paths, aa=True):
    p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    pen = QPen(QColor(235, 235, 235))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    for path in paths:
        p.drawPath(path)


print("=" * 84)
print("1. 裁剪面积 → 绘制成本（50k 圆，2px）")
print("=" * 84)
paths = build_scene(50_000, 2.0, "circle")
buf = QImage(VW, VH, FMT)

full = None


def draw_clipped(frac):
    """frac: 暴露面积占比（模拟平移后的条带）。"""
    def f():
        buf.fill(QColor(BG, BG, BG))
        p = QPainter(buf)
        if frac < 1.0:
            # L 形条带：右侧竖条 + 底部横条
            w = max(int(VW * frac / 2), 1)
            h = max(int(VH * frac), 1)
            p.setClipRect(QRect(VW - w, 0, w, VH))
            p.setClipRect(QRect(0, VH - h, VW, h), Qt.ClipOperation.IntersectClip)
        draw_all(p, paths, True)
        p.end()
    return f


ref = None
for frac in (1.0, 0.10, 0.05, 0.02, 0.01):
    ms = bench(draw_clipped(frac))
    if frac == 1.0:
        ref = ms
    print(f"  暴露 {frac*100:>5.1f}% 面积   {ms:>8.2f} ms  "
          f"({ms/max(ref,0.01)*100:>5.1f}% 全量)")

print()
print("=" * 84)
print("2. 缓冲分配成本")
print("=" * 84)


def alloc():
    return QImage(VW, VH, FMT)


print(f"  新建 QImage 1600×900        {bench(alloc, 30):8.2f} ms")
print(f"  新建 + 填充背景             {bench(lambda: (lambda q: (q.fill(QColor(BG,BG,BG)), q)[1])(QImage(VW, VH, FMT)), 30):8.2f} ms")

print()
print("=" * 84)
print("3. 完整平移帧：blit + 裁剪绘制 + 拷贝到屏")
print("=" * 84)
old_buf = QImage(VW, VH, FMT)
p0 = QPainter(old_buf)
p0.fillRect(0, 0, VW, VH, QColor(BG, BG, BG))
draw_all(p0, paths, True)
p0.end()

screen = QImage(VW, VH, FMT)


def pan_frame(dx, dy, frac):
    """模拟一帧平移：复用旧缓冲 + 只画暴露区。"""
    def f():
        new_buf = QImage(VW, VH, FMT)
        pb = QPainter(new_buf)
        pb.drawImage(dx, dy, old_buf)
        # 暴露区：平移后新出现的 L 形
        if dx > 0:
            pb.setClipRect(QRect(0, 0, dx, VH))
        elif dx < 0:
            pb.setClipRect(QRect(VW + dx, 0, -dx, VH))
        if dy > 0:
            pb.setClipRect(QRect(0, 0, VW, dy), Qt.ClipOperation.IntersectClip)
        elif dy < 0:
            pb.setClipRect(QRect(0, VH + dy, VW, -dy), Qt.ClipOperation.IntersectClip)
        draw_all(pb, paths, True)
        pb.end()

        ps = QPainter(screen)
        ps.drawImage(0, 0, new_buf)
        ps.end()
    return f


for dx, dy in ((14, 9), (60, 40), (200, 120)):
    frac = (abs(dx) * VH + abs(dy) * VW) / (VW * VH)
    print(f"  平移 ({dx:>4},{dy:>4}) px  暴露 {frac*100:>5.2f}%   "
          f"{bench(pan_frame(dx, dy, frac), 10):>8.2f} ms")

print()
print("=" * 84)
print("4. 对照：每帧全量重绘")
print("=" * 84)


def full_frame():
    def f():
        q = QImage(VW, VH, FMT)
        q.fill(QColor(BG, BG, BG))
        p = QPainter(q)
        draw_all(p, paths, True)
        p.end()
        ps = QPainter(screen)
        ps.drawImage(0, 0, q)
        ps.end()
    return f


print(f"  全量重绘（50k 圆，AA）         {bench(full_frame(), 8):>8.2f} ms")

print()
print("=" * 84)
print("5. 直线场景（较便宜）对照")
print("=" * 84)
lpaths = build_scene(50_000, 2.0, "line")
p0 = QPainter(old_buf)
p0.fillRect(0, 0, VW, VH, QColor(BG, BG, BG))
draw_all(p0, lpaths, True)
p0.end()
paths_backup = paths
paths = lpaths
for dx, dy in ((14, 9), (60, 40)):
    frac = (abs(dx) * VH + abs(dy) * VW) / (VW * VH)
    print(f"  平移 ({dx:>3},{dy:>3})  暴露 {frac*100:>5.2f}%   "
          f"{bench(pan_frame(dx, dy, frac), 10):>8.2f} ms")
print(f"  全量重绘（50k 直线，AA）       {bench(full_frame(), 8):>8.2f} ms")
