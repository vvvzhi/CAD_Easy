"""验证 numpy 原语：定宽 bytes → int/float 的向量化转换。

如果 `.astype(np.int32)` / `.astype(np.float64)` 能容忍前导空格，
整个 DXF 的组码与数值都能用 numpy 批量解析，无需 Python 逐行循环。
这是「快速索引读取器」的地基，先确认地基存在。
"""
import time

import numpy as np

print("=" * 70)
print("原语 1：定宽 bytes → int（前导空格是否被容忍）")
print("=" * 70)

cases = [b"  10", b" 100", b"   0", b"  2", b"999"]
arr = np.array(cases, dtype="S5")
print(f"  {arr!r}")
try:
    out = arr.astype(np.int32)
    print(f"  astype(int32) → {out}  ✓")
except Exception as e:
    print(f"  astype(int32) 失败: {e}")
    # 备选：用 np.char 去空格
    out = np.char.strip(arr).astype(np.int32)
    print(f"  strip+astype → {out}")

print()
print("=" * 70)
print("原语 2：定宽 bytes → float（含负号、指数）")
print("=" * 70)

fcases = [b" 1.5", b"-2.25", b"1e-3", b"  0.0", b"123456.789"]
fa = np.array(fcases, dtype="S12")
print(f"  {fa!r}")
try:
    print(f"  astype(float64) → {fa.astype(np.float64)}")
except Exception as e:
    print(f"  失败: {e}")

print()
print("=" * 70)
print("原语 3：fancy-index 从原始字节批量抽字段（二维 gather）")
print("=" * 70)

raw = b"  10\n1.5\n  20\n2.5\n  10\n-3.75\n  20\n4.0\n"
rawarr = np.frombuffer(raw, dtype=np.uint8)
# 每个 "\n" 之后是下一行起点；偶数行=组码行，奇数行=值行
nl = np.flatnonzero(rawarr == 0x0A)
line_starts = np.concatenate(([0], nl[:-1] + 1))
offs = line_starts[1::2]
lens = (nl[1::2] - offs)
n = len(offs)
W = 20
buf = np.full((n, W), 0x20, dtype=np.uint8)
idx = offs[:, None] + np.arange(W)[None, :]
valid = np.arange(W)[None, :] < lens[:, None]
buf[:n] = np.where(valid, rawarr[np.clip(idx, 0, len(rawarr) - 1)], 0x20)
print(f"  buffer 形状 {buf.shape}")
t0 = time.perf_counter()
vals = np.frombuffer(buf.tobytes(), dtype="S20").astype(np.float64)
print(f"  → {vals}   ({(time.perf_counter()-t0)*1e6:.0f} µs)")
assert abs(vals[0] - 1.5) < 1e-9 and abs(vals[2] + 3.75) < 1e-9

print()
print("=" * 70)
print("原语 4：规模测试 1,000,000 个定宽字段 → float64")
print("=" * 70)

N = 1_000_000
buf = np.full((N, 24), 0x20, dtype=np.uint8)
text = b"123.456"
buf[:, :len(text)] = np.frombuffer(text, dtype=np.uint8)
t0 = time.perf_counter()
s = np.frombuffer(buf.tobytes(), dtype="S24")
t1 = time.perf_counter()
v = s.astype(np.float64)
t2 = time.perf_counter()
print(f"  frombuffer       {(t1-t0)*1000:7.1f} ms")
print(f"  astype(float64)  {(t2-t1)*1000:7.1f} ms   ← 真正的数值转换")
print(f"  → {v[0]}  共 {v.size:,} 个")

# 对照：Python 逐个 float()
txt = "123.456"
t0 = time.perf_counter()
for _ in range(200_000):
    float(txt)
python_ms = (time.perf_counter() - t0) * 1000
print(f"  对照：Python float() ×200k = {python_ms:.0f} ms "
      f"→ 外推 1M = {python_ms*5:.0f} ms  "
      f"(numpy 快 {(python_ms*5)/((t2-t0)*1000):.0f}×)")

print()
print("=" * 70)
print("原语 5：1.25M 行 → 行偏移（np.flatnonzero 找换行）")
print("=" * 70)

big = np.zeros(16 * 1024 * 1024, dtype=np.uint8)
big[::13] = 0x0A
t0 = time.perf_counter()
nl = np.flatnonzero(big == 0x0A)
print(f"  flatnonzero 16MB → {nl.size:,} 个换行  "
      f"{(time.perf_counter()-t0)*1000:.0f} ms")

print()
print("全部原语可用")
