"""验收：快速路径对「真实图纸常见实体」的覆盖率。

═══ 为什么需要这个测试 ═══
M0 的样本只有 LINE/CIRCLE/ARC/LWPOLYLINE/TEXT，这不能代表甲方给的图纸。
真实图纸里 HATCH / DIMENSION / INSERT（块）/ SPLINE / ELLIPSE / POLYLINE
占比很高，而快速路径对这些类型 `fallback=True` —— 渲染时直接跳过，
画面上就是空白。这不是"缺少高级功能"，是正确性缺陷。

═══ 判据 ═══
    G1 目标：覆盖率 ≥ 99%，渲染与 ezdxf 路径 MAE = 0
    G1 现状：覆盖率 80.5%，丢 18.9% 可见像素   ← 本测试的当前基线

每次补齐实体类型后重跑本测试，覆盖率上升即进度。
"""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app import config
from app.io.dxf_codec import save_document
from app.kernel.document import Document
from app.render.camera import Camera
from app.render.pipeline import RenderPipeline, _fast_kinds

OUT = Path(__file__).resolve().parent / "_out_audit_mixed.dxf"
VW, VH = 1400, 900
#: 快速路径已支持的类型（与 pipeline._FAST_KIND 保持一致）
SUPPORTED = {"LINE", "CIRCLE", "ARC", "POINT", "LWPOLYLINE",
             "TEXT", "MTEXT", "ATTRIB"}

print("=" * 78)
print("1. 构造一张「像真实图纸」的样本")
print("=" * 78)

doc = Document.new()
msp = doc.modelspace()

