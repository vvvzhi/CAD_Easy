"""几何正确性测试：实体 → QPainterPath 是否与真实几何吻合。

用 `QPainterPath.toSubpathPolygons()` 取出实际采样点，与 ezdxf 展平结果比较。
这能抓住「圆弧镜像」「角度方向反了」「凸度圆心算错」这类肉眼容易忽略的 bug。
"""
import sys
import math
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QGuiApplication, QPainterPath

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

import ezdxf
from ezdxf.path import make_path

from app.render.builder import GeometryBuilder

FAIL = []


def check(name, cond, detail=""):
    mark = "OK  " if cond else "FAIL"
    if not cond:
        FAIL.append(name)
    print(f"  [{mark}] {name}" + (f"  {detail}" if detail else ""))


def path_points(p: QPainterPath, tol=0.05):
    """把 path 展平成点列。

    注意：`toSubpathPolygons()` 对曲线只返回控制点/稀疏采样，
    不能直接当几何。必须用 `pointAtPercent` 密集采样才反映真实形状。
    """
    subs = []
    pct = 0.0
    step = 1.0 / max(int(p.length() / max(tol, 1e-6)), 32)
    step = min(max(step, 0.001), 0.02)
    while pct <= 1.0:
        pt = p.pointAtPercent(pct)
        subs.append((pt.x(), pt.y()))
        pct += step
    return [subs]


def true_pts(ent, tol=0.01):
    p = make_path(ent)
    return [(v.x, v.y) for v in p.flattening(tol)]


def polyline_dist(pt, poly):
    """点到折线的最短距离（逐线段，而不是逐顶点）。"""
    x, y = pt
    best = float("inf")
    for i in range(len(poly) - 1):
        x1, y1 = poly[i]
        x2, y2 = poly[i + 1]
        dx, dy = x2 - x1, y2 - y1
        L2 = dx * dx + dy * dy
        if L2 < 1e-18:
            t = 0.0
        else:
            t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / L2))
        px, py = x1 + t * dx, y1 + t * dy
        d = math.hypot(x - px, y - py)
        if d < best:
            best = d
    return best


def hausdorff(a, b):
    """双向点到折线距离的最大值。

    必须用「点到折线」而非「点到顶点」：参考几何的展平点数远少于
    采样点数时，逐顶点会算出采样间距量级的假误差。
    """
    d1 = max(polyline_dist(p, b) for p in a)
    d2 = max(polyline_dist(p, a) for p in b)
    return max(d1, d2)


