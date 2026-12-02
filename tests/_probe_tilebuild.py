"""拆解瓦片构建 1.8s：是实体查找慢、还是 QPainterPath 构造慢、还是几何类型判断慢。

决定 P1 方案前必须知道：这部分能否被压缩到可接受范围。
若 QPainterPath 构造是主成本，则任何"缓存 Drawing"方案都救不了首帧；
若实体查找/类型分派是主成本，则改用扁平几何数组可大幅降低。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtGui import QGuiApplication, QPainterPath
from PySide6.QtCore import QPointF

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

import ezdxf
from app.kernel.aabb import aabb_with_fallback
from app.render.builder import GeometryBuilder

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_tb.dxf")
N = 60_000


def build_file():
    if OUT.exists():
        return
    print(f"生成 {N:,} 实体 ...")
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    for i in range(N):
        x = (i % 400) * 50.0
        y = (i // 400) * 50.0
        k = i % 4
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40))
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15)
        elif k == 2:
            m.add_arc((x + 20, y + 20), 14, 20, 250)
        else:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb")
    doc.saveas(str(OUT), encoding="utf-8")


print("=" * 74)
build_file()
print(f"文件 {OUT.stat().st_size/1e6:.1f} MB   {N:,} 实体")
print("=" * 74)

doc = ezdxf.readfile(str(OUT))
msp = doc.modelspace()

# 收集实体引用（模拟 registry 的行 → 实体）
ents = list(msp)
print(f"实体引用 {len(ents):,}")

handles = [str(e.dxf.get("handle", "")) for e in ents]
entitydb = doc.entitydb
builder = GeometryBuilder()
builder.set_scale(1.0)


def t(label, fn):
    t0 = time.perf_counter()
    r = fn()
    ms = (time.perf_counter() - t0) * 1000
    print(f"  {label:44s} {ms:8.0f} ms   ({ms*1000/max(len(ents),1):5.2f} µs/实体)")
    return r, ms


print("\n[1] 实体查找")
ents2, _ = t("entitydb.get(handle) ×N",
             lambda: [entitydb.get(h) for h in handles])

print("\n[2] 类型分派")
def dispatch():
    out = []
    for e in ents:
        out.append(e.dxftype())
    return out
types, _ = t("ent.dxftype() ×N", dispatch)
from collections import Counter
print(f"      类型分布 {dict(Counter(types))}")

print("\n[3] 属性访问（各类型）")
def access_all():
    for e in ents:
        tt = e.dxftype()
        d = e.dxf
        if tt == "LINE":
            _ = d.start, d.end
        elif tt == "CIRCLE":
            _ = d.center, d.radius
        elif tt == "ARC":
            _ = d.center, d.radius, d.start_angle, d.end_angle
        elif tt == "LWPOLYLINE":
            _ = e.get_points("xyb"), e.closed
_, _ = t("属性访问 ×N", access_all)

print("\n[4] QPainterPath 构造（按类型，纯净成本）")
def path_lines():
    out = []
    for i in range(20_000):
        p = QPainterPath()
        p.moveTo(0.0, 0.0)
        p.lineTo(40.0, 40.0)
        out.append(p)
    return out
_, ms = t("20k × (moveTo+lineTo)", path_lines)
print(f"      → 外推 100k 直线 QPainterPath ≈ {ms*5:.0f} ms")

def path_arcs():
    out = []
    for i in range(20_000):
        p = QPainterPath()
        p.arcMoveTo(0.0, 0.0, 30.0, 30.0, -20.0)
        p.arcTo(0.0, 0.0, 30.0, 30.0, -20.0, -230.0)
        out.append(p)
    return out
_, ms2 = t("20k × arcTo(弧)", path_arcs)
print(f"      → 外推 100k 弧 QPainterPath ≈ {ms2*5:.0f} ms")

print("\n[5] 完整 geom_to_path（含查找+分派+构造）")
from app.kernel.document import Document
d = Document.open(OUT)
t0 = time.perf_counter()
n = 0
for h in handles:
    e = d.get_entity(h)
    if e is None:
        continue
    p = d.geom_to_path(e, builder)
    if p is not None and not p.isEmpty():
        n += 1
ms3 = (time.perf_counter() - t0) * 1000
print(f"  {'geom_to_path ×N':44s} {ms3:8.0f} ms   ({ms3*1000/len(handles):5.2f} µs/实体)")
print(f"      产出 {n:,} 个非空 path")

print("\n[6] 瓦片构建全量（对照）")
from app.render.pipeline import TileGrid
g = TileGrid()
t0 = time.perf_counter()
g.build(d, builder)
ms4 = (time.perf_counter() - t0) * 1000
print(f"  {'TileGrid.build':44s} {ms4:8.0f} ms   实体 {len(d.registry):,}")
print(f"      几何段 {g.build_ms:.0f} ms + 点转换 {g.points_ms:.0f} ms")

print("\n" + "=" * 74)
print("结论参考")
print("=" * 74)
print(f"  QPainterPath 构造下限（100k 混合）  ≈ {(ms*5 + ms2*5)/2:.0f} ms")
print(f"  实际 geom_to_path（100k）           ≈ {ms3*1000/len(handles)*100000:.0f} ms")
print(f"  → 构造之外的额外开销占比            "
      f"{(1 - ((ms*5+ms2*5)/2)/(ms3*1000/len(handles)*100000))*100:.0f}%")

for p in (OUT,):
    p.unlink(missing_ok=True)
