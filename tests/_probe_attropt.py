"""优化 attr 的组码查找：一次分组，替代 12 次全表扫描。

现状：attr(P, code) 每次 np.flatnonzero(codes == code)
    codes 有 1.25M 行，12 个组码 = 15M 次比较。
    单次 flatnonzero ≈ 20ms，12 次 ≈ 240ms —— 但实际光 attr 就花了 450ms。

改为：一次 np.argsort(codes, stable) 把行按组码排好，
    再用 searchsorted 得到每个组码的区间，后续取用只需切片。
    排序 1.25M int32 ≈ 90ms，一次性成本。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

import tests._probe_fastreader2 as F

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_grp.dxf")
F.OUT = OUT
F.build_file(100_000)
print(f"文件 {OUT.stat().st_size/1e6:.1f} MB\n")

P = F.parse_section(OUT)
codes = P["codes"]
print(f"标签行 {codes.size:,}   实体 {P['n_ent']:,}\n")

print("=" * 70)
print("A. 现状：每个组码一次 flatnonzero")
print("=" * 70)
CODES = (5, 8, 62, 6, 370, 10, 20, 11, 21, 40, 50, 51, 1, 3, 42, 70, 72, 73, 71)
t0 = time.perf_counter()
idx_a = {}
for c in CODES:
    idx_a[c] = np.flatnonzero(codes == c)
t_a = (time.perf_counter() - t0) * 1000
print(f"  {len(CODES)} 个组码             {t_a:8.1f} ms")
print(f"  合计命中行 {sum(v.size for v in idx_a.values()):,}")

print()
print("=" * 70)
print("B. 分组索引：一次 argsort + searchsorted")
print("=" * 70)


class CodeIndex:
    """组码 → 行号区间（一次排序，O(1) 查询）。"""

    def __init__(self, codes: np.ndarray):
        # codes 只有约 100 种不同值，用计数排序比 argsort 快得多
        uniq, inv = np.unique(codes, return_inverse=True)
        counts = np.bincount(inv, minlength=uniq.size)
        order = np.argsort(inv, kind="stable")
        starts = np.concatenate(([0], np.cumsum(counts)[:-1]))
        self.uniq = uniq
        self.starts = starts
        self.counts = counts
        self.order = order
        self._lut = {int(c): i for i, c in enumerate(uniq.tolist())}

    def rows(self, code: int) -> np.ndarray:
        i = self._lut.get(code)
        if i is None:
            return np.zeros(0, dtype=np.int64)
        s = self.starts[i]
        return self.order[s:s + self.counts[i]]


t0 = time.perf_counter()
ci = CodeIndex(codes)
t_b = (time.perf_counter() - t0) * 1000
print(f"  构建                     {t_b:8.1f} ms")

t0 = time.perf_counter()
idx_b = {c: ci.rows(c) for c in CODES}
t_bb = (time.perf_counter() - t0) * 1000
print(f"  {len(CODES)} 个组码查询         {t_bb:8.1f} ms")
print(f"  合计命中行 {sum(v.size for v in idx_b.values()):,}")

# 一致性
same = all(np.array_equal(np.sort(idx_a[c]), np.sort(idx_b[c])) for c in CODES)
print(f"  与 A 结果一致: {same}")
print(f"\n  A 总计 {t_a:.1f} ms   B 总计 {t_b+t_bb:.1f} ms   "
      f"加速 {t_a/(t_b+t_bb):.2f}×")

print()
print("=" * 70)
print("C. 更省：直接按组码分桶存 (value_rows)，避免二次 gather")
print("=" * 70)
t0 = time.perf_counter()
grouped = {}
for c in CODES:
    r = ci.rows(c)
    grouped[c] = r
t_c = (time.perf_counter() - t0) * 1000
print(f"  仅切片（无比较）          {t_c:8.1f} ms")

print()
print("=" * 70)
print("D. 端到端：优化后的 read_entities")
print("=" * 70)

# 把 CodeIndex 注入到 F.attr 的替代实现
def attr_fast(P, ci, code, width, dtype, mask=None):
    rows = ci.rows(code)
    if mask is not None:
        rows = rows[mask[P["ent_id"][rows]]]
    out = np.zeros(P["n_ent"], dtype=dtype)
    if rows.size:
        out[P["ent_id"][rows]] = F.gather(P["raw"], P["vpos"][rows],
                                          P["vlen"][rows], width, dtype)
    return out


t0 = time.perf_counter()
x10 = attr_fast(P, ci, 10, 26, np.float64)
y20 = attr_fast(P, ci, 20, 26, np.float64)
x11 = attr_fast(P, ci, 11, 26, np.float64)
y21 = attr_fast(P, ci, 21, 26, np.float64)
r40 = attr_fast(P, ci, 40, 26, np.float64)
t_d = (time.perf_counter() - t0) * 1000
print(f"  5 个坐标属性               {t_d:8.1f} ms")
print(f"  对照 现状 attr ×5 ≈       {t_a*5/len(CODES):8.1f} ms")

# gather 成本单独
rows10 = ci.rows(10)
t0 = time.perf_counter()
_ = F.gather(P["raw"], P["vpos"][rows10], P["vlen"][rows10], 26, np.float64)
t_g = (time.perf_counter() - t0) * 1000
print(f"  gather 单次（{rows10.size:,} 行）  {t_g:8.1f} ms")

print()
print("=" * 70)
print("E. gather 优化：避免 np.where 全缓冲（只写有效列）")
print("=" * 70)

def gather_fast(raw, starts, lens, width, dtype):
    """按最大行宽建缓冲，逐列写入（避免 np.where 生成整块临时数组）。"""
    n = starts.size
    if n == 0:
        return np.zeros(0, dtype=dtype)
    buf = np.full((n, width), 0x20, dtype=np.uint8)
    base = np.arange(width, dtype=np.int64)[None, :]
    for off in range(width):
        sel = lens > off
        if not sel.any():
            break
        idx = starts[sel] + off
        np.clip(idx, 0, raw.size - 1, out=idx)
        buf[sel, off] = raw[idx]
    return np.frombuffer(buf.tobytes(), dtype=f"S{width}").astype(dtype)


rows = ci.rows(10)
t0 = time.perf_counter()
v1 = F.gather(P["raw"], P["vpos"][rows], P["vlen"][rows], 26, np.float64)
t_old = (time.perf_counter() - t0) * 1000
t0 = time.perf_counter()
v2 = gather_fast(P["raw"], P["vpos"][rows], P["vlen"][rows], 26, np.float64)
t_new = (time.perf_counter() - t0) * 1000
print(f"  现状 gather               {t_old:8.1f} ms")
print(f"  优化 gather（逐列写）      {t_new:8.1f} ms   加速 {t_old/t_new:.2f}×")
print(f"  结果一致: {np.array_equal(v1, v2)}")

OUT.unlink(missing_ok=True)
del P, codes, ci
