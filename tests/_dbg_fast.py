"""定位 attr 散列的偏差：直接对比前几个实体的原始标签与解析结果。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
import ezdxf

import tests._probe_fastreader2 as F

OUT = Path(r"D:\opencode\CAD_Easy\tests\_dbg_fast.dxf")
F.OUT = OUT
F.build_file(2000)

P = F.parse_section(OUT)
print(f"实体 {P['n_ent']:,}")
codes, ent_id, raw, vpos, vlen = (P["codes"], P["ent_id"], P["raw"],
                                  P["vpos"], P["vlen"])

# 打印前 3 个实体的所有标签
for e in range(3):
    rows = np.flatnonzero(ent_id == e)
    print(f"\n--- 实体 {e} ({P['typ'][e]}) 标签 {rows.size} 行 ---")
    for r in rows:
        s = bytes(raw[vpos[r]:vpos[r] + vlen[r]]).decode("latin-1")
        print(f"   {codes[r]:4d}  {s!r}")

print("\n--- 组码 11 的所有行（前 5） ---")
rows11 = np.flatnonzero(codes == 11)
print(f"共 {rows11.size} 行")
for r in rows11[:5]:
    s = bytes(raw[vpos[r]:vpos[r] + vlen[r]]).decode("latin-1")
    print(f"   实体 {ent_id[r]:5d}  {s!r}")

print("\n--- 组码 10 的所有行（前 5） ---")
rows10 = np.flatnonzero(codes == 10)
print(f"共 {rows10.size} 行")
for r in rows10[:5]:
    s = bytes(raw[vpos[r]:vpos[r] + vlen[r]]).decode("latin-1")
    print(f"   实体 {ent_id[r]:5d}  {s!r}")

# attr 结果
a11 = F.attr(P, 11, 26, np.float64)
print(f"\nattr(11)[:6] = {a11[:6]}")
a10 = F.attr(P, 10, 26, np.float64)
print(f"attr(10)[:6] = {a10[:6]}")
print(f"attr(20)[:6] = {F.attr(P, 20, 26, np.float64)[:6]}")
print(f"attr(21)[:6] = {F.attr(P, 21, 26, np.float64)[:6]}")

doc = ezdxf.readfile(str(OUT))
for i, e in enumerate(doc.modelspace()):
    if i >= 3:
        break
    print(f"\nezdxf 实体 {i} {e.dxftype()}")
    for k in ("start", "end", "center", "radius"):
        if e.dxf.hasattr(k):
            print(f"   {k} = {e.dxf.get(k)}")

OUT.unlink(missing_ok=True)
