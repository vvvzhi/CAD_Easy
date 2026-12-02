"""第 1 批性能基准：打开各阶段 + 瓦片构建 + 首帧。

用法：python tools/_bench_batch1.py [--skip-tiles]

分阶段计时，便于逐项对照 docs/REVIEW_2026-12.md §2.1 的收益总账：
    read_entities       解析（P-3a / P-3b 目标）
    _rebuild_from_fast  索引（P-3b 连带 / P-3c 目标）
    grid.build          瓦片构建（P-2a / P-6 目标）
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BENCH = ROOT / "tests" / "_bench_big.dxf"


def mb(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB"


def fast_nbytes(F) -> int:
    total = 0
    for name in dir(F):
        if name.startswith("_"):
            continue
        v = getattr(F, name, None)
        if hasattr(v, "nbytes"):
            total += int(v.nbytes)
    return total


def main() -> int:
    if not BENCH.is_file():
        print(f"缺少基准文件：{BENCH}")
        return 2
    skip_tiles = "--skip-tiles" in sys.argv

    from app.io.fast_dxf import read_entities
    from app.kernel.document import Document

    print("=" * 74)
    print(f"基准：{BENCH.name}  {mb(BENCH.stat().st_size)}")
    print("=" * 74)

    t0 = time.perf_counter()
    F = read_entities(BENCH)
    t_read = time.perf_counter() - t0
    print(f"read_entities        {t_read * 1000:8.1f} ms   {len(F)} 实体")
    print(f"  FastEntities 内存  {mb(fast_nbytes(F)):>10}")
    for col in ("layers", "ltypes", "handles", "types", "raw"):
        v = getattr(F, col, None)
        if hasattr(v, "nbytes"):
            print(f"    {col:<10} {mb(int(v.nbytes)):>9}  dtype={getattr(v, 'dtype', '?')}")

    t0 = time.perf_counter()
    doc = Document.open_fast(BENCH)
    t_open = time.perf_counter() - t0
    print(f"open_fast 合计       {t_open * 1000:8.1f} ms")

    F2 = doc.fast
    t0 = time.perf_counter()
    doc._rebuild_from_fast()
    t_rebuild = time.perf_counter() - t0
    print(f"_rebuild_from_fast   {t_rebuild * 1000:8.1f} ms")

    for meth in ("layer_ids", "ltype_ids", "type_ids"):
        t0 = time.perf_counter()
        ids, names = getattr(F2, meth)()
        print(f"  {meth + '()':<18} {(time.perf_counter() - t0) * 1000:8.1f} ms  {len(names)} 个")

    t_tiles = 0.0
    if not skip_tiles:
        from PySide6.QtGui import QGuiApplication, QImage, QPainter

        app = QGuiApplication.instance() or QGuiApplication([])
        from app.render.pipeline import RenderPipeline

        pipe = RenderPipeline()
        t0 = time.perf_counter()
        pipe.ensure_built(doc)
        t_tiles = time.perf_counter() - t0
        print(f"grid.build           {t_tiles * 1000:8.1f} ms  {len(pipe.grid.tiles)} 瓦片")

        from app.render.camera import Camera

        img = QImage(1600, 900, QImage.Format.Format_ARGB32)
        img.fill(0)
        cam = Camera()
        b = doc.bounds()
        cam.fit(b[0], b[1], b[2], b[3], 1600, 900)
        t0 = time.perf_counter()
        p = QPainter(img)
        st = pipe.render(p, doc, cam, 1600, 900)
        p.end()
        print(f"first frame render   {(time.perf_counter() - t0) * 1000:8.1f} ms  {st}")

    print()
    print("=" * 74)
    print(f"P1 口径（open_fast + grid.build） {(t_open + t_tiles) * 1000:.0f} ms"
          f"   [read {t_read * 1000:.0f} + rebuild {t_rebuild * 1000:.0f} + tiles {t_tiles * 1000:.0f}]")
    print("=" * 74)
    doc.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
