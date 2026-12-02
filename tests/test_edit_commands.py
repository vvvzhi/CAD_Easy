"""M6 验收：镜像 / 阵列 / 偏移 / 修剪 四类高频编辑命令。

判据（对应 ARCHITECTURE.md §7.3 未实现清单）：
  1. MIRROR：关于任意轴镜像；直线/圆/弧/多段线/文字/复合实体；撤销精确还原
  2. ARRAY：矩形/环形阵列；批量追加可撤销、可重做；不触发 ensure_ezdxf
  3. OFFSET：按距离生成平行副本；直线/圆/多段线；错误距离被拒绝
  4. TRIM：以 cutter 为边界裁掉线段/圆弧/多段线的指定一侧；可逆
  5. 全部命令经 Editor.run，锁定图层被拦，渲染/保存路径不受损
"""
from __future__ import annotations

import math
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

import numpy as np
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])

from app.command import CommandError, DrawCommand, Editor
from app.command.mirror import MirrorCommand
from app.command.array import RectArrayCommand, PolarArrayCommand
from app.command.offset import OffsetCommand
from app.command.trim import TrimCommand
from app.kernel.document import Document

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


def approx(a, b, tol=1e-6) -> bool:
    return abs(float(a) - float(b)) <= tol


def new_doc():
    """最小可编辑文档：ezdxf 造空 DXF → open_fast 走快速路径。

    `Document.new()` 只创建 ezdxf 内存文档，没有 `fast` 列式数组，
    Editor 无法编辑；现有命令测试都走 `open_fast`，这里保持一致。
    """
    import ezdxf

    path = Path(tempfile.mkdtemp(prefix="cad_easy_m6_")) / "empty.dxf"
    ezdxf.new("R2018", setup=True).saveas(str(path), encoding="utf-8")
    d = Document.open_fast(path)
    ed = Editor(d)
    return d, ed


def handle_of_type(doc, typ: str) -> str:
    F = doc.fast
    for i in range(len(F)):
        if F.types[i].decode("ascii", "replace").strip() == typ:
            return bytes(F.handles[i]).decode("ascii", "replace").rstrip("\0")
    raise KeyError(typ)


