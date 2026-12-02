"""探针：TEXT/MTEXT 的对齐、附着点、换行对包围盒的影响；样条 AABB 的可行做法。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import math
import time
import ezdxf
from ezdxf import bbox as eb

H = 10.0
doc = ezdxf.new("R2018", setup=True)
msp = doc.modelspace()


def box(e):
    b = eb.extents([e])
    if not b.has_data:
        return None
    return (b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)


print("=" * 70)
print("1. TEXT 纵向范围（含降部字符）")
print("=" * 70)
for s in ("Hello", "gyp", "gypsy", "AGQ", "中文测试", ".,;", "|", "O"):
    e = msp.add_text(s, height=H, dxfattribs={"insert": (0, 0)})
    b = box(e)
    print(f"  {s!r:<12} 下 {b[1]/H:+.3f}h  上 {b[3]/H:+.3f}h")
    msp.delete_entity(e)

print()
print("=" * 70)
print("2. TEXT halign × valign 组合（insert 点的含义）")
print("=" * 70)
print(f"  {'halign':>7} {'valign':>7}   x 范围(h)              y 范围(h)")
for halign in (0, 1, 2, 3, 4, 5):
    for valign in (0, 1, 2, 3):
        try:
            e = msp.add_text("Hello", height=H,
                             dxfattribs={"insert": (0, 0),
                                         "halign": halign, "valign": valign})
        except Exception as ex:
            continue
        b = box(e)
        if b is None:
            msp.delete_entity(e)
            continue
        print(f"  {halign:>7} {valign:>7}   "
              f"[{b[0]/H:+.3f}, {b[2]/H:+.3f}]        [{b[1]/H:+.3f}, {b[3]/H:+.3f}]")
        msp.delete_entity(e)

print()
print("=" * 70)
print("3. MTEXT attachment_point 对 insert 点的影响")
print("=" * 70)
for ap in range(1, 10):
    e = msp.add_mtext("Hello", dxfattribs={"insert": (0, 0),
                                           "char_height": H,
                                           "attachment_point": ap})
    b = box(e)
    if b is None:
        msp.delete_entity(e)
        continue
    print(f"  ap={ap}  x [{b[0]/H:+.3f}, {b[2]/H:+.3f}]   y [{b[1]/H:+.3f}, {b[3]/H:+.3f}]")
    msp.delete_entity(e)

print()
print("=" * 70)
print("4. MTEXT 换行与宽度限制")
print("=" * 70)
for txt, extra in (("Hello", {}),
                   ("Hello\\PWorld", {}),
                   ("Hello\\PWorld\\PThird", {}),
                   ("A" * 40, {"width": 20.0}),
                   ("A" * 40, {})):
    e = msp.add_mtext(txt, dxfattribs={"insert": (0, 0), "char_height": H, **extra})
    b = box(e)
    print(f"  {txt[:24]!r:<28} extra={extra}  宽 {(b[2]-b[0])/H:.3f}h  "
          f"高 {(b[3]-b[1])/H:.3f}h")
    msp.delete_entity(e)

print()
print("=" * 70)
print("5. 样条 AABB：控制点凸包 vs 真实曲线")
print("=" * 70)
for label, pts in (("4 拟合点", [(0, 0), (3, 8), (6, 2), (9, 9)]),
                   ("直线拟合点", [(0, 0), (5, 0), (10, 0)]),
                   ("波动拟合点", [(0, 0), (5, 20), (10, -20), (15, 0)])):
    e = msp.add_spline(pts)
    b = box(e)
    fp = [(p[0], p[1]) for p in e.fit_points]
    xs = [p[0] for p in fp]
    ys = [p[1] for p in fp]
    print(f"  {label:<12} 真实 ({b[0]:.2f},{b[1]:.2f},{b[2]:.2f},{b[3]:.2f})  "
          f"拟合点包围 ({min(xs):.2f},{min(ys):.2f},{max(xs):.2f},{max(ys):.2f})")

print()
print("  带控制点的样条（BSpline 原生）")
e = msp.add_spline(dxfattribs={"degree": 3})
e.control_points = [(0, 0), (2, 10), (8, 10), (10, 0)]
e.knots = [0, 0, 0, 0, 1, 1, 1, 1]
b = box(e)
cps = [(p[0], p[1]) for p in e.control_points]
xs = [p[0] for p in cps]
ys = [p[1] for p in cps]
print(f"  真实 ({b[0]:.2f},{b[1]:.2f},{b[2]:.2f},{b[3]:.2f})  "
      f"控制点包围 ({min(xs):.2f},{min(ys):.2f},{max(xs):.2f},{max(ys):.2f})")

print()
print("=" * 70)
print("6. 样条 bbox 计算耗时：ezdxf extents vs 自算")
print("=" * 70)
N = 2000
splines = []
for i in range(N):
    x = i * 20.0
    splines.append(msp.add_spline([(x, 0), (x + 5, 8), (x + 10, 2), (x + 15, 9)]))

t0 = time.perf_counter()
for e in splines:
    eb.extents([e], fast=True)
print(f"  ezdxf fast   {(time.perf_counter()-t0)/N*1e6:8.2f} us/个")

t0 = time.perf_counter()
for e in splines:
    eb.extents([e])
print(f"  ezdxf 精确   {(time.perf_counter()-t0)/N*1e6:8.2f} us/个")

t0 = time.perf_counter()
for e in splines:
    ct = e.construction_tool()
    ct.points([i / 16 for i in range(17)])
print(f"  BSpline 采样 {(time.perf_counter()-t0)/N*1e6:8.2f} us/个")
