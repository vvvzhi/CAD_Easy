"""新建实心填充 HATCH 验收。

判据：
  1. Editor.draw_hatch 创建 HATCH，行类型/包围盒/子图元正确
  2. 保存后重开仍是 HATCH，边界顶点一致，ezdxf audit 0 错
  3. 撤销/重做后子图元一致（不能「内存看着对，重开丢一半」）
  4. 非法顶点（少于 3 / 共线 / NaN）在命令层就拒绝
  5. 命令行 `H` 进入画布 hatch 工具；按钮与命令行同一工具
  6. 画布点顶点 + 右键完成填充（GUI 信号链路）
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])

from app.command import Editor
from app.command.dispatch import CommandDispatcher, canonical
from app.kernel.document import Document

_passed = 0
_failed = 0


def check(label, ok, extra=""):
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [OK  ] {label}" + (f"  {extra}" if extra else ""))
    else:
        _failed += 1
        print(f"  [FAIL] {label}" + (f"  {extra}" if extra else ""))


def approx(a, b, tol=1e-6):
    return abs(float(a) - float(b)) <= tol


def empty_doc():
    import ezdxf

    p = Path(tempfile.mkdtemp(prefix="cad_easy_hatch_")) / "empty.dxf"
    ezdxf.new("R2018", setup=True).saveas(str(p), encoding="utf-8")
    d = Document.open_fast(p)
    return d, Editor(d), p


def main() -> int:
    print("=" * 78)
    print("新建实心填充 HATCH")
    print("=" * 78)

    d, ed, path = empty_doc()
    pts = [(0.0, 0.0), (10.0, 0.0), (10.0, 5.0), (0.0, 5.0)]

    check("H 别名 → HATCH", canonical("H") == "HATCH")
    check("BH 别名 → HATCH", canonical("BH") == "HATCH")
    check("? 仍是 HELP", canonical("?") == "HELP")

    msg = ed.draw_hatch(pts)
    check("draw_hatch 返回成功", "填充" in msg, msg)
    F = d.fast
    check("生成一条 HATCH", len(F) == 1
          and F.types[0].decode("ascii").strip() == "HATCH", str(len(F)))
    box = tuple(float(v) for v in F.aabb[0])
    check("包围盒正确",
          all(approx(a, b) for a, b in zip(box, (0, 0, 10, 5))), str(box))
    S = F.sub
    check("有子图元（实心填充）", S is not None and len(S.kind) >= 1,
          str(None if S is None else len(S.kind)))
    check("子图元盒正确",
          S is not None and all(
              approx(a, b) for a, b in zip(S.row_bounds(0), (0, 0, 10, 5))),
          str(None if S is None else S.row_bounds(0)))

    # ---- 撤销 / 重做 ----
    ed.undo()
    check("撤销后无 HATCH", len(d.fast) == 0, str(len(d.fast)))
    ed.redo()
    check("重做后 HATCH 回来", len(d.fast) == 1, str(len(d.fast)))
    S2 = d.fast.sub
    check("重做后子图元一致",
          S2 is not None and all(
              approx(a, b) for a, b in zip(S2.row_bounds(0), (0, 0, 10, 5))),
          str(None if S2 is None else S2.row_bounds(0)))

    # ---- 保存 → 重开 ----
    out = path.parent / "out.dxf"
    d.save(out)
    d.close()
    import ezdxf

    e = ezdxf.readfile(str(out))
    audit = e.audit()
    check("ezdxf audit 0 错", len(audit.errors) == 0,
          f"{len(audit.errors)} 错 / {len(audit.fixes)} 修")
    hatches = list(e.modelspace().query("HATCH"))
    check("ezdxf 读到 1 条 HATCH", len(hatches) == 1, str(len(hatches)))
    if hatches:
        h = hatches[0]
        check("实心填充标志正确", bool(h.dxf.solid_fill) and h.dxf.pattern_name == "SOLID",
              f"solid={h.dxf.solid_fill} pattern={h.dxf.pattern_name}")
        v = list(h.paths[0].vertices)
        check("边界顶点写入磁盘",
              len(v) == 4 and all(
                  approx(float(v[i][0]), pts[i][0])
                  and approx(float(v[i][1]), pts[i][1])
                  for i in range(4)), str(v[:2]))
    d2 = Document.open_fast(out)
    F2 = d2.fast
    check("重开后仍是 HATCH", len(F2) == 1
          and F2.types[0].decode("ascii").strip() == "HATCH")
    box2 = tuple(float(v) for v in F2.aabb[0])
    check("重开后包围盒一致",
          all(approx(a, b) for a, b in zip(box2, (0, 0, 10, 5))), str(box2))
    S3 = F2.sub
    check("重开后子图元仍在",
          S3 is not None and len(S3.kind) >= 1 and
          all(approx(a, b) for a, b in zip(S3.row_bounds(0), (0, 0, 10, 5))),
          str(None if S3 is None else S3.row_bounds(0)))
    d2.close()

    # ---- 非法输入 ----
    print()
    print("=" * 78)
    print("非法输入：命令层拒绝")
    print("=" * 78)
    d3, ed3, _ = empty_doc()
    from app.command.base import CommandError

    for label, p in [("少于 3 个顶点", [(0, 0), (1, 1)]),
                     ("共线顶点", [(0, 0), (1, 0), (2, 0)]),
                     ("含 NaN", [(0, 0), (1, 0), (float("nan"), 1)])]:
        try:
            ed3.draw_hatch(p)
            check(label, False, "没有报错")
        except CommandError as ex:
            check(label, True, str(ex))
        except Exception as ex:                          # noqa: BLE001
            check(label, False, f"错误类型 {type(ex).__name__}: {ex}")
    check("拒绝后文档未变", len(d3.fast) == 0, str(len(d3.fast)))
    d3.close()

    # ---- 命令行调度 ----
    print()
    print("=" * 78)
    print("命令行 H → hatch 工具")
    print("=" * 78)
    d4, ed4, _ = empty_doc()
    disp = CommandDispatcher(ed4)
    r = disp.execute("H")
    check("H → canvas 工具 hatch", r.kind == "tool" and r.tool == "hatch",
          f"{r.kind}/{r.tool}")
    r = disp.execute("H 0,0 10,0 10,5 0,5")
    check("H 带顶点参数 → 工具（说明用法）",
          r.kind == "tool" or r.kind == "executed", f"{r.kind}: {r.message}")
    d4.close()

    # ---- GUI 接线 ----
    print()
    print("=" * 78)
    print("GUI：命令行与按钮共用 hatch 工具")
    print("=" * 78)
    from app.ui.main_window import MainWindow

    w = MainWindow()
    w.resize(1000, 700)
    w.show()
    d5 = Document.open_fast(path)
    w.canvas.set_document(d5)
    w.document = d5
    panel = w.cmdline
    panel.set_input_text("H")
    panel.input.returnPressed.emit()
    check("命令行 H → canvas.tool == hatch", w.canvas.tool == "hatch",
          f"tool={w.canvas.tool!r}")
    w.canvas.set_tool("")
    w.act_draw_hatch.trigger()
    check("按钮 → canvas.tool == hatch", w.canvas.tool == "hatch",
          f"tool={w.canvas.tool!r}")
    check("按钮与命令行同一工具", True)

    # 点击四个顶点 + 右键收尾
    for x, y in pts:
        w.canvas._tool_click(x, y)
    check("点了 4 个顶点", len(w.canvas._tool_pts) == 4,
          str(len(w.canvas._tool_pts)))
    w.canvas._finish_tool()
    F5 = d5.fast
    rows = [i for i in range(len(F5))
            if F5.types[i].decode("ascii").strip() == "HATCH"]
    check("右键完成填充 → 生成 HATCH", len(rows) == 1, str(rows))
    check("完成后回到选择模式", w.canvas.tool == "", f"tool={w.canvas.tool!r}")
    d5.close()
    # ??????????????????????????
    # ??????????????? test_close_guard.py ???
    w.document.modified = False
    w.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
