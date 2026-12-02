"""验证：世界坐标（y 向上）下，QPainterPath.arcTo 的角度映射。

Qt 的 arcTo 角度约定基于「y 向下」坐标系（0°=3点钟，正扫为视觉逆时针）。
我们的 path 存世界坐标（y 向上），因此角度需要翻转。

用 QPainterPath.toSubpathPolygons() 取出真实几何点，与 DXF 圆弧的解析点对比。
"""
import sys
import math
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QGuiApplication, QPainterPath, QTransform

app = QGuiApplication.instance() or QGuiApplication(sys.argv)


def arc_points_via_qt(r, start_deg, sweep_deg):
    p = QPainterPath()
    rect = QRectF(-r, -r, 2 * r, 2 * r)
    p.arcMoveTo(rect, start_deg)
    p.arcTo(rect, start_deg, sweep_deg)
    polys = p.toSubpathPolygons()
    return [(pt.x(), pt.y()) for poly in polys for pt in poly]


def dxf_arc_points(r, a0, a1, n=8):
    a0r, a1r = math.radians(a0), math.radians(a1)
    while a1r <= a0r:
        a1r += math.tau
    return [(r * math.cos(a0r + (a1r - a0r) * i / n),
             r * math.sin(a0r + (a1r - a0r) * i / n)) for i in range(n + 1)]


print("=" * 76)
print("1. Qt arcTo 原始行为（start=0, sweep=90）")
print("=" * 76)
pts = arc_points_via_qt(10, 0, 90)
print(f"  起点 {tuple(round(v,3) for v in pts[0])}")
print(f"  终点 {tuple(round(v,3) for v in pts[-1])}")
print(f"  → Qt 正扫把点送向 y {'负' if pts[-1][1] < 0 else '正'}方向")

print()
print("=" * 76)
print("2. 目标：DXF 圆弧 30°→120°（y 向上，逆时针），r=10")
print("=" * 76)
want = dxf_arc_points(10, 30, 120)
print(f"  起点 {tuple(round(v,3) for v in want[0])}")
print(f"  终点 {tuple(round(v,3) for v in want[-1])}")

print()
print("候选映射：")
candidates = {
    "arcTo(-a1, +span)": (-120, 90),
    "arcTo(-a0, -span)": (-30, -90),
    "arcTo(a0, span)": (30, 90),
    "arcTo(a1, -span)": (120, -90),
}
for label, (start, sweep) in candidates.items():
    got = arc_points_via_qt(10, start, sweep)
    s_ok = abs(got[0][0] - want[0][0]) < 0.5 and abs(got[0][1] - want[0][1]) < 0.5
    e_ok = abs(got[-1][0] - want[-1][0]) < 0.5 and abs(got[-1][1] - want[-1][1]) < 0.5
    mark = "✓ 匹配" if (s_ok and e_ok) else "✗"
    gs = f"({got[0][0]:.2f},{got[0][1]:.2f})"
    ge = f"({got[-1][0]:.2f},{got[-1][1]:.2f})"
    print(f"  {label:<22} 起点 {gs:<18} 终点 {ge:<18} {mark}")

print()
print("=" * 76)
print("3. 用正确映射 start=-a0, sweep=-(a1-a0) 验证多个角度区间")
print("=" * 76)
for a0, a1 in ((0, 90), (30, 120), (300, 30), (90, 180), (0, 360), (200, 340),
               (350, 10), (180, 270)):
    if a1 - a0 >= 360:
        continue
    span = (a1 - a0) % 360
    if span < 1e-9:
        span = 360
    want = dxf_arc_points(10, a0, a1, 24)
    got = arc_points_via_qt(10, -a0, -span)
    max_err = max(min(math.dist(g, w) for w in want) for g in got)
    print(f"  {a0:>4}°→{a1:<4}°  span={span:>5.1f}  最大偏差 {max_err:.4f}  "
          f"{'✓' if max_err < 0.3 else '✗ 需修正'}")

print()
print("=" * 76)
print("4. addEllipse 的起点与方向（用于整圆，方向无关但需确认封闭）")
print("=" * 76)
p = QPainterPath()
p.addEllipse(QPointF(0, 0), 10, 10)
polys = p.toSubpathPolygons()
print(f"  子路径数 {len(polys)}  首点 {polys[0][0]}  末点 {polys[0][-1]}")
print(f"  闭合: {abs(polys[0][0].x() - polys[0][-1].x()) < 1e-9}")

print()
print("=" * 76)
print("5. 变换后视觉方向验证（世界 y 向上 → 屏幕 y 向下）")
print("=" * 76)
tr = QTransform()
tr.scale(1.0, -1.0)          # 只翻转 y
for label, (start, sweep) in (("arcTo(-a1, +span) for 30→120", (-120, 90)),):
    pts = arc_points_via_qt(10, start, sweep)
    screen = [(tr.map(QPointF(x, y)).x(), tr.map(QPointF(x, y)).y()) for x, y in pts]
    print(f"  {label}")
    print(f"    世界坐标起点 {tuple(round(v,2) for v in pts[0])} → 屏幕 {tuple(round(v,2) for v in screen[0])}")
    print(f"    世界坐标终点 {tuple(round(v,2) for v in pts[-1])} → 屏幕 {tuple(round(v,2) for v in screen[-1])}")
    print(f"    屏幕上应为：起点 (8.66,5)→屏幕 (8.66,-5)，终点 (-5,8.66)→屏幕 (-5,-8.66)")
