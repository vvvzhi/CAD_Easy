"""诊断：为什么热装配还有 45.8ms？缓存是否真的命中？"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from app.kernel.document import Document
from app.render.camera import Camera
from app.render.pipeline import RenderPipeline

for N in (2000, 8000):
    d = Document.new()
    msp = d.modelspace()
    for i in range(N // 2):
        x = (i % 100) * 10.0
        y = (i // 100) * 10.0
        msp.add_line((x, y), (x + 8, y + 8))
        msp.add_circle((x + 4, y + 4), 3)
    d.rebuild_index()

    pipe = RenderPipeline()
    cam = Camera(scale=1.0)
    cam.fit(*d.bounds(), 1600, 900)
    bucket = cam.scale_bucket()

    # 第一次
    t0 = time.perf_counter()
    batches, s1 = pipe.build(d, cam, 1600, 900)
    t1 = time.perf_counter()

    # 检查缓存
    print(f"\n--- {len(d.registry)} 实体 ---")
    print(f"  首次: {(t1-t0)*1000:.1f}ms  批次 {len(batches)}  "
          f"缓存 {len(pipe.cache._store)} 项  命中率 {pipe.cache._hits}/{pipe.cache._hits+pipe.cache._misses}")

    # 第二次
    t0 = time.perf_counter()
    batches2, s2 = pipe.build(d, cam, 1600, 900)
    t1 = time.perf_counter()
    print(f"  二次: {(t1-t0)*1000:.1f}ms  批次 {len(batches2)}  "
          f"缓存 {len(pipe.cache._store)} 项  命中率 {pipe.cache._hits}/{pipe.cache._hits+pipe.cache._misses}")

    # 拆解：纯 path 拼接耗时
    t0 = time.perf_counter()
    from PySide6.QtGui import QPainterPath
    for b in batches2:
        tmp = QPainterPath()
        tmp.addPath(b.path)
    print(f"  批次 path 复制: {(time.perf_counter()-t0)*1000:.1f}ms")

    # 拆解：分组循环耗时
    reg = d.registry
    rows = np.arange(len(reg), dtype=np.int32)
    bucket = cam.scale_bucket()

    t0 = time.perf_counter()
    colors = reg.colors[rows]
    lw_ids = reg.lineweights[rows]
    lt_ids = reg.ltype_ids[rows]
    lid_ids = reg.layer_ids[rows]
    print(f"  取列: {(time.perf_counter()-t0)*1000:.2f}ms")

    t0 = time.perf_counter()
    groups = {}
    style_cache = {}
    layer_names = reg.layer_names()
    for k in range(len(rows)):
        lid = int(lid_ids[k])
        aci = int(colors[k])
        ck = (aci, lid)
        s = style_cache.get(ck)
        if s is None:
            s = (aci, lid)
            style_cache[ck] = s
        groups.setdefault(s, []).append(k)
    print(f"  分组循环: {(time.perf_counter()-t0)*1000:.2f}ms  组数 {len(groups)}")

    t0 = time.perf_counter()
    for k in range(len(rows)):
        h = reg.handle_of(int(rows[k]))
        p = pipe.cache.get(h, bucket)
    print(f"  缓存查询循环: {(time.perf_counter()-t0)*1000:.2f}ms")

    t0 = time.perf_counter()
    total = 0
    for (rgb, lt, lw), idxs in groups.items():
        path = QPainterPath()
        for k in idxs:
            row = int(rows[k])
            h = reg.handle_of(row)
            p = pipe.cache.get(h, bucket)
            if p is not None:
                path.addPath(p)
                total += 1
    print(f"  纯 path 拼接循环({total}): {(time.perf_counter()-t0)*1000:.2f}ms")
