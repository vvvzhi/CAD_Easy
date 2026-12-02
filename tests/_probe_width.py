"""定宽字节 → float 的 astype 成本 vs 字段宽度。

现状 width=26（够放 -1.2345678901234e-100），但 DXF 实际数值很少超 16 字符。
若 16 能省 40%，8 次 gather 就省 200ms。
"""
import time

import numpy as np

N = 250_001
print(f"{N:,} 个字段\n")
print(f"{'width':>6} {'astype ms':>10} {'µs/字段':>9}   可表示的最长数值")
print("-" * 62)

for W in (10, 12, 14, 16, 18, 20, 22, 26, 32):
    txt = b"1234.5678"
    assert len(txt) <= W, W
    buf = np.full((N, W), 0x20, dtype=np.uint8)
    buf[:, :len(txt)] = np.frombuffer(txt, dtype=np.uint8)
    s = np.frombuffer(buf.tobytes(), dtype=f"S{W}")
    best = 1e9
    for _ in range(3):
        t0 = time.perf_counter()
        v = s.astype(np.float64)
        best = min(best, (time.perf_counter() - t0) * 1000)
    print(f"{W:6d} {best:10.1f} {best*1000/N:9.3f}   {'-'*(W-1)}")

print()
print("负号与指数的额外需求：")
for t in (b"-1.5", b"-1234.5678", b"-1.234567890e-05", b"-1.2345678901234e-100"):
    print(f"  {t.decode():26s} {len(t):3d} 字符")
