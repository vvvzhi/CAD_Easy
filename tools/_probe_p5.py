"""P-5 微基准：删除路径 O(k²) 是否消失 + 捕捉查询的 dead 掩码成本。

用法：python tools/_probe_p5.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np

from app.kernel.spatial import SpatialIndex


def bench_delete(n: int) -> tuple[float, float]:
    """先 add_override 再 remove_override，返回 (移动, 删除) 毫秒。"""
    idx = SpatialIndex()
    aabbs = np.zeros((n, 4), dtype=np.float64)
    for i in range(n):
        aabbs[i] = (i, i, i + 1.0, i + 1.0)
    idx.build(aabbs)

    t0 = time.perf_counter()
    for i in range(n):
        idx.add_override(i, (i + 1, i + 1, i + 2.0, i + 2.0))
    t_add = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    for i in range(n):
        idx.remove_override(i)
    t_del = (time.perf_counter() - t0) * 1000
    return t_add, t_del


def bench_query_dead(n_ent: int, n_dead: int) -> tuple[float, float]:
    """返回 (首次查询, 复用缓存后查询) 毫秒。

    查询窗口取 20×20（40 个瓦片，约 8000 候选）——这是捕捉/拾取的
    真实规模，而不是「选全图」那种返回 200k 行的极端情形。
    """
    idx = SpatialIndex()
    aabbs = np.zeros((n_ent, 4), dtype=np.float64)
    aabbs[:, 0] = np.arange(n_ent) % 1000
    aabbs[:, 1] = np.arange(n_ent) // 1000
    aabbs[:, 2] = aabbs[:, 0] + 1
    aabbs[:, 3] = aabbs[:, 1] + 1
    idx.build(aabbs)
    for i in range(0, n_dead):
        idx.remove_override(i)

    t0 = time.perf_counter()
    idx.query(100, 0, 120, 20)
    first = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    for _ in range(50):
        idx.query(100, 0, 120, 20)
    cached = (time.perf_counter() - t0) * 1000 / 50
    return first, cached


def bench_query_dead_nocache(n_ent: int, n_dead: int) -> float:
    """模拟旧实现：每次查询都从 set 重建 int64 数组。"""
    idx = SpatialIndex()
    aabbs = np.zeros((n_ent, 4), dtype=np.float64)
    aabbs[:, 0] = np.arange(n_ent) % 1000
    aabbs[:, 1] = np.arange(n_ent) // 1000
    aabbs[:, 2] = aabbs[:, 0] + 1
    aabbs[:, 3] = aabbs[:, 1] + 1
    idx.build(aabbs)
    for i in range(0, n_dead):
        idx.remove_override(i)
    dead = idx._dead
    t0 = time.perf_counter()
    for _ in range(50):
        # 旧代码的等价物：每次都 fromiter
        np.fromiter(dead, dtype=np.int64, count=len(dead))
    return (time.perf_counter() - t0) * 1000 / 50


def main() -> int:
    print("=" * 70)
    print("删除路径（overlay 非空：先移动再删除）")
    print("=" * 70)
    print(f"{'删除数':>8} {'add_override':>14} {'remove':>10} {'每实体':>10}")
    for n in (100, 500, 1000, 2000, 8000):
        t_add, t_del = bench_delete(n)
        print(f"{n:>8} {t_add:>13.1f}ms {t_del:>9.1f}ms "
              f"{t_del / n * 1000:>9.1f}µs")

    print()
    print("=" * 70)
    print("查询：dead 数组缓存（窗口 20×20，捕捉的真实规模）")
    print("=" * 70)
    print(f"{'实体数':>8} {'删除数':>8} {'首次':>10} {'缓存后':>10} "
          f"{'旧实现':>10}")
    for n_ent, n_dead in ((200_000, 0), (200_000, 100_000)):
        first, cached = bench_query_dead(n_ent, n_dead)
        old = bench_query_dead_nocache(n_ent, n_dead) if n_dead else 0.0
        print(f"{n_ent:>8} {n_dead:>8} {first:>9.2f}ms {cached:>9.2f}ms "
              f"{old:>9.2f}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
