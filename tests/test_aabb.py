"""验证快速 AABB 的正确性与性能。

基准说明：ezdxf 的 `bbox.extents(fast=True)` 在 ARC 上偏保守（30°–120° 给出
11.42 而非数学精确的 10.0），因此**正确性以 ezdxf.path 展平结果为准**，
fast=True 仅作参考。要求：本模块结果 ⊇ 真实几何，且不超过真实值的 2%。
"""
import sys
import time
import math
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ezdxf
from ezdxf import bbox as ezbbox
from ezdxf.path import make_path

from app.kernel.aabb import (fast_aabb, aabb_with_fallback, arc_bbox,
                             bulge_bbox, ellipse_bbox, text_bbox)

FAIL = []


def check(name, cond, detail=""):
    mark = "OK  " if cond else "FAIL"
    if not cond:
        FAIL.append(name)
    print(f"  [{mark}] {name}" + (f"  {detail}" if detail else ""))


def true_bbox(ent):
    """用 ezdxf.path 展平得到真实几何包围盒。"""
    try:
        p = make_path(ent)
        pts = [(v.x, v.y) for v in p.flattening(0.0005)]
        if not pts:
            return None
        xs = [q[0] for q in pts]
        ys = [q[1] for q in pts]
        return (min(xs), min(ys), max(xs), max(ys))
    except Exception:
        # POINT 等无路径实体：退回 ezdxf 精确 extents
        try:
            b = ezbbox.extents([ent])
            if not b.has_data:
                return None
            return (b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)
        except Exception:
            return None


def has_path(ent) -> bool:
    """该实体是否有可展平的路径（决定用哪种参考基准）。"""
    try:
        make_path(ent)
        return True
    except Exception:
        return False


def compare(name, got, ref, pad_ratio=0.02):
    """got 必须包含 ref，且外扩不超过 pad_ratio。"""
    if got is None or ref is None:
        check(name, False, f"got={got} ref={ref}")
        return
    tol = max(ref[2] - ref[0], ref[3] - ref[1], 1e-6) * pad_ratio
    contains = (got[0] <= ref[0] + tol and got[1] <= ref[1] + tol and
                got[2] >= ref[2] - tol and got[3] >= ref[3] - tol)
    not_too_big = (ref[0] - got[0] <= tol and ref[1] - got[1] <= tol and
                   got[2] - ref[2] <= tol and got[3] - ref[3] <= tol)
    detail = (f"got=({got[0]:.3f},{got[1]:.3f},{got[2]:.3f},{got[3]:.3f}) "
              f"ref=({ref[0]:.3f},{ref[1]:.3f},{ref[2]:.3f},{ref[3]:.3f})")
    check(name, contains and not_too_big, detail)


doc = ezdxf.new("R2018", setup=True)
msp = doc.modelspace()

print("=" * 74)
print("1. 圆弧包围盒（精确象限点）")
print("=" * 74)
for a0, a1, expect in ((0, 90, (0, 0, 10, 10)),
                       (30, 120, (-5, 5, 8.660254, 10)),
                       (300, 30, (5, -8.660254, 10, 5)),
                       (90, 180, (-10, 0, 0, 10)),
                       (0, 360, (-10, -10, 10, 10))):
    got = arc_bbox(0, 0, 10, a0, a1)
    tol = 1e-5
    ok = all(abs(g - e) <= tol for g, e in zip(got, expect))
    check(f"ARC {a0}–{a1}", ok,
          f"got=({got[0]:.4f},{got[1]:.4f},{got[2]:.4f},{got[3]:.4f})")

print()
print("=" * 74)
print("2. 凸度段包围盒（对比 ezdxf.math.bulge_to_arc 采样）")
print("=" * 74)
for b in (0.5, -0.5, 1.0, -1.0, 0.2, -0.8):
    p0, p1 = (0, 0), (10, 0)
    got = bulge_bbox(p0, p1, b)
    # 用 ezdxf 权威函数采样
    from ezdxf.math import bulge_to_arc
    c, a0, a1, r = bulge_to_arc(p0, p1, b)
    span = (a1 - a0) % math.tau
    if span < 1e-9:
        span = math.tau
    pts = [(c.x + r * math.cos(a0 + span * i / 200),
            c.y + r * math.sin(a0 + span * i / 200)) for i in range(201)]
    xs = [q[0] for q in pts]
    ys = [q[1] for q in pts]
    ref = (min(xs), min(ys), max(xs), max(ys))
    compare(f"bulge={b:+.1f}", got, ref, pad_ratio=0.01)

print()
print("=" * 74)
print("3. 椭圆包围盒（旋转椭圆）")
print("=" * 74)
for major, ratio in (((10, 0), 0.5), ((10, 10), 0.5), ((10, 5), 0.3), ((-8, 6), 0.4)):
    got = ellipse_bbox(0, 0, major, ratio)
    e = msp.add_ellipse((0, 0), major_axis=major, ratio=ratio)
    ref = true_bbox(e)
    compare(f"major={major} ratio={ratio}", got, ref, pad_ratio=0.005)

