"""瓶颈诊断：建索引慢 1.2s / 16000 实体，问题在哪？

嫌疑点：
  1. ezdxf.bbox.extents(fast=True) 每个实体踢一次
  2. 大量 Python 对象构造（EntityRecord、str 转换）
  3. ezdxf modelspace 迭代本身
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ezdxf
from ezdxf import bbox as ezbbox

N = 16000

print("构造测试文档 ...")
doc = ezdxf.new("R2018", setup=True)
msp = doc.modelspace()
for i in range(N // 2):
    x = (i % 100) * 10.0
    y = (i // 100) * 10.0
    msp.add_line((x, y), (x + 8, y + 8))
    msp.add_circle((x + 4, y + 4), 3)
print(f"实体 {len(msp)}")

import gc
gc.collect()

print()
print("A. 纯迭代 modelspace")
t0 = time.perf_counter()
n = 0
for e in msp:
    n += 1
print(f"  {n} 实体: {(time.perf_counter()-t0)*1000:.1f} ms")

print()
print("B. 迭代 + dxftype()")
t0 = time.perf_counter()
for e in msp:
    t = e.dxftype()
print(f"  {(time.perf_counter()-t0)*1000:.1f} ms")

print()
print("C. 迭代 + dxf.get 属性")
t0 = time.perf_counter()
for e in msp:
    d = e.dxf
    hr = d.get("handle", "")
    ly = str(d.get("layer", "0"))
    co = int(d.get("color", 256))
    lt = str(d.get("linetype", "BYLAYER"))
    lw = int(d.get("lineweight", -1))
print(f"  {(time.perf_counter()-t0)*1000:.1f} ms")

print()
print("D. 迭代 + bbox.extents(fast=True)")
t0 = time.perf_counter()
cnt = 0
for e in msp:
    try:
        box = ezbbox.extents([e], fast=True)
        if box.has_data:
            cnt += 1
    except Exception:
        pass
print(f"  {cnt}: {(time.perf_counter()-t0)*1000:.1f} ms  "
      f"({(time.perf_counter()-t0)/max(cnt,1)*1e6:.0f} us/实体)")
