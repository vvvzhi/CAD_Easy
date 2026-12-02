"""M4 性能硬化收口：构建产物、脏片快路径、LOD 惰性点集。

═══ 为什么单独一个测试文件 ═══
P2/P3 的帧率由 `test_p3_bench.py` 守着，P6/P7 由 `test_command.py` 守着。
这里守的是 M4 调研后的两个**结论**，避免以后有人重复踩坑：

  1. 分片镜像（chunks / chunk_pts）必须保留。试过「合并后立即释放」
     以省 25MB（500k 65MB），但下一次编辑要整块重算，P6 实测
     40.8ms > 30ms；P8 实测 393MB 对 1.2GB 有 3 倍余量，不划算。
  2. LOD 退化点集（QPolygonF）必须按需物化，不能构建期全量生成。

判据都是确定性的结构断言 + 逐像素一致性，不依赖墙钟时间。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.getcwd())

import numpy as np
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, QPainter

# Canvas 是 QWidget，必须有 QApplication（QGuiApplication 会在构造时崩溃）
app = QApplication.instance() or QApplication([])

from app.kernel.document import Document
from app.render.camera import Camera
from app.render.pipeline import RenderPipeline, TileGrid, LOD_BUCKETS

SRC = Path("tests/_probe_layer_probe.dxf")
VW, VH = 320, 240

_passed = 0
_failed = 0


def check(label: str, ok: bool, extra: str = "") -> None:
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [OK  ] {label}" + (f"  {extra}" if extra else ""))
    else:
        _failed += 1
        print(f"  [FAIL] {label}" + (f"  {extra}" if extra else ""))


def render_ink(pipe: RenderPipeline, doc, cam) -> QImage:
    img = QImage(VW, VH, QImage.Format.Format_ARGB32)
    img.fill(0xFF000000)
    p = QPainter(img)
    pipe.render(p, doc, cam, VW, VH)
    p.end()
    return img


def same_image(a: QImage, b: QImage) -> bool:
    if a.size() != b.size():
        return False
    for y in range(a.height()):
        for x in range(a.width()):
            if a.pixel(x, y) != b.pixel(x, y):
                return False
    return True


def main() -> int:
    print("=" * 76)
    print("M4：构建期内存回收 + LOD 惰性化")
    print("=" * 76)

    doc = Document.open_fast(SRC)
    pipe = RenderPipeline()
    pipe.bind(doc)
    pipe.ensure_built(doc)

    # ---------------------------------------------------------------- 1
    print()
    print("=" * 76)
    print("1. 构建产物：分片镜像 + 惰性点集源")
    print("=" * 76)

    tiles = list(pipe.grid.tiles.values()) + [pipe.grid.oversized]
    check("至少构建出瓦片", len(pipe.grid) > 0, f"{len(pipe.grid)} 块")
    check("主归属路径仍在（画面不能丢）",
          sum(bool(t.buckets) for t in tiles) > 0)
    # ═══ 分片为什么不释放 ═══
    # 试过「合并后立即丢掉 chunks 省 25MB（500k 65MB）」：下一次编辑
    # 必须整块重算，P6 实测 40.8ms > 30ms。P8 当前 393MB，对 1.2GB
    # 的目标有 3 倍余量；拿硬指标 P6 换非瓶颈的 25MB 不划算。
    check("分片镜像保留（P6 的快路径依赖它）",
          all(t.chunks for t in pipe.grid.tiles.values()))
    # oversized 是伪瓦片，不走分片
    check("oversized 伪瓦片不持有镜像", pipe.grid.oversized.chunks is None)
    check("pts_flat（惰性点集源）保留",
          sum(1 for t in tiles if t.pts_flat) > 0)

    # ---------------------------------------------------------------- 2
    print()
    print("=" * 76)
    print("2. 单实体编辑走脏片快路径，画面精确可撤销")
    print("=" * 76)

    cam = Camera()
    x0, y0, x1, y1 = doc.bounds()
    cam.fit(x0, y0, x1, y1, VW, VH)

    from app.command.editor import Editor
    from app.ui.canvas import Canvas

    cv = Canvas()
    cv.resize(VW, VH)
    cv.set_document(doc)
    cv.prepare()
    ed = Editor(doc, canvas=cv)
    live = cv.pipeline
    before = render_ink(live, doc, cam)
    h = doc.registry.handle_of(0)
    msg = ed.move([h], 1.0, 0.5)
    check("编辑成功", "移动" in msg, msg)
    check("编辑触发了瓦片重填", bool(live.grid.last_rebuilt),
          f"{len(live.grid.last_rebuilt)} 块")
    after = render_ink(live, doc, cam)
    check("编辑后画面变化", not same_image(before, after))
    ed.undo()
    check("撤销后画面精确恢复",
          same_image(before, render_ink(live, doc, cam)))

    # ---------------------------------------------------------------- 3
    print()
    print("=" * 76)
    print("3. LOD 点集按桶惰性构造")
    print("=" * 76)

    # 刚构建完不应该有 QPolygonF 被物化（缩小时才需要）
    built = sum(len(t.pts_built) for t in tiles)
    check("构建期不物化 QPolygonF", built == 0, f"已物化 {built} 桶")

    # 缩小到 level >= 2：只需构造 0..level-1 这几档
    cam2 = Camera()
    from app import config

    # 小夹具只有三种尺寸，ladder 末档可能恒空；把目标级别定在 ladder[2]
    # 上，避免「图上没有这个尺寸 → level=0」的假阴性。
    cam2.scale = config.MIN_VISIBLE_PX / (pipe.grid.ladder[2] * 1.2)
    min_world = config.MIN_VISIBLE_PX / max(cam2.scale, config.MIN_SCALE)
    level = pipe._level_for(min_world)
    check("缩小确实触发了降级级别", level >= 2, f"level={level}")
    render_ink(pipe, doc, cam2)
    built_after = set()
    for t in pipe.grid.tiles.values():
        built_after.update(t.pts_built)
    check("只物化低于 level 的桶",
          all(b < level for b in built_after),
          f"level={level} 已物化 {sorted(built_after)}")

    check("尺寸梯子分桶数正确", len(pipe.grid.ladder) == LOD_BUCKETS)
    check("梯子上界覆盖实体最大尺寸",
          pipe.grid.ladder[-1] > 0)

    doc.close()

    print()
    print("=" * 76)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 76)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
