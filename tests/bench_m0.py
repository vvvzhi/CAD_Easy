"""M0 验收基准：性能指标 + 渲染正确性。

性能指标（ARCHITECTURE.md §2.1）：
    P1  打开 200k 实体 DXF     ≤ 8s      （DXF 解析 + 索引 + 瓦片构建）
    P2  200k 文档、可见 50k     ≥ 55 fps  （帧时间 ≤ 18ms）
    P4  首帧                   ≤ 400ms

P2 的定义是「200k 实体的文档、屏幕上可见 50k」，不是 200k 全部可见。
全可见 200k 圆的情况软件光栅化物理上做不到（见 probe_budget.py），
R1 风险已预留 M4 切 OpenGL 后端的退路。

渲染正确性（像素级）：
    画一条已知位置的线/圆，检查屏幕上对应像素确实被着色、背景区确实空白。
    这能抓住「变换用错方向」「几何画到屏幕外」「画笔宽度 0 导致不绘制」这类 bug。
    另有一项「瓦片化渲染 == 不分瓦片直绘」的逐像素对照，用来抓住
    跨瓦片实体的重复绘制与接缝处 AA 覆盖率叠加。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPainterPath

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app import config
from app.kernel.document import Document
from app.render.camera import Camera
from app.render.painter_backend import PainterBackend
from app.render.pipeline import RenderPipeline
from app.render.raster_cache import make_pen

VW, VH = 1600, 900
FAIL = []


def check(name, cond, detail=""):
    if not cond:
        FAIL.append(name)
    print(f"  [{'OK  ' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


# ═══════════════════════════════════════════════════════════════════
# 渲染一帧到 QImage
# ═══════════════════════════════════════════════════════════════════

def render_to_image(pipe, doc, cam, w=VW, h=VH):
    """直绘路径（build + PainterBackend），不走光栅缓存。"""
    batches, stats = pipe.build(doc, cam, w, h)
    im = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    p = QPainter(im)
    backend = PainterBackend()
    backend.attach(p, cam, w, h)
    backend.set_antialias(stats.antialias)
    t0 = time.perf_counter()
    for b in batches:
        backend.submit(b)
    paint_ms = (time.perf_counter() - t0) * 1000
    backend.detach()
    p.end()
    return im, stats, paint_ms


def render_raster(pipe, doc, cam, w=VW, h=VH):
    """光栅缓存路径（画布实际使用的入口）。"""
    im = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    p = QPainter(im)
    st = pipe.render(p, doc, cam, w, h)
    p.end()
    return im, st


def pixel(im, x, y):
    c = im.pixelColor(int(x), int(y))
    return (c.red(), c.green(), c.blue())


def is_bg(c, tol=12):
    return all(abs(a - b) <= tol for a, b in zip(c, (30, 30, 30)))


# ═══════════════════════════════════════════════════════════════════
# 1. 渲染正确性
# ═══════════════════════════════════════════════════════════════════

print("=" * 76)
print("1. 渲染正确性（像素级验证）")
print("=" * 76)

doc = Document.new()
msp = doc.modelspace()
# 一条水平线 y=0，从 x=0 到 x=100
msp.add_line((0, 0), (100, 0), dxfattribs={"color": 1})     # 红
# 圆：中心 (50,50) 半径 20
msp.add_circle((50, 50), 20, dxfattribs={"color": 3})       # 绿
doc.rebuild_index()

cam = Camera()
cam.fit(-10, -10, 110, 80, VW, VH)
pipe = RenderPipeline()
pipe.prepare = None
pipe.ensure_built(doc)
print(f"  瓦片: {len(pipe.grid)} 个，边长 {pipe.grid.tile_size:.4g}")

im, stats, paint_ms = render_to_image(pipe, doc, cam)
check("产生绘制批次", stats.batches > 0, f"{stats.batches} 批次")
check("可见实体数正确", stats.visible_entities == 2, f"{stats.visible_entities}")

# 线条：世界 (50,0) 应映射到屏幕某点，该点附近应有红色像素。
# 注意：世界 y=0 恰好落在像素边界上时，1px 线由上下两行各承担一半覆盖率，
# 每像素亮度约 143（不是满值 255）。这是正确的抗锯齿结果，因此判定用
# 「明显偏红」而不要能量化到 150 以上。
sx, sy = cam.world_to_screen(50, 0, VW, VH)
hit = None
for dx in range(-3, 4):
    for dy in range(-3, 4):
        c = pixel(im, sx + dx, sy + dy)
        if c[0] > 80 and c[0] > c[1] + 40 and c[0] > c[2] + 40:
            hit = (c, dx, dy)
            break
    if hit:
        break
check("直线在预期位置被绘制（红色）", hit is not None,
      f"世界(50,0)→屏幕({sx:.0f},{sy:.0f}) {hit[0] if hit else '未找到'}")

# 圆的左边缘：世界 (30,50)
sx2, sy2 = cam.world_to_screen(30, 50, VW, VH)
hit2 = None
for dx in range(-4, 5):
    for dy in range(-4, 5):
        c = pixel(im, sx2 + dx, sy2 + dy)
        if c[1] > 150 and c[0] < 100 and c[2] < 100:
            hit2 = (c, dx, dy)
            break
    if hit2:
        break
check("圆在预期位置被绘制（绿色）", hit2 is not None,
      f"世界(30,50)→屏幕({sx2:.0f},{sy2:.0f}) {hit2[0] if hit2 else '未找到'}")

# y 轴方向：世界 y 增大 → 屏幕 y 减小
sx3, sy3 = cam.world_to_screen(50, 60, VW, VH)
check("世界 y 向上（屏幕 y 反方向）", sy3 < sy, f"y=0→{sy:.0f}, y=60→{sy3:.0f}")

# 空白区应保持背景色
blank = pixel(im, 5, 5)
check("空白区域为背景色", is_bg(blank), str(blank))

# 圆弧不能被镜像：画一条 0°→90° 的弧（第一象限），检查第一象限有点、第四象限无点
doc2 = Document.new()
m2 = doc2.modelspace()
m2.add_arc((0, 0), 50, 0, 90, dxfattribs={"color": 1})
doc2.rebuild_index()
cam2 = Camera()
cam2.fit(-60, -60, 60, 60, VW, VH)
pipe2 = RenderPipeline()
pipe2.ensure_built(doc2)
im2, _, _ = render_to_image(pipe2, doc2, cam2)

q1 = cam2.world_to_screen(35.35, 35.35, VW, VH)     # 45°，弧上
q4 = cam2.world_to_screen(35.35, -35.35, VW, VH)    # -45°，弧外

found_q1 = any(not is_bg(pixel(im2, q1[0] + dx, q1[1] + dy))
               for dx in range(-4, 5) for dy in range(-4, 5))
found_q4 = any(not is_bg(pixel(im2, q4[0] + dx, q4[1] + dy))
               for dx in range(-4, 5) for dy in range(-4, 5))
check("圆弧 0°→90° 画在正确象限（不镜像）", found_q1 and not found_q4,
      f"第一象限{'有' if found_q1 else '无'} 第四象限{'有' if found_q4 else '无'}")

# 图层关闭后不绘制
doc.layers.get("0").on = False
pipe.invalidate_rasters()
im3, st3, _ = render_to_image(pipe, doc, cam)
check("图层关闭后不绘制", st3.visible_entities == 0 or
      is_bg(pixel(im3, sx, sy)),
      f"可见 {st3.visible_entities}")
doc.layers.get("0").on = True
pipe.invalidate_rasters()

# 光栅缓存路径必须与直绘路径逐像素一致（否则缓存就是错的）
print("\n  ── 光栅缓存 vs 直绘（像素一致性）──")
doc3 = Document.new()
m3 = doc3.modelspace()
for i in range(40):
    m3.add_line((100.0 + i * 61.0, 100.0), (100.0 + i * 61.0, 1900.0))
for i in range(20):
    m3.add_line((100.0, 150.0 + i * 83.0), (2900.0, 150.0 + i * 83.0))
for i in range(5):
    m3.add_circle((500 + i * 500, 1000), 220)
doc3.rebuild_index()

cam3 = Camera()
cam3.fit(*doc3.bounds(), 900, 600)
pipe3 = RenderPipeline()
pipe3.ensure_built(doc3)

im_d, _, _ = render_to_image(pipe3, doc3, cam3, 900, 600)
pipe3.rasters.clear()
im_r, _ = render_raster(pipe3, doc3, cam3, 900, 600)

a = np.frombuffer(im_d.constBits(), dtype=np.uint8).reshape(600, 900, 4)[:, :, 0].astype(np.int16)
b = np.frombuffer(im_r.constBits(), dtype=np.uint8).reshape(600, 900, 4)[:, :, 0].astype(np.int16)
mae = float(np.abs(a - b).mean())
big = int((np.abs(a - b) > 16).sum())
check("光栅缓存与直绘逐像素一致", mae < 0.05 and big == 0,
      f"MAE {mae:.4f}  >16级 {big} 像素  光栅块 {pipe3.rasters.count}")


# ═══════════════════════════════════════════════════════════════════
# 2. 性能基准
# ═══════════════════════════════════════════════════════════════════

def make_doc(n_ents: int) -> Document:
    """生成测试图纸：网格排列的线 + 圆 + 多段线，覆盖多种图元。"""
    d = Document.new()
    m = d.modelspace()
    per_row = 200
    spacing = 50.0
    kinds = 3
    for i in range(n_ents):
        col = i % per_row
        row = i // per_row
        x = col * spacing
        y = row * spacing
        k = i % kinds
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40))
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15)
        else:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb")
    return d


def bench_frames(pipe, doc, n_frames=60, zoom_view=None):
    """模拟平移 + 缩放，返回帧时间统计（走光栅缓存，即画布的真实路径）。

    画布的 paintEvent 调用 pipe.render()：平移贴图、缩放渐进重光栅。
    这里必须用它，否则测的是「每帧全量重绘」，与用户看到的帧率无关。
    """
    cam = Camera()
    if zoom_view is None:
        cam.fit(*doc.bounds(), VW, VH)
    else:
        # 先 fit 全图，再放大到指定可见实体数的视野
        cam.fit(*doc.bounds(), VW, VH)
        cam.scale *= zoom_view

    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)

    def one_frame():
        im.fill(QColor(30, 30, 30))
        p = QPainter(im)
        t0 = time.perf_counter()
        st = pipe.render(p, doc, cam, VW, VH)
        st.paint_ms = (time.perf_counter() - t0) * 1000
        p.end()
        return st

    one_frame()     # 预热（冷启动光栅化，不计入帧时间）

    times = []
    for i in range(n_frames):
        cam.pan_pixels(14.0, 9.0)
        if i % 6 == 0:
            cam.zoom_at(1.03 if (i // 6) % 2 == 0 else 1 / 1.03,
                        VW / 2, VH / 2, VW, VH)
        st = one_frame()
        times.append(st.paint_ms)
    times.sort()
    n = len(times)
    return {
        "median": times[n // 2],
        "p95": times[min(int(n * 0.95), n - 1)],
        "max": times[-1],
    }


print()
print("=" * 76)
print("2. 性能基准")
print("=" * 76)

results = []
for n in (20_000, 100_000, 200_000):
    print(f"\n  ── {n:,} 实体 ──")

    t0 = time.perf_counter()
    doc = make_doc(n)
    gen_ms = (time.perf_counter() - t0) * 1000
    print(f"    生成图纸      {gen_ms:9.0f} ms")

    t0 = time.perf_counter()
    doc.rebuild_index()
    idx_ms = (time.perf_counter() - t0) * 1000
    print(f"    建索引        {idx_ms:9.0f} ms  (aabb + R-tree)")

    pipe = RenderPipeline()
    t0 = time.perf_counter()
    pipe.ensure_built(doc)
    tile_ms = (time.perf_counter() - t0) * 1000
    g = pipe.grid
    print(f"    瓦片构建      {tile_ms:9.0f} ms  ({len(g)} 瓦片, 边长 {g.tile_size:.4g}, "
          f"{n/max(len(g),1):.0f} 实体/瓦片)")

    # ---- P4 首帧：从「文档已加载、瓦片已建」到画面出现 ----
    cam = Camera()
    cam.fit(*doc.bounds(), VW, VH)
    pipe.rasters.clear()
    t0 = time.perf_counter()
    _, st_first = render_raster(pipe, doc, cam)
    first_ms = (time.perf_counter() - t0) * 1000
    print(f"    首帧(P4)      {first_ms:9.1f} ms  (可见 {st_first.visible_entities}, "
          f"光栅块 {pipe.rasters.count}, {pipe.rasters.nbytes/1e6:.1f}MB)")

    # ---- P2 平移缩放：全图视野（所有实体可见） ----
    s = bench_frames(pipe, doc)
    fps = 1000.0 / max(s["median"], 0.01)
    print(f"    平移缩放 全可见  中位 {s['median']:6.2f}  P95 {s['p95']:6.2f}  "
          f"最大 {s['max']:6.2f}  →  {fps:5.0f} fps")
    results.append((n, first_ms, s["median"], fps, "全可见"))

    # ---- P2 规格定义：200k 文档、可见约 50k → 视野放大到 1/4 边长 ----
    if n >= 200_000:
        s2 = bench_frames(pipe, doc, zoom_view=0.5)
        fps2 = 1000.0 / max(s2["median"], 0.01)
        print(f"    平移缩放 可见50k 中位 {s2['median']:6.2f}  P95 {s2['p95']:6.2f}  "
              f"最大 {s2['max']:6.2f}  →  {fps2:5.0f} fps  ← P2 规格")
        results.append((n, first_ms, s2["median"], fps2, "可见 ~50k"))


print()
print("=" * 76)
print("3. 验收结论")
print("=" * 76)
print(f"  {'实体数':>9}  {'视野':>10}  {'首帧ms':>9}  {'帧中位ms':>10}  {'fps':>6}   判定")
for n, first_ms, med, fps, view in results:
    fps_ok = "达标" if fps >= 55 else ("可用" if fps >= 30 else "不足")
    build_ok = "达标" if med <= 18.0 else "超标"
    print(f"  {n:>9,}  {view:>10}  {first_ms:>9.1f}  {med:>10.2f}  {fps:>6.0f}   "
          f"帧率{fps_ok} / 帧时间{build_ok}")

p2 = [r for r in results if r[4] == "可见 ~50k"]
ok_55 = all(r[3] >= 55 for r in p2) if p2 else False
check("P2：200k 文档、可见 50k 平移缩放 ≥ 55 fps", ok_55,
      f"{[round(r[3], 0) for r in p2]}")
ok_p4 = all(r[1] <= 400.0 for r in results)
check("P4：首帧 ≤ 400ms", ok_p4,
      f"{[round(r[1], 0) for r in results]}")
ok_m0 = all(r[3] >= 55 for r in results if r[0] == 100_000)
check("M0：100k 实体平移缩放 ≥ 55 fps", ok_m0,
      f"{[round(r[3], 0) for r in results if r[0] == 100_000]}")

print()
print("=" * 76)
if FAIL:
    print(f"失败 {len(FAIL)} 项: {FAIL}")
    sys.exit(1)
print("全部通过")
