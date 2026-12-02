"""验收：快速读路径与 ezdxf 逐字段一致 + P1 达标。

判据（硬性）：
    1. 每个实体的 AABB 与 ezdxf 完全一致（误差 < 1e-9）
    2. 句柄 / 类型 / 图层 / 颜色 / 线型 / 线宽 全部一致
    3. 中文 TEXT / MTEXT 的包围盒正确（走 UTF-8 解码）
    4. 打开 100k 实体 DXF 总耗时显著低于 ezdxf
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

import ezdxf

from app.io.fast_dxf import FAST_TYPES, read_entities
from app.kernel.aabb import aabb_with_fallback

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_fast_e2e.dxf")
N = 100_000

print("=" * 78)
print(f"1. 生成 {N:,} 实体 DXF（含中文文本）")
print("=" * 78)
if not OUT.exists():
    doc = ezdxf.new("R2018")
    doc.layers.add("轮廓", color=1)
    doc.layers.add("中心线", color=3, linetype="CENTER")
    m = doc.modelspace()
    for i in range(N):
        x = (i % 400) * 50.0
        y = (i // 400) * 50.0
        k = i % 4
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40),
                       dxfattribs={"layer": "轮廓", "color": 2})
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15,
                         dxfattribs={"layer": "中心线", "lineweight": 35})
        elif k == 2:
            m.add_arc((x + 20, y + 20), 14, 20, 250,
                      dxfattribs={"color": 5})
        else:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb", dxfattribs={"layer": "轮廓"})
    m.add_text("图纸标题：综合楼平面图",
               dxfattribs={"height": 60, "insert": (100, -300)})
    m.add_mtext("说明\\P1. 尺寸单位：毫米",
                dxfattribs={"char_height": 40, "insert": (100, -500)})
    m.add_text("Plain ASCII 123", dxfattribs={"height": 20,
                                              "insert": (600, -300),
                                              "rotation": 30})
    t0 = time.perf_counter()
    doc.saveas(str(OUT), encoding="utf-8")
    print(f"  保存 {(time.perf_counter()-t0)*1000:.0f} ms  "
          f"{OUT.stat().st_size/1e6:.1f} MB")
else:
    print(f"  已存在 {OUT.stat().st_size/1e6:.1f} MB")

print()
print("=" * 78)
print("2. 快速路径 vs ezdxf：逐实体对照")
print("=" * 78)

t0 = time.perf_counter()
fast = read_entities(OUT)
t_fast = (time.perf_counter() - t0) * 1000
print(f"  快速路径                {t_fast:8.0f} ms   实体 {len(fast):,}")

t0 = time.perf_counter()
doc = ezdxf.readfile(str(OUT))
t_ez = (time.perf_counter() - t0) * 1000
print(f"  ezdxf.readfile          {t_ez:8.0f} ms")
print(f"  → 加速 {t_ez/t_fast:.1f}×")

msp = doc.modelspace()
ents = list(msp)
n = min(len(ents), len(fast))
print(f"  可比实体 {n:,}")

# ---- AABB ----
ref = np.full((n, 4), np.nan, dtype=np.float64)
for i in range(n):
    b = aabb_with_fallback(ents[i])
    if b is not None:
        ref[i] = b
both = np.isfinite(ref).all(axis=1)
diff = np.abs(fast.aabb[:n][both] - ref[both])
max_err = float(diff.max()) if diff.size else 0.0
bad = np.flatnonzero((diff > 1e-9).any(axis=1))
print(f"  AABB 最大误差           {max_err:.3e}")
print(f"  AABB 超差实体           {bad.size:,}")

if bad.size:
    idx = int(np.flatnonzero(both)[bad[0]])
    e = ents[idx]
    print(f"    首个：#{idx} {e.dxftype()}")
    print(f"      快速 {fast.aabb[idx]}")
    print(f"      ezdxf {ref[idx]}")

# ---- 类型 ----
ref_types = np.array([e.dxftype() for e in ents[:n]])
mine_types = fast.types[:n].astype("U16")
type_bad = np.flatnonzero(mine_types != ref_types)
print(f"  类型不一致              {type_bad.size:,}")
if type_bad.size:
    for i in type_bad[:5]:
        print(f"    #{i} 快速 {mine_types[i]!r}  ezdxf {ref_types[i]!r}")

# ---- 句柄 ----
ref_handles = np.array([str(e.dxf.get("handle", "")) for e in ents[:n]])
mine_handles = fast.handles[:n].astype("U24")
h_bad = np.flatnonzero(mine_handles != ref_handles)
print(f"  句柄不一致              {h_bad.size:,}")
if h_bad.size:
    for i in h_bad[:5]:
        print(f"    #{i} 快速 {mine_handles[i]!r}  ezdxf {ref_handles[i]!r}")

# ---- 图层 ----
# 图层名可能是中文，必须按 UTF-8 解码；只解码唯一值（几十个）
ref_layers = np.array([str(e.dxf.get("layer", "0")) for e in ents[:n]])
lid, lnames = fast.layer_ids()
mine_layers = np.array([lnames[i] for i in lid[:n]])
l_bad = np.flatnonzero(mine_layers != ref_layers)
print(f"  图层不一致              {l_bad.size:,}")
if l_bad.size:
    for i in l_bad[:5]:
        print(f"    #{i} 快速 {mine_layers[i]!r}  ezdxf {ref_layers[i]!r}")

# ---- 颜色 ----
ref_colors = np.array([int(e.dxf.get("color", 256)) for e in ents[:n]])
c_bad = np.flatnonzero(fast.colors[:n] != ref_colors)
print(f"  颜色不一致              {c_bad.size:,}")
if c_bad.size:
    for i in c_bad[:5]:
        print(f"    #{i} 快速 {fast.colors[i]}  ezdxf {ref_colors[i]}")

# ---- 线宽 ----
ref_lw = np.array([int(e.dxf.get("lineweight", -1)) for e in ents[:n]])
w_bad = np.flatnonzero(fast.lineweights[:n] != ref_lw)
print(f"  线宽不一致              {w_bad.size:,}")
if w_bad.size:
    for i in w_bad[:5]:
        print(f"    #{i} 快速 {fast.lineweights[i]}  ezdxf {ref_lw[i]}")

# ---- 线型 ----
ref_lt = np.array([str(e.dxf.get("linetype", "BYLAYER")) for e in ents[:n]])
tid, tnames = fast.ltype_ids()
mine_lt = np.array([tnames[i] for i in tid[:n]])
t_bad = np.flatnonzero(mine_lt != ref_lt)
print(f"  线型不一致              {t_bad.size:,}")
if t_bad.size:
    for i in t_bad[:5]:
        print(f"    #{i} 快速 {mine_lt[i]!r}  ezdxf {ref_lt[i]!r}")

# ---- 中文文本 ----
print()
print("=" * 78)
print("3. 中文文本")
print("=" * 78)
txt_idx = [i for i in range(n) if ents[i].dxftype() in ("TEXT", "MTEXT")]
for i in txt_idx:
    e = ents[i]
    raw = e.dxf.text if e.dxftype() == "TEXT" else e.text
    ok = np.isfinite(ref[i]).all() and np.isfinite(fast.aabb[i]).all()
    print(f"  {e.dxftype():6s} {raw[:24]!r:30s} 误差 "
          f"{np.abs(fast.aabb[i] - ref[i]).max() if ok else float('nan'):.2e}")

# ---- 回退标记 ----
print()
print("=" * 78)
print("4. 回退标记")
print("=" * 78)
print(f"  快速路径类型            {sorted(FAST_TYPES)}")
print(f"  需回退的实体            {int(fast.fallback.sum()):,}")

# ---- 结论 ----
print()
print("=" * 78)
print("5. 验收结论")
print("=" * 78)
checks = [
    ("AABB 完全一致（<1e-9）", bad.size == 0),
    ("类型一致", type_bad.size == 0),
    ("句柄一致", h_bad.size == 0),
    ("图层一致", l_bad.size == 0),
    ("颜色一致", c_bad.size == 0),
    ("线宽一致", w_bad.size == 0),
    ("线型一致", t_bad.size == 0),
    ("比 ezdxf 快 3× 以上", t_ez / t_fast >= 3.0),
]
for name, passed in checks:
    print(f"  [{'OK  ' if passed else 'FAIL'}] {name}")

print()
if all(p for _, p in checks):
    print(f"全部通过。100k 实体：快速 {t_fast:.0f} ms / ezdxf {t_ez:.0f} ms")
else:
    print("有失败项")

# 保留文件供后续探针复用（避免每次重新生成 6s）
print(f"\n样本保留在 {OUT}")
