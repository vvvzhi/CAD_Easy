"""M0 冒烟测试：不启动 GUI，验证内核与渲染管线。

验证项：
    1. 所有模块可导入
    2. R-tree 正确性（对比暴力扫描）
    3. 几何离散化正确性
    4. 渲染管线能产出批次
    5. 基准性能
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication(sys.argv)

FAIL = []


def check(name, cond, detail=""):
    mark = "OK  " if cond else "FAIL"
    if not cond:
        FAIL.append(name)
    print(f"  [{mark}] {name}" + (f"  {detail}" if detail else ""))


print("=" * 66)
print("1. 导入检查")
print("=" * 66)
try:
    from app import config
    from app.render.camera import Camera
    from app.render import tessellate as T
    from app.render.builder import GeometryBuilder
    from app.render.pipeline import RenderPipeline
    from app.kernel.spatial import SpatialIndex
    from app.kernel.registry import EntityRecord, GeometryRegistry
    from app.kernel.layers import LayerTable
    from app.kernel.document import Document
    from app.io.lineweight import normalize_lineweight, lw_to_px
    from app.render.painter_backend import PainterBackend
    check("模块导入", True)
except Exception as e:
    check("模块导入", False, f"{type(e).__name__}: {e}")
    raise SystemExit(1)


print()
print("=" * 66)
print("2. 相机变换")
print("=" * 66)
cam = Camera(cx=0.0, cy=0.0, scale=10.0)
sx, sy = cam.world_to_screen(0, 0, 1000, 800)
check("世界原点映射到屏幕中心", abs(sx - 500) < 1e-9 and abs(sy - 400) < 1e-9,
      f"({sx}, {sy})")
wx, wy = cam.screen_to_world(500, 400, 1000, 800)
check("屏幕中心反算回原点", abs(wx) < 1e-9 and abs(wy) < 1e-9, f"({wx}, {wy})")

# y 轴翻转
sx2, sy2 = cam.world_to_screen(0, 10, 1000, 800)
check("世界 y 向上 → 屏幕 y 向下", sy2 < sy, f"y=10 → 屏幕 {sy2:.1f} < {sy:.1f}")

# 缩放锚点不变性
cam2 = Camera(cx=123.0, cy=456.0, scale=5.0)
before = cam2.screen_to_world(300, 200, 1000, 800)
cam2.zoom_at(1.7, 300, 200, 1000, 800)
after = cam2.screen_to_world(300, 200, 1000, 800)
check("缩放锚点世界坐标不变",
      abs(before[0] - after[0]) < 1e-9 and abs(before[1] - after[1]) < 1e-9,
      f"{before} -> {after}")

# Qt 变换与手工变换一致
cam3 = Camera(cx=7.5, cy=-3.25, scale=12.0)
tr = cam3.qtransform(1280, 720)
qpx = tr.map(100.0, 50.0)
mpx = cam3.world_to_screen(100.0, 50.0, 1280, 720)
qx, qy = (qpx[0], qpx[1]) if isinstance(qpx, tuple) else (qpx.x(), qpx.y())
check("QTransform 与手工换算一致",
      abs(qx - mpx[0]) < 1e-6 and abs(qy - mpx[1]) < 1e-6,
      f"({qx:.3f},{qy:.3f}) vs ({mpx[0]:.3f},{mpx[1]:.3f})")


print()
print("=" * 66)
print("3. LOD 离散化")
print("=" * 66)
segs_small = T.arc_segments(radius_px=5)
segs_big = T.arc_segments(radius_px=5000)
check("小圆段数少、大圆段数多", segs_small < segs_big, f"{segs_small} vs {segs_big}")
check("段数在下限之上", segs_small >= config.MIN_ARC_SEGMENTS, str(segs_small))
check("段数在上限之内", segs_big <= config.MAX_ARC_SEGMENTS, str(segs_big))

pts = T.circle_points(0, 0, 10, 64)
check("圆顶点首尾闭合", np.allclose(pts[0], pts[-1]), f"{pts[0]} vs {pts[-1]}")
check("圆顶点都在半径上",
      np.allclose(np.hypot(pts[:, 0], pts[:, 1]), 10.0))

# 弦高误差验证
n = T.arc_segments(radius_px=100)
a = np.linspace(0, 6.283185307179586, n + 1)
max_err = 100 * (1 - np.cos(np.pi / n))
check("弦高误差 ≤ 0.35px", max_err <= 0.36, f"{max_err:.4f}px (n={n})")

# 圆弧角度
arc = T.arc_points(0, 0, 10, 0, 90, 16)
check("圆弧起点 0°", np.allclose(arc[0], [10, 0]))
check("圆弧终点 90°", np.allclose(arc[-1], [0, 10], atol=1e-9))

# Douglas-Peucker
line = np.array([[0, 0], [1, 0.001], [2, -0.001], [3, 0], [4, 0]], dtype=float)
simp = T.simplify(line, tol_px=1.0, scale=1.0)
check("共线点被抽稀", len(simp) < len(line), f"{len(line)} -> {len(simp)}")
check("抽稀保留首尾", np.allclose(simp[0], line[0]) and np.allclose(simp[-1], line[-1]))


print()
print("=" * 66)
print("4. R-tree 正确性")
print("=" * 66)
rng = np.random.default_rng(7)
N = 20000
cx = rng.uniform(0, 1000, N)
cy = rng.uniform(0, 1000, N)
w = rng.uniform(0.5, 5, N)
h = rng.uniform(0.5, 5, N)
aabbs = np.stack([cx - w, cy - h, cx + w, cy + h], axis=1)

idx = SpatialIndex(leaf_size=16)
t0 = time.perf_counter()
idx.build(aabbs)
build_ms = (time.perf_counter() - t0) * 1000
print(f"  构建 {N} 条: {build_ms:.1f} ms, {idx.stats()}")

mismatch = 0
for _ in range(60):
    x0, y0 = rng.uniform(0, 1000, 2)
    qx0, qy0 = x0, y0
    qx1, qy1 = x0 + rng.uniform(1, 120), y0 + rng.uniform(1, 120)
    r_fast = set(idx.query(qx0, qy0, qx1, qy1).tolist())
    r_slow = set(idx.query_bruteforce(qx0, qy0, qx1, qy1).tolist())
    if r_fast != r_slow:
        mismatch += 1
check("R-tree 与暴力扫描结果一致", mismatch == 0, f"{mismatch}/60 次查询不符")

t0 = time.perf_counter()
for _ in range(200):
    idx.query(100, 100, 300, 300)
q_ms = (time.perf_counter() - t0) / 200 * 1000
print(f"  单次查询 {q_ms:.3f} ms")
check("单次查询 < 1ms", q_ms < 1.0, f"{q_ms:.3f}ms")


print()
print("=" * 66)
print("5. 几何注册表")
print("=" * 66)
reg = GeometryRegistry()
recs = [EntityRecord(f"H{i}", "LINE", "WALLS" if i % 2 else "0",
                     256, "DASHED" if i % 3 == 0 else "BYLAYER", -1,
                     (float(i), 0.0, float(i) + 1, 1.0))
        for i in range(1000)]
reg.add_many(recs)
check("注册表条目数", len(reg) == 1000, str(len(reg)))
check("图层索引化生效", len(reg.layer_names()) == 2, str(reg.layer_names()))
check("handle 反查行号", reg.row_of("H500") == 500, str(reg.row_of("H500")))
check("行号反查 handle", reg.handle_of(500) == "H500")
check("包围盒整体范围",
      reg.bounds()[0] == 0.0 and reg.bounds()[2] == 1000.0, str(reg.bounds()))


print()
print("=" * 66)
print("6. 图层解析")
print("=" * 66)
lt = LayerTable()
from app.kernel.layers import LayerState
lt._layers["0"] = LayerState(name="0", color=7)
lt._layers["WALLS"] = LayerState(name="WALLS", color=1, linetype="DASHED",
                                 lineweight=35)
lt._layers["HIDDEN"] = LayerState(name="HIDDEN", on=False)
lt._layers["FROZEN"] = LayerState(name="FROZEN", frozen=True)
check("BYLAYER 颜色解析", lt.resolve_color("WALLS", 256) == (255, 0, 0),
      str(lt.resolve_color("WALLS", 256)))
check("BYLAYER 线型解析", lt.resolve_linetype("WALLS", "BYLAYER") == "DASHED")
check("BYLAYER 线宽解析", abs(lt.resolve_lineweight("WALLS", -1) - 0.35) < 1e-9,
      str(lt.resolve_lineweight("WALLS", -1)))
check("关闭图层不可见", not lt.is_visible("HIDDEN"))
check("冻结图层不可见", not lt.is_visible("FROZEN"))

import numpy as np
names = lt.names()
hidden_row = names.index("HIDDEN")
mask = lt.visibility_mask(np.array([names.index("0"), hidden_row]), names)
check("可见性掩码正确", mask.tolist() == [True, False], str(mask.tolist()))


print()
print("=" * 66)
print("7. 线宽换算")
print("=" * 66)
check("35 → 0.35mm", abs(normalize_lineweight(35) - 0.35) < 1e-9)
check("50 → 0.50mm", abs(normalize_lineweight(50) - 0.50) < 1e-9)
check("0 → 细线", normalize_lineweight(0) == 0.0)
check("负数 → 0", normalize_lineweight(-1) == 0.0)
check("像素换算合理", 1.0 < lw_to_px(0.35) < 3.0, f"{lw_to_px(0.35):.2f}px")


print()
print("=" * 66)
print("8. 文档与渲染管线")
print("=" * 66)
doc = Document.new()
msp = doc.modelspace()
msp.add_line((0, 0), (100, 0), dxfattribs={"color": 1})
msp.add_circle((50, 50), 25, dxfattribs={"color": 3})
msp.add_arc((50, 50), 40, 0, 120)
msp.add_lwpolyline([(0, 0, 0), (30, 0, 0.5), (30, 30, 0)], format="xyb", close=True)
msp.add_text("测试", height=5, dxfattribs={"insert": (10, 70)})
doc.rebuild_index()
check("文档加载实体", len(doc.registry) == 5, str(len(doc.registry)))
check("包围盒合理", doc.bounds()[2] >= 90, str(doc.bounds()))

pipe = RenderPipeline()
cam = Camera(scale=4.0)
cam.fit(*doc.bounds(), 1000, 800)
batches, stats = pipe.build(doc, cam, 1000, 800)
check("管线产出批次", len(batches) > 0, f"{len(batches)} 批次")
check("批次含实体", sum(b.count for b in batches) == 5,
      str(sum(b.count for b in batches)))
check("统计有可见实体", stats.visible_entities == 5, str(stats.visible_entities))
check("查询耗时已记录", stats.query_ms >= 0.0)
print(f"  {stats.summary()}")

# 缓存命中：第二次构建应更快
t0 = time.perf_counter()
pipe.build(doc, cam, 1000, 800)
t1 = time.perf_counter()
check("二次构建走缓存", t1 - t0 < 0.1, f"{(t1-t0)*1000:.2f}ms")
print(f"  {pipe.rasters.stats()}")


print()
print("=" * 66)
print("9. 各实体类型离散化")
print("=" * 66)
doc2 = Document.new()
m2 = doc2.modelspace()
m2.add_line((0, 0), (10, 10))
m2.add_circle((0, 0), 5)
m2.add_arc((0, 0), 5, 0, 90)
m2.add_ellipse((0, 0), major_axis=(10, 0), ratio=0.5)
m2.add_lwpolyline([(0, 0, 0), (5, 0, 1.0), (5, 5, 0)], format="xyb")
m2.add_spline([(0, 0), (3, 8), (6, 2), (9, 9)])
m2.add_point((3, 3))
m2.add_text("A", height=2, dxfattribs={"insert": (0, 0)})
m2.add_mtext("B", dxfattribs={"insert": (0, 5), "char_height": 2})
# HATCH 用图案填充：实心填充（默认）走独立的填充通道，
# `geom_to_path` 对它返回空是**正确**的——AutoCAD 里实心 HATCH
# 的边界不可见，可见的只有填充面本身。这里要验证的是图案线。
h = m2.add_hatch(color=2)
h.set_pattern_fill("ANSI31", scale=1.0)
h.paths.add_polyline_path([(0, 0), (5, 0), (5, 5), (0, 5)], is_closed=True)
d = m2.add_linear_dim(base=(0, -5), p1=(0, 0), p2=(10, 0))
d.render()
blk = doc2.doc.blocks.new("BLK")
blk.add_line((0, 0), (2, 0))
m2.add_blockref("BLK", (5, 5))
doc2.rebuild_index()

b = GeometryBuilder()
b.set_scale(5.0)
ok, bad = 0, []
for ent in m2:
    try:
        p = doc2.geom_to_path(ent, b)
        if p is not None and not p.isEmpty():
            ok += 1
        else:
            bad.append(ent.dxftype())
    except Exception as e:
        bad.append(f"{ent.dxftype()}({type(e).__name__})")
check(f"全部实体可离散化 ({ok}/{len(m2)})", not bad, str(bad))


print()
print("=" * 66)
print("10. 性能基准")
print("=" * 66)


def build_bench(n):
    d = Document.new()
    mm = d.modelspace()
    import math
    for i in range(n):
        x = (i % 100) * 10.0
        y = (i // 100) * 10.0
        mm.add_line((x, y), (x + 8, y + 8))
        mm.add_circle((x + 4, y + 4), 3)
    # 静默重建（跳过 ezdxf bbox，直接手工构造以测渲染极限）
    return d


for n in (2000, 8000):
    d = build_bench(n)
    t0 = time.perf_counter()
    d.rebuild_index()
    load_ms = (time.perf_counter() - t0) * 1000
    total = len(d.registry)

    p2 = RenderPipeline()
    c = Camera(scale=1.0)
    c.fit(*d.bounds(), 1600, 900)

    # 首次（缓存空）
    t0 = time.perf_counter()
    bt, s1 = p2.build(d, c, 1600, 900)
    first_ms = (time.perf_counter() - t0) * 1000
    # 二次（缓存热）
    t0 = time.perf_counter()
    bt, s2 = p2.build(d, c, 1600, 900)
    warm_ms = (time.perf_counter() - t0) * 1000
    # 纯查询
    t0 = time.perf_counter()
    for _ in range(20):
        d.spatial.query(*c.visible_rect(1600, 900, 0.2))
    q_ms = (time.perf_counter() - t0) / 20 * 1000

    print(f"  {total:>6} 实体 | 建索引 {load_ms:7.1f}ms | 首次装配 {first_ms:7.1f}ms "
          f"| 热装配 {warm_ms:6.1f}ms | 查询 {q_ms:.3f}ms | 批次 {s1.batches} "
          f"| 可见 {s1.visible_entities}")

print()
print("=" * 66)
if FAIL:
    print(f"失败 {len(FAIL)} 项: {FAIL}")
    sys.exit(1)
print("全部通过")