# 基础图元：200 组
for i in range(200):
    x = (i % 20) * 400.0
    y = (i // 20) * 400.0
    msp.add_line((x, y), (x + 350, y))
    msp.add_line((x, y), (x, y + 350))
    msp.add_circle((x + 175, y + 175), 120)
    msp.add_arc((x + 175, y + 175), 150, 30, 300)
    msp.add_lwpolyline([(x, y, 0), (x + 100, y, 0.4), (x + 100, y + 80, 0)],
                       format="xyb")
    msp.add_text("房间", dxfattribs={"height": 20, "insert": (x + 60, y + 60)})

# 块定义 + 60 个插入（块内 3 个图元 → 展开后 180 个）
blk = doc.doc.blocks.new("门")
blk.add_line((-30, 0), (30, 0))
blk.add_arc((0, 0), 30, 0, 90)
blk.add_line((0, 0), (0, 30))
for i in range(60):
    msp.add_blockref("门", ((i % 10) * 800.0, (i // 10) * 800.0))

# 40 个填充（建筑图里墙体/地坪全是 HATCH）
for i in range(40):
    x = (i % 8) * 1000.0
    y = (i // 8) * 1000.0
    hatch = msp.add_hatch(color=8)
    hatch.paths.add_polyline_path(
        [(x, y), (x + 900, y), (x + 900, y + 50), (x, y + 50)], is_closed=True)

# 30 个标注（施工图必备）
for i in range(30):
    x = (i % 6) * 1300.0
    y = (i // 6) * 1300.0
    dim = msp.add_linear_dim(base=(x, y + 200), p1=(x, y), p2=(x + 900, y))
    dim.render()

# 样条 / 椭圆 / 旧式多段线 / 实体填充
for i in range(20):
    x = i * 500.0
    msp.add_spline([(x, 0), (x + 100, 200), (x + 200, -100), (x + 300, 150)])
    msp.add_ellipse((x + 400, 800), major_axis=(150, 0), ratio=0.5)
    msp.add_polyline2d([(x, 1200), (x + 100, 1300), (x + 200, 1200)])
    msp.add_solid([(x, 1600), (x + 80, 1600), (x + 80, 1680), (x, 1680)])

doc.rebuild_index()
save_document(doc.doc, OUT)
n_total = sum(1 for _ in msp)
print(f"  {OUT.stat().st_size / 1e6:.2f} MB，模型空间实体 {n_total:,}")

print()
print("=" * 78)
print("2. 类型覆盖对比")
print("=" * 78)

d_slow = Document.open(OUT)
d_fast = Document.open_fast(OUT)
F = d_fast.fast
kinds = _fast_kinds(F.types)

slow_types = Counter()
expanded = 0
for h in d_slow.registry._handles:
    e = d_slow.doc.entitydb.get(h)
    if e is None:
        continue
    slow_types[e.dxftype()] += 1
    if e.dxftype() == "INSERT":
        try:
            expanded += len(list(e.virtual_entities()))
        except Exception:
            pass

print(f"{'类型':<14}{'实体数':>9}{'快速路径':>12}")
print("-" * 42)
for t in sorted(slow_types, key=lambda s: -slow_types[s]):
    mark = "支持" if t in SUPPORTED else "跳过"
    print(f"{t:<14}{slow_types[t]:>9}{mark:>12}")

n_fast_ok = int((kinds >= 0).sum())
n_skip = int((kinds < 0).sum())
cover = n_fast_ok / max(len(F), 1) * 100
print("-" * 42)
print(f"{'合计':<14}{len(F):>9}")
print(f"  可渲染 {n_fast_ok:,}   跳过 {n_skip:,}   覆盖率 {cover:.1f}%")
if expanded:
    print(f"  INSERT 展开后额外图元 {expanded:,}（全部看不见）")

print()
print("=" * 78)
print("3. 渲染对比")
print("=" * 78)
p_slow, p_fast = RenderPipeline(), RenderPipeline()
p_slow.ensure_built(d_slow)
p_fast.ensure_built(d_fast)
cam = Camera()
cam.fit(*d_slow.bounds(), VW, VH)


def render(pipe, doc):
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    for _ in range(12):
        pipe.render(p, doc, cam, VW, VH)
        if pipe.last_cold == 0 and pipe.last_drawn:
            break
    p.end()
    return np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        VH, im.bytesPerLine() // 4, 4)[:VH, :VW, :3].astype(np.int16)


a_s = render(p_slow, d_slow)
a_f = render(p_fast, d_fast)
ink_s = int((a_s.max(axis=2) > config.BG_COLOR[0] + 10).sum())
ink_f = int((a_f.max(axis=2) > config.BG_COLOR[0] + 10).sum())
lost = (ink_s - ink_f) / max(ink_s, 1) * 100
diff = np.abs(a_s - a_f)
big = int((diff > 16).sum())

print(f"  慢路径（完整）  非背景像素 {ink_s:,}")
print(f"  快路径（跳过）  非背景像素 {ink_f:,}")
print(f"  丢失内容        {lost:.1f}%")
print(f"  MAE {diff.mean():.4f}   >16 级像素 {big:,}")

print()
print("=" * 78)
print("4. G1 验收（当前为基线，补齐后应转绿）")
print("=" * 78)
checks = [
    (f"覆盖率 ≥ 99%", cover >= 99.0, f"{cover:.1f}%"),
    ("渲染 MAE < 0.5", float(diff.mean()) < 0.5, f"{diff.mean():.4f}"),
    ("无结构性差异（>16 级为 0）", big == 0, f"{big:,}"),
    ("丢失内容 < 1%", lost < 1.0, f"{lost:.1f}%"),
]
n_pass = 0
for name, ok, val in checks:
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name:<28} {val}")
    n_pass += ok

print()
if n_pass == len(checks):
    print("G1 已完成：所有真实图纸实体类型均已覆盖。")
else:
    print(f"G1 未完成（{n_pass}/{len(checks)} 项）："
          f"打开真实图纸会缺 {lost:.1f}% 的图形。")
    print("待补齐：HATCH / DIMENSION / INSERT / SPLINE / ELLIPSE / POLYLINE / SOLID")

OUT.unlink(missing_ok=True)
