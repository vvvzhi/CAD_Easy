"""探测 P1 热路径方案的可行性与成本。

问题：ezdxf 冷解析 100k 实体 ≈ 7.5s，规格 P1 要求「已缓存」时 ≤3s。
本探针量化三条可序列化路线的读盘成本：

  A. pickle(Drawing)                 —— 整棵对象树（含 entitydb / 块 / 表）
  B. 纯几何二进制（类型+参数+AABB）   —— 自建紧凑格式，用 numpy 读
  C. 只 pickle 索引结构               —— registry + spatial + aabb

若能拿准 A 的成本，热路径可以直接「读缓存 → 恢复 Drawing」，无需重写解析器。
"""
import os
import pickle
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

import ezdxf
from app.kernel.aabb import aabb_with_fallback

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_hot.dxf")
CACHE = Path(str(OUT) + ".pkl")
N = int(os.environ.get("HOT_N", "100000"))


def build_file():
    if OUT.exists():
        return
    print(f"生成 {N:,} 实体 DXF ...")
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
    m.add_text("图纸标题：综合楼平面图", dxfattribs={"height": 60, "insert": (100, -300)})
    t0 = time.perf_counter()
    doc.saveas(str(OUT), encoding="utf-8")
    print(f"  保存 {(time.perf_counter()-t0)*1000:8.0f} ms  "
          f"{OUT.stat().st_size/1e6:.1f} MB")


def timed(label, fn):
    t0 = time.perf_counter()
    r = fn()
    ms = (time.perf_counter() - t0) * 1000
    print(f"  {label:38s} {ms:8.0f} ms")
    return r, ms


print("=" * 76)
build_file()
print(f"文件 {OUT.stat().st_size/1e6:.1f} MB   实体 {N:,}")
print("=" * 76)

# ---------------------------------------------------------------- 冷路径基线
print("\n[冷] ezdxf.readfile")
doc, cold_parse = timed("readfile", lambda: ezdxf.readfile(str(OUT)))
msp = doc.modelspace()

print("\n[冷] 遍历 + aabb")
def scan(d):
    boxes, recs = [], []
    for ent in d.modelspace():
        b = aabb_with_fallback(ent)
        if b is None:
            continue
        dd = ent.dxf
        boxes.append(b)
        recs.append((str(dd.get("handle", "")), ent.dxftype(),
                     str(dd.get("layer", "0")), int(dd.get("color", 256)),
                     str(dd.get("linetype", "BYLAYER")),
                     int(dd.get("lineweight", -1))))
    return boxes, recs

(boxes, recs), cold_scan = timed("遍历+aabb", lambda: scan(doc))

# ---------------------------------------------------------------- A: pickle Drawing
print("\n[A] pickle(Drawing)")
t0 = time.perf_counter()
with open(CACHE, "wb") as f:
    pickle.dump(doc, f, protocol=pickle.HIGHEST_PROTOCOL)
t_dump = (time.perf_counter() - t0) * 1000
print(f"  {'dump':38s} {t_dump:8.0f} ms  {CACHE.stat().st_size/1e6:.1f} MB")

def load_pkl():
    with open(CACHE, "rb") as f:
        return pickle.load(f)

try:
    d2, t_load = timed("load", load_pkl)
    n2 = len(d2.modelspace())
    print(f"  {'实体数校验':38s} {n2:8,}")
    # 校验属性完好
    ok = True
    for i, ent in enumerate(d2.modelspace()):
        if i > 200:
            break
        _ = ent.dxftype()
    _, hot_scan = timed("load 后再遍历+aabb", lambda: scan(d2))
    print(f"  → 热路径总耗时 = load + scan = {t_load+hot_scan:8.0f} ms")
except Exception as e:
    print(f"  load 失败: {type(e).__name__}: {e}")
    t_load = hot_scan = float("nan")

# ---------------------------------------------------------------- B: 纯几何二进制
print("\n[B] 纯几何二进制（numpy .npz，仅 AABB + 元数据）")
GEOM = Path(str(OUT) + ".geom.npz")
arr = np.array(boxes, dtype=np.float64)
types = np.array([r[1] for r in recs])
layers = np.array([r[2] for r in recs])
handles = np.array([r[0] for r in recs])
colors = np.array([r[3] for r in recs], dtype=np.int32)
lw = np.array([r[5] for r in recs], dtype=np.int32)

t0 = time.perf_counter()
np.savez(GEOM, aabb=arr, types=types, layers=layers,
         handles=handles, colors=colors, lw=lw)
t_b = (time.perf_counter() - t0) * 1000
print(f"  {'dump':38s} {t_b:8.0f} ms  {GEOM.stat().st_size/1e6:.1f} MB")

def load_geom():
    return np.load(GEOM, allow_pickle=False)

z, t_bload = timed("load", load_geom)
_, t_baccess = timed("访问全部数组", lambda: [z[k] for k in z.files])
print(f"  → 热路径（索引部分）= {t_bload+t_baccess:8.0f} ms  "
      f"（但几何仍需 ezdxf 才能渲染）")

# ---------------------------------------------------------------- 对照
print("\n" + "=" * 76)
print("对照（100k 实体）")
print("=" * 76)
print(f"  冷解析 ezdxf                     {cold_parse:8.0f} ms")
print(f"  冷 遍历+aabb                     {cold_scan:8.0f} ms")
print(f"  冷 合计（不含瓦片）              {cold_parse+cold_scan:8.0f} ms")
print(f"  A 热路径（pickle）               {t_load+hot_scan:8.0f} ms")
print(f"  B 热路径（仅索引）               {t_bload+t_baccess:8.0f} ms")
print()
print(f"  A 相对冷路径加速                 {cold_parse/max(t_load,1e-9):5.1f}× （解析段）")

for p in (OUT, CACHE, GEOM):
    p.unlink(missing_ok=True)