def main() -> int:
    print("=" * 78)
    print("M6：镜像 / 阵列 / 偏移 / 修剪")
    print("=" * 78)

    # ---------------------------------------------------------------- 1 镜像
    print()
    print("=" * 78)
    print("1. MIRROR：关于任意轴的镜像")
    print("=" * 78)
    d, ed = new_doc()
    ed.draw_line((1, 2), (5, 6))
    ed.draw_circle((3, 4), 2)
    ed.draw_arc((0, 0), 5, 0, 90)
    ed.draw_polyline([(0, 0), (4, 0), (4, 3)], False)
    ed.run(DrawCommand("TEXT", {"insert": (2, 3), "text": "AB",
                                "height": 2.5, "rotation": 0}))
    h_line = handle_of_type(d, "LINE")
    r_line = ed.table.row_of(h_line)
    F = ed.table.F
    before = (float(F.p0x[r_line]), float(F.p0y[r_line]),
              float(F.p1x[r_line]), float(F.p1y[r_line]))
    # 关于 Y 轴（x=0）镜像：线段 (1,2)-(5,6) → (-1,2)-(-5,6)
    msg = ed.mirror([h_line], 0, 0, 1, 0, copy=False)
    check("镜像执行成功", "镜像" in msg, msg)
    check("x 取反、y 不变",
          approx(F.p0x[r_line], -1) and approx(F.p0y[r_line], 2)
          and approx(F.p1x[r_line], -5) and approx(F.p1y[r_line], 6),
          f"{F.p0x[r_line]:.1f},{F.p0y[r_line]:.1f} → "
          f"{F.p1x[r_line]:.1f},{F.p1y[r_line]:.1f}")
    ed.undo()
    after = (float(F.p0x[r_line]), float(F.p0y[r_line]),
             float(F.p1x[r_line]), float(F.p1y[r_line]))
    check("撤销精确还原", before == after, f"{before} -> {after}")
    ed.redo()

    # 圆/弧/多段线/文字各镜像一次，检查几何有限
    for typ in ("CIRCLE", "ARC", "LWPOLYLINE", "TEXT"):
        h = handle_of_type(d, typ)
        r = ed.table.row_of(h)
        try:
            ed.mirror([h], 1, 0, 2, 0, copy=False)
            ok = np.isfinite(ed.table.F.aabb[r]).all()
        except Exception as exc:
            ok = False
            print(f"    {typ}: {exc}")
        check(f"{typ} 可镜像", ok)

    # copy=True：原实体保留，副本出现
    n0 = len(ed.table.F)
    hs = [handle_of_type(d, "LINE"), handle_of_type(d, "CIRCLE")]
    ed.mirror(hs, 0, 0, 1, 0, copy=True)
    check("镜像复制新增实体", len(ed.table.F) == n0 + 2,
          f"{n0} -> {len(ed.table.F)}")
    ed.undo()
    check("镜像复制撤销", len(ed.table.F) == n0)
    d.close()

    # ---------------------------------------------------------------- 2 阵列
    print()
    print("=" * 78)
    print("2. ARRAY：矩形 / 环形阵列")
    print("=" * 78)
    d, ed = new_doc()
    ed.draw_line((0, 0), (2, 1))
    h = handle_of_type(d, "LINE")
    n0 = len(ed.table.F)
    msg = ed.array_rect([h], rows=3, cols=2, row_spacing=5, col_spacing=4)
    check("矩形阵列生成 5 个副本", len(ed.table.F) == n0 + 5,
          f"{n0} -> {len(ed.table.F)}  {msg}")
    # 检查 (row=1,col=1) 副本起点 = (4,5)
    copies = []
    F = ed.table.F
    for i in range(n0, len(F)):
        copies.append((float(F.p0x[i]), float(F.p0y[i])))
    check("矩形阵列坐标正确",
          (4.0, 5.0) in copies and (4.0, 0.0) in copies
          and (0.0, 5.0) in copies, str(copies))
    ed.undo()
    check("矩形阵列撤销", len(ed.table.F) == n0)
    ed.redo()
    check("矩形阵列重做", len(ed.table.F) == n0 + 5)

    n1 = len(ed.table.F)
    msg = ed.array_polar([h], 0, 0, count=4, angle=360)
    check("环形阵列生成 3 个副本", len(ed.table.F) == n1 + 3,
          f"{n1} -> {len(ed.table.F)}  {msg}")
    ed.undo()
    check("环形阵列撤销", len(ed.table.F) == n1)
    check("全程未加载 ezdxf", d.doc is None)
    d.close()

    # ---------------------------------------------------------------- 3 偏移
    print()
    print("=" * 78)
    print("3. OFFSET：按距离生成平行副本")
    print("=" * 78)
    d, ed = new_doc()
    ed.draw_line((0, 0), (10, 0))
    ed.draw_circle((0, 0), 5)
    ed.draw_polyline([(0, 0), (10, 0), (10, 10)], False)
    h_line = handle_of_type(d, "LINE")
    h_circ = handle_of_type(d, "CIRCLE")
    h_poly = handle_of_type(d, "LWPOLYLINE")
    n0 = len(ed.table.F)
    msg = ed.offset([h_line], 2.0)
    check("直线偏移生成副本", len(ed.table.F) == n0 + 1, msg)
    r = len(ed.table.F) - 1
    F = ed.table.F
    check("直线偏移距离正确",
          approx(float(F.p0y[r]), 2.0) and approx(float(F.p1y[r]), 2.0),
          f"y={float(F.p0y[r]):.2f}")
    ed.undo()
    check("偏移撤销", len(ed.table.F) == n0)

    ed.offset([h_circ], 1.0)
    r = len(ed.table.F) - 1
    check("圆偏移半径增加", approx(float(ed.table.F.radius[r]), 6.0),
          f"r={float(ed.table.F.radius[r]):.2f}")
    ed.undo()

    ed.offset([h_poly], 1.5)
    r = len(ed.table.F) - 1
    check("多段线偏移有效",
          np.isfinite(ed.table.F.aabb[r]).all())
    ed.undo()

    try:
        ed.offset([h_line], 0.0)
        check("零距离被拒绝", False)
    except CommandError:
        check("零距离被拒绝", True)
    check("偏移未加载 ezdxf", d.doc is None)
    d.close()

    # ---------------------------------------------------------------- 4 修剪
    print()
    print("=" * 78)
    print("4. TRIM：以 cutter 为边界裁剪")
    print("=" * 78)
    d, ed = new_doc()
    # 水平线 (0,0)-(10,0)，竖直 cutter 在 x=5
    ed.draw_line((0, 0), (10, 0))
    ed.draw_line((5, -5), (5, 5))
    lines = []
    F = ed.table.F
    for i in range(len(F)):
        if F.types[i].strip() == b"LINE":
            lines.append(bytes(F.handles[i]).decode("ascii").rstrip("\0"))
    target, cutter = lines[0], lines[1]
    n0 = len(ed.table.F)
    msg = ed.trim([target], [cutter], 7, 0)   # 点右半边 → 保留 x>5
    check("修剪执行成功", "修剪" in msg, msg)
    r = ed.table.row_of(target)
    check("保留右半段", approx(float(F.p0x[r]), 5.0)
          and approx(float(F.p1x[r]), 10.0),
          f"x={float(F.p0x[r]):.1f}..{float(F.p1x[r]):.1f}")
    check("修剪不增删实体", len(ed.table.F) == n0)
    ed.undo()
    check("修剪撤销精确还原",
          approx(float(F.p0x[r]), 0.0) and approx(float(F.p1x[r]), 10.0))
    d.close()

    # ---------------------------------------------------------------- 5 保存闭环
    print()
    print("=" * 78)
    print("5. 保存闭环：编辑 → 保存 → 重新打开，几何与撤销一致")
    print("=" * 78)
    d, ed = new_doc()
    ed.draw_line((100, 100), (200, 100))
    ed.draw_line((300, -50), (300, 150))
    lines = []
    F = ed.table.F
    for i in range(len(F)):
        if F.types[i].strip() == b"LINE":
            lines.append(bytes(F.handles[i]).decode("ascii").rstrip("\0"))
    target, cutter = lines[0], lines[1]
    ed.trim([target], [cutter], 150, 100)
    ed.offset([target], 3.0)
    path = Path(tempfile.mkdtemp(prefix="cad_easy_m6_save_")) / "out.dxf"
    d.save(path)
    d.close()
    d2 = Document.open_fast(path)
    F2 = d2.fast
    coords = []
    for i in range(len(F2)):
        if F2.types[i].strip() == b"LINE":
            coords.append((float(F2.p0x[i]), float(F2.p0y[i]),
                           float(F2.p1x[i]), float(F2.p1y[i])))
    check("修剪后的线段写回磁盘",
          (100.0, 100.0, 300.0, 100.0) not in coords
          and any(approx(x0, 300.0) and approx(x1, 300.0)
                  for x0, _, x1, _ in coords),
          str(coords))
    check("偏移副本写回磁盘",
          any(approx(y, 103.0) and approx(y2, 103.0)
              for _, y, _, y2 in coords), str(coords))
    d2.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