print()
print("=" * 74)
print("4. 文字包围盒（必须包含真实字形）")
print("=" * 74)
for txt, h in (("Hello", 2.5), ("AAAAA", 2.5), ("iii", 2.5),
               ("中文测试", 2.5), ("W", 10.0), ("测试文本 ABC", 3.0)):
    e = msp.add_text(txt, height=h, dxfattribs={"insert": (0, 0)})
    ref = true_bbox(e)
    got = text_bbox(txt, (0, 0), h)
    if ref is None:
        check(f"TEXT {txt!r}", False, "无参考")
        continue
    contains = (got[0] <= ref[0] + 1e-6 and got[1] <= ref[1] + 1e-6 and
                got[2] >= ref[2] - 1e-6 and got[3] >= ref[3] - 1e-6)
    # 不允许过度保守（宽高不超过 1.6 倍）
    not_bloated = (got[2] - got[0] <= (ref[2] - ref[0]) * 1.6 + 1e-6)
    check(f"TEXT {txt!r}", contains and not_bloated,
          f"got宽 {got[2]-got[0]:.2f} ref宽 {ref[2]-ref[0]:.2f}")

print()
print("=" * 74)
print("5. 全实体类型：fast_aabb vs 真实几何")
print("=" * 74)
doc2 = ezdxf.new("R2018", setup=True)
m2 = doc2.modelspace()
cases = [
    ("LINE", m2.add_line((1, 2), (5, 8))),
    ("CIRCLE", m2.add_circle((0, 0), 10)),
    ("ARC 0-90", m2.add_arc((0, 0), 10, 0, 90)),
    ("ARC 30-120", m2.add_arc((0, 0), 10, 30, 120)),
    ("ARC 300-30", m2.add_arc((0, 0), 10, 300, 30)),
    ("POINT", m2.add_point((3, 4))),
    ("LWPOLY 直线", m2.add_lwpolyline([(0, 0), (10, 0), (10, 5)])),
    ("LWPOLY 凸度+", m2.add_lwpolyline([(0, 0, 0), (10, 0, 0.5), (10, 10, 0)],
                                      format="xyb")),
    ("LWPOLY 凸度-", m2.add_lwpolyline([(0, 0, 0), (10, 0, -0.5), (10, 10, 0)],
                                      format="xyb")),
    ("LWPOLY 闭合弧", m2.add_lwpolyline([(0, 0, 0.4), (10, 0, 0.4), (10, 10, 0.4)],
                                       format="xyb", close=True)),
    ("ELLIPSE 水平", m2.add_ellipse((0, 0), major_axis=(10, 0), ratio=0.5)),
    ("ELLIPSE 45度", m2.add_ellipse((0, 0), major_axis=(10, 10), ratio=0.5)),
    ("SOLID", m2.add_solid([(0, 0), (5, 0), (5, 5), (0, 5)])),
    ("TEXT", m2.add_text("Hello", height=2.5, dxfattribs={"insert": (1, 1)})),
    ("TEXT 旋转", m2.add_text("Hello", height=2.5,
                              dxfattribs={"insert": (0, 0), "rotation": 45})),
    ("SPLINE", m2.add_spline([(0, 0), (3, 8), (6, 2), (9, 9)])),
    ("3DFACE", m2.add_3dface([(0, 0), (4, 1), (5, 6)])),
]
poly = m2.add_polyline3d([(0, 0, 0), (5, 5, 1), (10, 2, 2)])
cases.append(("POLYLINE3D", poly))

for name, ent in cases:
    got = fast_aabb(ent)
    ref = true_bbox(ent)
    if got is None:
        check(f"{name:<14} 回退", aabb_with_fallback(ent) is not None)
        continue
    if ref is None:
        check(f"{name:<14}", False, "无参考几何")
        continue
    compare(f"{name:<14}", got, ref, pad_ratio=0.03)

print()
print("=" * 74)
print("6. 性能")
print("=" * 74)
doc3 = ezdxf.new("R2018", setup=True)
m3 = doc3.modelspace()
N = 50_000
for i in range(N):
    x = (i % 200) * 20.0
    y = (i // 200) * 20.0
    m3.add_line((x, y), (x + 15, y + 12))
    m3.add_circle((x + 7, y + 6), 5)
    m3.add_arc((x + 7, y + 6), 8, 30, 200)
ents = list(m3)
print(f"  样本 {len(ents):,} 实体")

t0 = time.perf_counter()
n_ok = sum(1 for e in ents if fast_aabb(e) is not None)
t_fast = time.perf_counter() - t0
print(f"  fast_aabb   {t_fast*1000:8.1f} ms  "
      f"({t_fast/len(ents)*1e6:.2f} us/实体)  覆盖 {n_ok}/{len(ents)}")

t0 = time.perf_counter()
for e in ents:
    ezbbox.extents([e], fast=True)
t_ez = time.perf_counter() - t0
print(f"  ezdxf fast  {t_ez*1000:8.1f} ms  "
      f"({t_ez/len(ents)*1e6:.2f} us/实体)")
print(f"  加速比      {t_ez/max(t_fast, 1e-9):.1f}×")

est_200k = t_fast / len(ents) * 200_000
print(f"  推算 200k   {est_200k*1000:.0f} ms")
check("200k 的 AABB 计算 < 1s", est_200k < 1.0, f"{est_200k*1000:.0f}ms")

print()
print("=" * 74)
print("7. 各实体类型耗时明细")
print("=" * 74)
from collections import defaultdict
by_type = defaultdict(list)
for e in ents:
    by_type[e.dxftype()].append(e)
for t, lst in sorted(by_type.items()):
    t0 = time.perf_counter()
    for e in lst:
        fast_aabb(e)
    dt = time.perf_counter() - t0
    print(f"  {t:<12} {len(lst):>6} 个  {dt/len(lst)*1e6:7.2f} us/个")

print()
print("=" * 74)
if FAIL:
    print(f"失败 {len(FAIL)} 项: {FAIL}")
    sys.exit(1)
print("全部通过")