def bbox_of(pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


doc = ezdxf.new("R2018", setup=True)
msp = doc.modelspace()
b = GeometryBuilder()

print("=" * 76)
print("1. 圆弧：角度方向与位置（最容易镜像出错的项）")
print("=" * 76)
for a0, a1 in ((0, 90), (30, 120), (300, 30), (90, 180), (200, 340),
               (350, 10), (180, 270), (0, 360)):
    ent = msp.add_arc((5, 7), 10, a0, a1)
    p = b.arc((5, 7), 10, a0, a1)
    got = [pt for sub in path_points(p) for pt in sub]
    ref = true_pts(ent)
    err = hausdorff(got, ref)
    check(f"ARC {a0:>3}°→{a1:<3}°", err < 0.15, f"偏差 {err:.4f}")
print()
print("=" * 76)
print("2. 圆 / 椭圆 / 椭圆弧")
print("=" * 76)
ent = msp.add_circle((3, 4), 12)
p = b.circle((3, 4), 12)
got = [pt for sub in path_points(p) for pt in sub]
check("CIRCLE 半径正确",
      all(abs(math.hypot(x - 3, y - 4) - 12) < 0.2 for x, y in got),
      f"{len(got)} 点")

for major, ratio in (((10, 0), 0.5), ((10, 10), 0.5), ((10, 5), 0.3)):
    ent = msp.add_ellipse((0, 0), major_axis=major, ratio=ratio)
    p = b.ellipse((0, 0), major, ratio)
    got = [pt for sub in path_points(p) for pt in sub]
    ref = true_pts(ent)
    err = hausdorff(got, ref)
    check(f"ELLIPSE major={major} ratio={ratio}", err < 0.25, f"偏差 {err:.4f}")

# 椭圆弧
ent = msp.add_ellipse((0, 0), major_axis=(10, 0), ratio=0.5,
                      start_param=0, end_param=math.pi / 2)
p = b.ellipse((0, 0), (10, 0), 0.5, 0, 90)
got = [pt for sub in path_points(p) for pt in sub]
ref = true_pts(ent)
err = hausdorff(got, ref)
check("ELLIPSE 弧 0°→90°", err < 0.3, f"偏差 {err:.4f}")

print()
print("=" * 76)
print("3. 多段线凸度（贝塞尔近似精度）")
print("=" * 76)
cases = [
    ("单凸度 +0.5", [(0, 0, 0), (10, 0, 0.5), (10, 10, 0)]),
    ("单凸度 -0.5", [(0, 0, 0), (10, 0, -0.5), (10, 10, 0)]),
    ("半圆 bulge=1", [(0, 0, 0), (10, 0, 1.0)]),
    ("半圆 bulge=-1", [(0, 0, 0), (10, 0, -1.0)]),
    ("大弧 bulge=2", [(0, 0, 0), (10, 0, 2.0)]),
    ("闭合三凸度", [(0, 0, 0.4), (10, 0, 0.4), (10, 10, 0.4)]),
]
for name, pts in cases:
    closed = name.startswith("闭合")
    ent = msp.add_lwpolyline(pts, format="xyb", close=closed)
    p = b.lwpolyline(pts, closed)
    got = [pt for sub in path_points(p) for pt in sub]
    ref = true_pts(ent)
    err = hausdorff(got, ref)
    check(f"{name:<14}", err < 0.3, f"偏差 {err:.4f}")

print()
print("=" * 76)
print("4. 直线 / 多段线 / 样条 / 实体面")
print("=" * 76)
ent = msp.add_line((1, 2), (5, 8))
p = b.line((1, 2), (5, 8))
got = [pt for sub in path_points(p) for pt in sub]
check("LINE 端点正确",
      abs(got[0][0] - 1) < 1e-6 and abs(got[0][1] - 2) < 1e-6 and
      abs(got[-1][0] - 5) < 1e-6 and abs(got[-1][1] - 8) < 1e-6,
      f"{got[0]} → {got[-1]}")

ent = msp.add_spline([(0, 0), (3, 8), (6, 2), (9, 9)])
p = b.spline(ent)
got = [pt for sub in path_points(p) for pt in sub]
ref = true_pts(ent, 0.05)
err = hausdorff(got, ref)
check("SPLINE 贴合真实曲线", err < 0.5, f"偏差 {err:.4f}, {len(got)} 点")

ent = msp.add_solid([(0, 0), (5, 0), (5, 5), (0, 5)])
p = b.solid_arrow([(0, 0), (5, 0), (5, 5), (0, 5)])
got = [pt for sub in path_points(p) for pt in sub]
check("SOLID 闭合", p.elementCount() > 0 and len(got) >= 4, f"{len(got)} 点")

print()
print("=" * 76)
print("5. 文档层 geom_to_path 全类型")
print("=" * 76)
from app.kernel.document import Document

d = Document.new()
m = d.modelspace()
m.add_line((0, 0), (10, 10))
m.add_circle((0, 0), 5)
m.add_arc((0, 0), 5, 0, 90)
m.add_ellipse((0, 0), major_axis=(10, 0), ratio=0.5)
m.add_lwpolyline([(0, 0, 0), (5, 0, 1.0), (5, 5, 0)], format="xyb")
m.add_spline([(0, 0), (3, 8), (6, 2), (9, 9)])
m.add_point((3, 3))
m.add_text("A", height=2, dxfattribs={"insert": (0, 0)})
m.add_mtext("B", dxfattribs={"insert": (0, 5), "char_height": 2})
# HATCH 用**图案填充**而不是默认的实心填充：实心填充走独立的填充
# 通道（`pipeline.emit_fill_into`），`geom_to_path` 对它返回空路径是
# 正确行为——AutoCAD 里实心 HATCH 的边界不可见。这里要验证的是图案线
# 生成，所以显式指定 ANSI31。
h = m.add_hatch(color=2)
h.set_pattern_fill("ANSI31", scale=1.0)
h.paths.add_polyline_path([(0, 0), (5, 0), (5, 5), (0, 5)], is_closed=True)
dim = m.add_linear_dim(base=(0, -5), p1=(0, 0), p2=(10, 0))
dim.render()
blk = d.doc.blocks.new("BLK2")
blk.add_line((0, 0), (2, 0))
blk.add_circle((1, 1), 0.5)
m.add_blockref("BLK2", (5, 5))
m.add_xline((0, 0), (1, 1))
d.rebuild_index()

gb = GeometryBuilder()
ok = 0
bad = []
for ent in m:
    try:
        p = d.geom_to_path(ent, gb)
        if p is not None and not p.isEmpty():
            ok += 1
        else:
            bad.append(ent.dxftype())
    except Exception as e:
        bad.append(f"{ent.dxftype()}({type(e).__name__})")
check(f"全部实体可转换 ({ok}/{len(m)})", not bad, str(bad))

# 块引用应展开出子几何（用子路径数判断，而不是采样点数）
for ent in m:
    if ent.dxftype() == "INSERT":
        p = d.geom_to_path(ent, gb)
        subs = len(p.toSubpathPolygons())
        check("INSERT 展开为多条子路径", subs >= 2, f"{subs} 条")
        # 块内：直线 y=0，圆 y∈[0.5, 1.5] → 总高 1.5
        check("INSERT 包围盒高度正确",
              abs(p.boundingRect().height() - 1.5) < 0.02,
              f"高 {p.boundingRect().height():.2f}")

# 圆弧不应镜像：文档层也验证一次
for ent in m:
    if ent.dxftype() == "ARC":
        p = d.geom_to_path(ent, gb)
        got = [pt for sub in path_points(p) for pt in sub]
        ref = true_pts(ent)
        err = hausdorff(got, ref)
        check("文档层 ARC 不镜像", err < 0.15, f"偏差 {err:.4f}")

print()
print("=" * 76)
if FAIL:
    print(f"失败 {len(FAIL)} 项: {FAIL}")
    sys.exit(1)
print("全部通过")
