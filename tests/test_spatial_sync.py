"""P0 回归：编辑后空间索引必须同步，保证选中/框选/捕捉命中新位置。

问题：快速路径编辑只改 `F.aabb`（与 spatial._item_aabb 共享内存），但
STR 叶节点包围盒 `_leaf_aabb` 是构建快照；select/snap 先按叶节点粗筛，
叶节点陈旧会让移动后的实体在新位置选不中、捕捉不中。删除/撤销删除也
需要让 `_dead_rows` 与 `spatial._dead` 保持一致。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from app.command.draw import DeleteCommand
from app.command.editor import Editor
from app.command.grip import GripCommand
from app.command.modify import MoveCommand, RotateCommand, ScaleCommand
from app.command.select import hit_test, hit_test_box
from app.interact.snap import SnapEngine
from app.kernel.document import Document


results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    mark = "OK  " if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f"  {detail}" if detail else ""))


def new_doc():
    doc = Document.new()
    return doc, Editor(doc)


def last_handle(doc):
    return doc.registry.handle_of(len(doc.fast) - 1)


def assert_hit(doc, x, y, tol, handle, name: str) -> None:
    got = hit_test(doc, x, y, tol)
    check(name, handle in got, str(got))


def assert_no_hit(doc, x, y, tol, handle, name: str) -> None:
    got = hit_test(doc, x, y, tol)
    check(name, handle not in got, str(got))


def main() -> int:
    print("=" * 72)
    print("1. 移动后点选/框选/捕捉命中新位置")
    print("=" * 72)
    doc, e = new_doc()
    e.draw_line((0, 0), (10, 0))
    h = last_handle(doc)
    assert_hit(doc, 5, 0, 1.0, h, "移动前点选命中")
    e.run(MoveCommand([h], 5000.0, 3000.0))
    assert_no_hit(doc, 5, 0, 1.0, h, "移动后旧位置不命中")
    assert_hit(doc, 5005, 3000, 1.0, h, "移动后新位置点选命中")
    box = hit_test_box(doc, 4990, 2990, 5020, 3010)
    check("移动后新位置框选命中", h in box, str(box))
    old_box = hit_test_box(doc, -5, -5, 15, 5)
    check("移动后旧位置框选不命中", h not in old_box, str(old_box))
    snap = SnapEngine().query(doc, 5005, 3000, 12, 60.0)
    check("移动后新位置捕捉命中", snap is not None and snap.handle == h,
          str(snap))
    doc.close()

    print()
    print("=" * 72)
    print("2. 撤销/重做后空间索引恢复")
    print("=" * 72)
    doc, e = new_doc()
    e.draw_line((0, 0), (10, 0))
    h = last_handle(doc)
    e.run(MoveCommand([h], 5000.0, 3000.0))
    e.undo()
    assert_hit(doc, 5, 0, 1.0, h, "撤销后旧位置命中")
    assert_no_hit(doc, 5005, 3000, 1.0, h, "撤销后新位置不命中")
    e.redo()
    assert_hit(doc, 5005, 3000, 1.0, h, "重做后新位置命中")
    assert_no_hit(doc, 5, 0, 1.0, h, "重做后旧位置不命中")
    doc.close()

    print()
    print("=" * 72)
    print("3. 删除/撤销删除同步 _dead_rows 与 spatial._dead")
    print("=" * 72)
    doc, e = new_doc()
    e.draw_line((0, 0), (10, 0))
    h = last_handle(doc)
    r = doc.registry.row_of(h)
    e.run(DeleteCommand([h]))
    assert_no_hit(doc, 5, 0, 1.0, h, "删除后不可选中")
    check("删除后 _dead_rows 包含行", r in getattr(doc, "_dead_rows", set()),
          str(getattr(doc, "_dead_rows", None)))
    check("删除后 spatial._dead 包含行", r in doc.spatial._dead,
          str(doc.spatial._dead))
    e.undo()
    assert_hit(doc, 5, 0, 1.0, h, "撤销删除后可选中")
    check("撤销删除后 _dead_rows 不含行", r not in getattr(doc, "_dead_rows", set()),
          str(getattr(doc, "_dead_rows", None)))
    check("撤销删除后 spatial._dead 不含行", r not in doc.spatial._dead,
          str(doc.spatial._dead))
    e.redo()
    assert_no_hit(doc, 5, 0, 1.0, h, "重做删除后不可选中")
    doc.close()

    print()
    print("=" * 72)
    print("4. 旋转/缩放/夹点后新位置可选")
    print("=" * 72)
    doc, e = new_doc()
    e.draw_line((0, 0), (10, 0))
    h = last_handle(doc)
    e.run(RotateCommand([h], 0.0, 0.0, 90.0))
    assert_hit(doc, 0, 5, 1.0, h, "旋转后新位置命中")
    assert_no_hit(doc, 5, 0, 1.0, h, "旋转后旧位置不命中")
    e.undo()
    e.run(ScaleCommand([h], 0.0, 0.0, 10.0))
    assert_hit(doc, 50, 0, 2.0, h, "缩放后新位置命中")
    e.undo()
    e.run(GripCommand(h, 1, 20.0, 0.0))
    assert_hit(doc, 15, 0, 1.0, h, "夹点拖动后新位置命中")
    # 线被拉长到 x=20，旧中点 x=5 仍在实体上；真正离开实体的是旧端点附近。
    assert_no_hit(doc, 10, 0.6, 0.5, h, "夹点拖动后旧端点外侧不命中")
    doc.close()

    print()
    print("=" * 72)
    print("5. 复制新增实体可选，原实体仍可选")
    print("=" * 72)
    doc, e = new_doc()
    e.draw_line((0, 0), (10, 0))
    h = last_handle(doc)
    msg = e.copy([h], 100.0, 0.0)
    check("复制返回成功", "复制" in msg, msg)
    assert_hit(doc, 5, 0, 1.0, h, "复制后原实体仍可选")
    hits = hit_test(doc, 105, 0, 1.0)
    check("复制后新实体可选", len(hits) >= 1 and h not in hits, str(hits))
    doc.close()

    print()
    ok = all(x[1] for x in results)
    total = len(results)
    passed = sum(1 for x in results if x[1])
    print(f"结论：{'通过' if ok else '失败'} {passed}/{total}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
