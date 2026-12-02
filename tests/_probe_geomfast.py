"""两段式加载的可行性：快速索引 + ezdxf 惰性几何。

问题：渲染需要 `doc.get_entity(handle)` 返回 ezdxf 实体对象来生成 QPainterPath。
      快速路径只给了索引（AABB/属性），没有实体对象。

方案 A（纯替换）：自己实现 geom_to_path，从快速数组直接建 QPainterPath。
    优点：完全不碰 ezdxf 加载
    缺点：需重写 8 种实体的几何构造 + 块/标注展开（大工程）

方案 B（两段式）：先用快速路径出索引 → 立刻可显示瓦片占位；
    后台线程再 ezdxf.readfile 补全几何，完成后无缝切换。
    优点：首帧极快，改动小
    缺点：需要异步状态机；首帧是精度的折中

方案 C（几何缓存）：首次打开后把 QPainterPath 几何序列化到磁盘，
    二次打开直接读二进制，跳过两者。
    优点：热路径极快（<100ms）
    缺点：首次仍慢

先量化 A 的可行边界：用快速数组直接建 QPainterPath 的成本。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QGuiApplication, QPainterPath

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app.io.fast_dxf import read_entities, parse_entities_section, gather, attr

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_geom.dxf")
print("=" * 76)

# 复用已有文件
src = Path(r"D:\opencode\CAD_Easy\tests\_out_fast_e2e.dxf")
if src.exists():
    OUT = src
    print(f"使用已有文件 {OUT.stat().st_size/1e6:.1f} MB")
else:
    import ezdxf
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    for i in range(60_000):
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

print("=" * 76)

t0 = time.perf_counter()
F = read_entities(OUT)
t_read = (time.perf_counter() - t0) * 1000
n = len(F)
print(f"快速读取              {t_read:8.0f} ms   {n:,} 实体")

ts = parse_entities_section(OUT)
typ = ts.typ
is_line = typ == b"LINE"
is_circ = typ == b"CIRCLE"
is_arc = typ == b"ARC"
is_lwp = typ == b"LWPOLYLINE"
print(f"  LINE {is_line.sum():,}  CIRCLE {is_circ.sum():,}  "
      f"ARC {is_arc.sum():,}  LWPOLYLINE {is_lwp.sum():,}")

# 取几何参数
x10 = attr(ts, 10, np.float64)
y20 = attr(ts, 20, np.float64)
x11 = attr(ts, 11, np.float64)
y21 = attr(ts, 21, np.float64)
r40 = attr(ts, 40, np.float64)
a0 = attr(ts, 50, np.float64)
a1 = attr(ts, 51, np.float64)

print()
print("=" * 76)
print("方案 A：直接从快速数组建 QPainterPath")
print("=" * 76)


def build_paths():
    path = QPainterPath()
    mv, ln = path.moveTo, path.lineTo
    add_ellipse = path.addEllipse
    am, at = path.arcMoveTo, path.arcTo

    # LINE
    for i in np.flatnonzero(is_line).tolist():
        mv(x10[i], y20[i])
        ln(x11[i], y21[i])

    # CIRCLE
    for i in np.flatnonzero(is_circ).tolist():
        r = r40[i]
        add_ellipse(QRectF(x10[i] - r, y20[i] - r, r + r, r + r))

    # ARC（Qt 角度约定：y 向下，需要翻转）
    for i in np.flatnonzero(is_arc).tolist():
        r = r40[i]
        rect = QRectF(x10[i] - r, y20[i] - r, r + r, r + r)
        span = (a1[i] - a0[i]) % 360.0
        am(rect, -a0[i])
        at(rect, -a0[i], -span)
    return path


t0 = time.perf_counter()
p = build_paths()
t_build = (time.perf_counter() - t0) * 1000
print(f"  建 path（LINE+CIRCLE+ARC）  {t_build:8.0f} ms   "
      f"元素 {p.elementCount():,}")

# 与 ezdxf 路径对照（只比元素数，验证几何数量一致）
print()
print("=" * 76)
print("对照：ezdxf 走 geom_to_path")
print("=" * 76)

import ezdxf
from app.kernel.document import Document
from app.render.builder import GeometryBuilder

t0 = time.perf_counter()
doc = ezdxf.readfile(str(OUT))
t_load = (time.perf_counter() - t0) * 1000
print(f"  ezdxf.readfile              {t_load:8.0f} ms")

d = Document.open(OUT)
builder = GeometryBuilder()
builder.set_scale(1.0)
t0 = time.perf_counter()
count = 0
total_el = 0
for i in range(len(d.registry)):
    ent = d.get_entity(d.registry.handle_of(i))
    if ent is None:
        continue
    qp = d.geom_to_path(ent, builder)
    if qp is not None:
        count += 1
        total_el += qp.elementCount()
t_ezpath = (time.perf_counter() - t0) * 1000
print(f"  geom_to_path ×{count:,}      {t_ezpath:8.0f} ms   元素 {total_el:,}")

print()
print("=" * 76)
print("结论")
print("=" * 76)
print(f"  快速读取                 {t_read:7.0f} ms")
print(f"  快速建 path              {t_build:7.0f} ms")
print(f"  ── 方案 A 合计           {t_read+t_build:7.0f} ms")
print()
print(f"  ezdxf 读取               {t_load:7.0f} ms")
print(f"  ezdxf 建 path            {t_ezpath:7.0f} ms")
print(f"  ── 现状合计              {t_load+t_ezpath:7.0f} ms")
print()
print(f"  方案 A 加速              {(t_load+t_ezpath)/(t_read+t_build):5.1f}×")
print(f"  其中「解析」段加速        {t_load/t_read:5.1f}×")
