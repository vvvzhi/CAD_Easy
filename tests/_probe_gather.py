"""gather 的真正成本在哪：二维 fancy-index 还是 astype？

现状 gather 单次（250k 行 × 26 列）= 82ms。
100k 实体共需 ~8 次 gather → 650ms。这是自研解析器剩下的主要成本。

候选实现：
  A 现状：idx = starts[:,None]+arange(W); np.where(valid, raw[idx], 0x20)
  B 逐列写（已测：无改善）→ 说明瓶颈不在 where
  C 先把整段字节切片拼接成连续缓冲，再 view 成 (n,W)
  D 用 np.frombuffer 直接在原始数组上切片（若行等宽）
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

import tests._probe_fastreader2 as F

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_g.dxf")
F.OUT = OUT
F.build_file(100_000)
P = F.parse_section(OUT)
raw = P["raw"]
codes = P["codes"]

rows = np.flatnonzero(codes == 10)
starts = P["vpos"][rows]
lens = P["vlen"][rows]
n, W = starts.size, 26
print(f"gather：{n:,} 行 × {W} 列   (raw {raw.size/1e6:.1f} MB)\n")


def t(label, fn):
    t0 = time.perf_counter()
    r = fn()
    ms = (time.perf_counter() - t0) * 1000
    print(f"  {label:44s} {ms:8.1f} ms")
    return r, ms


print("=" * 72)
print("A. 现状：二维 fancy index + where")
print("=" * 72)


def a_cur():
    buf = np.full((n, W), 0x20, dtype=np.uint8)
    idx = starts[:, None] + np.arange(W, dtype=np.int64)[None, :]
    np.clip(idx, 0, raw.size - 1, out=idx)
    valid = np.arange(W, dtype=np.int64)[None, :] < lens[:, None]
    np.copyto(buf, np.where(valid, raw[idx], 0x20))
    return np.frombuffer(buf.tobytes(), dtype=f"S{W}").astype(np.float64)


va, ta = t("现状 gather + astype", a_cur)

print()
print("=" * 72)
print("B. 拆开：哪一步贵")
print("=" * 72)
idx = starts[:, None] + np.arange(W, dtype=np.int64)[None, :]
np.clip(idx, 0, raw.size - 1, out=idx)


def only_index():
    return raw[idx]


def only_where():
    valid = np.arange(W, dtype=np.int64)[None, :] < lens[:, None]
    return valid


def only_astype():
    buf = np.full((n, W), ord(b"1"), dtype=np.uint8)
    return np.frombuffer(buf.tobytes(), dtype=f"S{W}").astype(np.float64)


_, tb1 = t("raw[idx] 二维 gather", only_index)
_, tb2 = t("构造 valid 掩码", only_where)
_, tb3 = t("frombuffer + astype（已构好的缓冲）", only_astype)

print()
print("=" * 72)
print("C. 方案：只用一维 gather（把行拼接成连续缓冲）")
print("=" * 72)


def c_flat():
    """每行宽 W，但实际字节长度不一。用 take() 一维展开成 n*W。"""
    # 构造 n*W 的一维索引（每行的列偏移），一次 take
    flat_idx = (starts[:, None] + np.arange(W, dtype=np.int64)[None, :]).ravel()
    np.clip(flat_idx, 0, raw.size - 1, out=flat_idx)
    data = raw.take(flat_idx)                       # 1D，比 2D 快
    buf = data.reshape(n, W)
    # 超出行长的列填空格
    valid = (np.arange(W, dtype=np.int64)[None, :] < lens[:, None])
    buf[~valid] = 0x20
    return np.frombuffer(buf.tobytes(), dtype=f"S{W}").astype(np.float64)


vc, tc = t("一维 take + reshape + 掩码", c_flat)

print()
print("=" * 72)
print("D. 方案：定宽切片（用 as_strided 从原始数组直接取）")
print("=" * 72)


def d_strided():
    """若所有行都已补齐到 W（回写时保证），可直接 as_strided 零拷贝。"""
    buf = np.full(n * W, 0x20, dtype=np.uint8)
    # 逐行 copy（一维，单次循环）——对照：Python 循环 copy
    for i in range(n):
        s = starts[i]
        ln = min(lens[i], W)
        buf[i * W:i * W + ln] = raw[s:s + ln]
    return np.frombuffer(buf.tobytes(), dtype=f"S{W}").astype(np.float64)


if n <= 250_000:
    _, td = t("Python 循环逐行 copy（对照）", d_strided)

print()
print("=" * 72)
print("E. 方案：一次性 reshape + 聚合掩码（减少临时数组）")
print("=" * 72)


def e_minimal():
    cols = np.arange(W, dtype=np.int64)[None, :]
    flat_idx = (starts[:, None] + cols).ravel()
    np.clip(flat_idx, 0, raw.size - 1, out=flat_idx)
    data = raw.take(flat_idx)
    data = data.reshape(n, W)
    # 超长部分（lens < W）填空格：用一维布尔赋值
    over = (cols < lens[:, None]).ravel()
    data.ravel()[~over] = 0x20
    return np.frombuffer(data.tobytes(), dtype=f"S{W}").astype(np.float64)


ve, te = t("最小化中间数组", e_minimal)

print()
print("=" * 72)
print("F. 关键：直接得到 float，能不能跳过 astype？")
print("=" * 72)


def f_astype_only():
    s = np.frombuffer(np.full(n * W, ord(b"1"), dtype=np.uint8).tobytes(),
                      dtype=f"S{W}")
    return s.astype(np.float64)


_, tf = t("纯 astype（含 frombuffer）", f_astype_only)

print()
print("=" * 72)
print("结论")
print("=" * 72)
print(f"  现状                      {ta:7.1f} ms")
print(f"  一维 take                 {tc:7.1f} ms")
print(f"  最小化中间数组            {te:7.1f} ms")
print(f"  其中 astype 单独          {tf:7.1f} ms  ({tf/ta*100:.0f}%)")
print(f"  其中二维 gather 单独      {tb1:7.1f} ms  ({tb1/ta*100:.0f}%)")
print()
print(f"  理论下限 ≈ astype = {tf:.1f} ms")
print(f"  → 100k 实体需 8 次 gather，下限 {tf*8:.0f} ms")
print()
print("  一致性检查：")
print(f"    现状 vs 一维 take:  {np.array_equal(va, vc)}")
print(f"    现状 vs 最小化:     {np.array_equal(va, ve)}")

OUT.unlink(missing_ok=True)
