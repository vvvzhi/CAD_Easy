"""验证：几何直接写入目标 path，能否省掉「每实体建 path + addPath」。

现状（pipeline.fill_tile）：
    path = geom_to_path(ent)      # QPainterPath() + moveTo + lineTo  = 3 次调用 + 1 次构造
    cur  = buckets[style].get()   # 已存在
    cur.addPath(path)             # 再 1 次调用
→ 每实体约 15µs（100k = 1.5s）

候选：
    cur.moveTo(x0,y0); cur.lineTo(x1,y1)   # 2 次调用，无构造、无 addPath
    cur.addEllipse(rect)                   # 1 次调用
    cur.arcMoveTo(...); cur.arcTo(...)     # 2 次调用

若差异显著，瓦片构建可省掉一半以上的时间，且语义完全不变。
"""
import sys
import time

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QGuiApplication, QPainterPath, QPolygonF

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

N = 100_000
pts = [(float(i % 400) * 50.0, float(i // 400) * 50.0) for i in range(N)]


def bench(label, fn):
    t0 = time.perf_counter()
    r = fn()
    ms = (time.perf_counter() - t0) * 1000
    print(f"  {label:46s} {ms:8.1f} ms  ({ms*1000/N:5.2f} µs/实体)")
    return r, ms


print("=" * 78)
print(f"直线 {N:,} 条，合并进同一 style 桶")
print("=" * 78)

def a_per_entity():
    dst = QPainterPath()
    for x, y in pts:
        p = QPainterPath()
        p.moveTo(x, y)
        p.lineTo(x + 40.0, y + 40.0)
        dst.addPath(p)
    return dst

def b_direct():
    dst = QPainterPath()
    mv, ln = dst.moveTo, dst.lineTo
    for x, y in pts:
        mv(x, y)
        ln(x + 40.0, y + 40.0)
    return dst

def c_direct_cached_attr():
    """再省掉方法查找：属性查找在循环外，同 b。检验 b 的稳定性。"""
    dst = QPainterPath()
    mv, ln = dst.moveTo, dst.lineTo
    x2 = 40.0
    for x, y in pts:
        mv(x, y)
        ln(x + x2, y + x2)
    return dst

pa, ta = bench("A 每实体建 path + addPath（现状）", a_per_entity)
pb, tb = bench("B 直接 moveTo/lineTo 到目标 path", b_direct)
pc, tc = bench("C 同 B（重复测量）", c_direct_cached_attr)

print(f"\n  B 相对 A 加速 {ta/tb:.2f}×")
print(f"  A 元素数 {pa.elementCount():,}   B 元素数 {pb.elementCount():,}  "
      f"C 元素数 {pc.elementCount():,}")
assert pa.elementCount() == pb.elementCount(), "元素数必须一致，否则几何不同"

print()
print("=" * 78)
print(f"圆 {N//4:,} 个（半径 15）")
print("=" * 78)
NC = N // 4
cpts = pts[:NC]

def a_circle():
    dst = QPainterPath()
    for x, y in cpts:
        p = QPainterPath()
        p.addEllipse(QPointF(x, y), 15.0, 15.0)
        dst.addPath(p)
    return dst

def b_circle():
    dst = QPainterPath()
    add = dst.addEllipse
    for x, y in cpts:
        add(QPointF(x, y), 15.0, 15.0)
    return dst

def b_circle_rect():
    dst = QPainterPath()
    add = dst.addEllipse
    for x, y in cpts:
        add(QRectF(x - 15.0, y - 15.0, 30.0, 30.0))
    return dst

ca, tca = bench("A 每实体 addEllipse + addPath（现状）", a_circle)
cb, tcb = bench("B 直接 addEllipse(QPointF) 到目标", b_circle)
cc, tcc = bench("C 直接 addEllipse(QRectF) 到目标", b_circle_rect)
print(f"\n  B 相对 A 加速 {tca/tcb:.2f}×   C 相对 A {tca/tcc:.2f}×")
print(f"  元素数 A {ca.elementCount():,}  B {cb.elementCount():,}  C {cc.elementCount():,}")

print()
print("=" * 78)
print("方法查找开销单独量化（不含绘图）")
print("=" * 78)
dst = QPainterPath()
t0 = time.perf_counter()
for _ in range(N):
    m = dst.moveTo
attr_ms = (time.perf_counter() - t0) * 1000
print(f"  {'N 次属性查找（循环内）':46s} {attr_ms:8.1f} ms  "
      f"({attr_ms*1000/N:5.2f} µs/次)")

print()
print("=" * 78)
print("对照：QPolygonF 批量（函数式 API 是否更快）")
print("=" * 78)
def poly_batch():
    dst = QPainterPath()
    poly = QPolygonF([QPointF(x, y) for x, y in pts])
    dst.addPolygon(poly)
    return dst
_, tp = bench("构造 QPolygonF + addPolygon", poly_batch)
