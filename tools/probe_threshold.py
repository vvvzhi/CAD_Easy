"""确定「多小就当点画」的阈值：成本 vs 像素保真度。

对每个阈值，渲染两版（全路径 vs 阈值降级点），比较：
    - 绘制耗时
    - 与全路径版本的像素差异（覆盖率差、平均色差）
用一个较密的小实体图纸，放大到不同缩放测试。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app.kernel.document import Document
from app.render.camera import Camera
from app.render.painter_backend import PainterBackend
from app.render.pipeline import RenderPipeline

VW, VH = 1600, 900


def make_doc(n):
    d = Document.new()
    m = d.modelspace()
    per_row, spacing = 120, 40.0
    for i in range(n):
        x = (i % per_row) * spacing
        y = (i // per_row) * spacing
        k = i % 4
        if k == 0:
            m.add_line((x, y), (x + 30, y + 30))
        elif k == 1:
            m.add_circle((x + 15, y + 15), 12)
        elif k == 2:
            m.add_lwpolyline([(x, y, 0), (x + 25, y, 0.3), (x + 25, y + 25, 0)],
                             format="xyb")
        else:
            m.add_arc((x + 15, y + 15), 12, 30, 220)
    return d


N = 40_000
doc = make_doc(N)
doc.rebuild_index()
pipe = RenderPipeline()
pipe.ensure_built(doc)
print(f"{N:,} 实体  {len(pipe.grid)} 瓦片  边长 {pipe.grid.tile_size:.4g}")
print(f"梯子 {tuple(round(v, 2) for v in pipe.grid.ladder)}")
aabb = doc.registry.aabb
ext = np.hypot(aabb[:, 2] - aabb[:, 0], aabb[:, 3] - aabb[:, 1])
bidx = np.searchsorted(np.array(pipe.grid.ladder[1:]), ext, side="right")
print(f"桶分布 {np.bincount(bidx, minlength=4).tolist()}  "
      f"尺寸 {ext.min():.1f}~{ext.max():.1f}")


def frame(level_override=None, aa=True):
    """渲染一帧；level_override 强制级别。"""
    keys = pipe.grid.visible_keys(cam.visible_rect(VW, VH))
    lvl = level_override if level_override is not None else pipe.last_level
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    p = QPainter(im)
    backend = PainterBackend()
    backend.attach(p, cam, VW, VH)
    backend.set_antialias(aa)
    from app.render.backend import BatchKind, DrawBatch
    n = 0
    t = time.perf_counter()
    for key in keys:
        tile = pipe.grid.tiles.get(key)
        if tile is None:
            continue
        for style, path in tile.merged_for(lvl).items():
            rgb, w, pat = pipe._resolve_style(doc, style)
            backend.submit(DrawBatch(kind=BatchKind.POLYLINE, path=path, color=rgb,
                                     width_px=w, pattern_px=pat))
            n += 1
        for b in range(lvl):
            for style, poly in tile.points[b].items():
                rgb, w, pat = pipe._resolve_style(doc, style)
                backend.submit(DrawBatch(kind=BatchKind.MARKER, points=poly,
                                         color=rgb, width_px=1.0))
                n += 1
    ms = (time.perf_counter() - t) * 1000
    backend.detach()
    p.end()
    return im, ms, n


def diff(im_a, im_b):
    """两版图像的差异：非背景像素覆盖率差 + 平均通道差。"""
    a = np.frombuffer(im_a.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3].astype(np.int16)
    b = np.frombuffer(im_b.constBits(), dtype=np.uint8).reshape(VH, VW, 4)[:, :, :3].astype(np.int16)
    bg = 30
    cov_a = (a.max(axis=2) > bg + 25)
    cov_b = (b.max(axis=2) > bg + 25)
    only_a = int((cov_a & ~cov_b).sum())
    only_b = int((cov_b & ~cov_a).sum())
    mean = float(np.abs(a - b).mean())
    return cov_a.sum(), cov_b.sum(), only_a, only_b, mean


print()
print("=" * 78)
print("各缩放 × 各级别：耗时 与 相对全路径(level=0) 的视觉差异")
print("=" * 78)
base = Camera()
base.fit(*doc.bounds(), VW, VH)

for mult in (1.0, 2.0, 4.0, 8.0):
    cam = Camera(cx=base.cx, cy=base.cy, scale=base.scale * mult)
    px_per_ent = float(np.median(ext)) * cam.scale
    ref, ref_ms, _ = frame(0, aa=True)
    cov_ref = diff(ref, ref)[0]
    print(f"\n  ── scale ×{mult:<5} ({cam.scale:.4f} px/u，中位实体 {px_per_ent:.1f}px) ──")
    print(f"    {'级别':>4} {'耗时ms':>8} {'覆盖px':>9} {'漏px':>8} {'多px':>8} "
          f"{'色差':>7}  判定")
    for lvl in range(4):
        im, ms, n = frame(lvl, aa=True)
        c, _, only_a, only_b, mean = diff(ref, im)
        # 判定：漏掉/多出的像素占参考覆盖的比例
        loss = (only_a + only_b) / max(cov_ref, 1) * 100
        verdict = ("不可分辨" if loss < 2 else
                   "轻微" if loss < 6 else
                   "可见" if loss < 15 else "明显")
        print(f"    {lvl:>4} {ms:>8.2f} {c:>9,} {only_a:>8,} {only_b:>8,} "
              f"{mean:>7.3f}  {loss:>5.1f}% {verdict}")

print()
print("=" * 78)
print("对应关系：级别 = 第一个 ladder[b] >= 1px*阈值 的桶")
print("=" * 78)
print(f"  {'缩放':>9} {'1px单位':>9} {'2px':>9} {'3px':>9} {'4px':>9}  → 各级别")
for mult in (1.0, 2.0, 4.0, 8.0):
    cam = Camera(cx=base.cx, cy=base.cy, scale=base.scale * mult)
    row = []
    for thresh in (1.0, 2.0, 3.0, 4.0):
        lvl = pipe._level_at(thresh / cam.scale) if hasattr(pipe, "_level_at") else int(
            np.searchsorted(np.array(pipe.grid.ladder), thresh / cam.scale, side="left"))
        row.append(lvl)
    print(f"  {cam.scale:>9.4f} {1/cam.scale:>9.1f} {2/cam.scale:>9.1f} "
          f"{3/cam.scale:>9.1f} {4/cam.scale:>9.1f}  → {row}")
