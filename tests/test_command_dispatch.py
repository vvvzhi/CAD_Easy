"""M7 验收：统一命令调度器（文本命令解析 + 执行）。

判据：
  1. 全部命令名与别名可解析；未知命令给出帮助提示
  2. 带参数的 LINE/CIRCLE/ARC/PL/MOVE/COPY/ROTATE/SCALE/OFFSET/ARRAY 直接执行
  3. 无参数命令进入与工具栏完全相同的画布工具（单一状态机）
  4. 空回车重复上一条；? 输出帮助；U/RE/E 走 Editor
  5. 错误输入不抛异常，返回 error 结果
  6. 命令行面板的输入信号接到调度器（GUI 测试在 test_command_dispatch_gui）
"""
from __future__ import annotations

import math
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])

from app.command import Editor
from app.command.dispatch import CommandDispatcher, canonical, commands
from app.command.mirror import MirrorCommand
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


def handle_of_type(doc, typ: str) -> str:
    F = doc.fast
    for i in range(len(F)):
        if F.types[i].decode("ascii", "replace").strip() == typ:
            return bytes(F.handles[i]).decode("ascii", "replace").rstrip("\0")
    raise KeyError(typ)


def new_doc():
    import ezdxf

    path = Path(tempfile.mkdtemp(prefix="cad_easy_m7_")) / "empty.dxf"
    ezdxf.new("R2018", setup=True).saveas(str(path), encoding="utf-8")
    d = Document.open_fast(path)
    ed = Editor(d)
    return d, ed


def new_doc_with_block():
    """带一个具名块 PART 的文档（INSERT 命令测试用）。"""
    import ezdxf

    path = Path(tempfile.mkdtemp(prefix="cad_easy_m7blk_")) / "blk.dxf"
    e = ezdxf.new("R2018", setup=True)
    blk = e.blocks.new("PART")
    blk.add_line((0, 0), (10, 0))
    blk.add_line((10, 0), (10, 5))
    blk.add_line((10, 5), (0, 5))
    e.saveas(str(path), encoding="utf-8")
    d = Document.open_fast(path)
    ed = Editor(d)
    return d, ed


def main() -> int:
    print("=" * 78)
    print("M7：统一命令调度器")
    print("=" * 78)

    # ---------------------------------------------------------------- 1 解析
    print()
    print("=" * 78)
    print("1. 命令名 / 别名解析")
    print("=" * 78)
    table = commands()
    check("命令表覆盖四类核心 + 编辑",
          {"LINE", "CIRCLE", "MOVE", "MIRROR", "OFFSET", "TRIM",
           "RECTARRAY", "POLARARRAY"} <= set(table))
    for alias, expected in [("L", "LINE"), ("c", "CIRCLE"), ("CO", "COPY"),
                            ("MI", "MIRROR"), ("OF", "OFFSET"),
                            ("AR-R", "RECTARRAY"), ("?", "HELP")]:
        check(f"{alias} → {expected}", canonical(alias) == expected)
    check("未知命令返回 None", canonical("NOPE") is None)

    # 六种标注都能从命令行进入（与「绘制」菜单一一对应）
    for alias, expected in [("DLI", "DIMLINEAR"), ("DAL", "DIMALIGNED"),
                            ("DAN", "DIMANGULAR"), ("DRA", "DIMRADIUS"),
                            ("DDI", "DIMDIAMETER"), ("DOR", "DIMORDINATE")]:
        check(f"标注 {alias} → {expected}", canonical(alias) == expected)
    d0, ed0 = new_doc()
    disp0 = CommandDispatcher(ed0)
    for name, tool in [("DLI", "dimlinear"), ("DAL", "dimaligned"),
                       ("DAN", "dimangular"), ("DRA", "dimradius"),
                       ("DDI", "dimdiameter"), ("DOR", "dimordinate")]:
        r = disp0.execute(name)
        check(f"{name} 进入画布工具 {tool}",
              r.kind == "tool" and r.tool == tool,
              f"{r.kind}/{r.tool}")

    # ---------------------------------------------------------------- 2 绘图
    print()
    print("=" * 78)
    print("2. 绘图命令（带参数直接执行）")
    print("=" * 78)
    d, ed = new_doc()
    disp = CommandDispatcher(ed)
    r = disp.execute("L 10,20 30,40")
    check("LINE 执行", r.kind == "executed", r.message)
    F = ed.table.F
    r0 = 0
    check("LINE 坐标正确",
          approx(F.p0x[r0], 10) and approx(F.p1y[r0], 40),
          f"{float(F.p0x[r0])},{float(F.p1y[r0])}")
    check("CIRCLE 执行", disp.execute("C (0,0) 5").kind == "executed")
    r1 = 1
    check("CIRCLE 半径", approx(float(F.radius[r1]), 5))
    check("ARC 执行",
          disp.execute("A 0,0 5,0 0,5").kind == "executed")
    check("PL 执行",
          disp.execute("PL 0,0 10,0 10,10").kind == "executed")
    check("TEXT 执行",
          disp.execute("T 1,2 2.5 中文测试").kind == "executed")
    d.close()

    # ---------------------------------------------------------------- 3 工具
    print()
    print("=" * 78)
    print("3. 无参数 → 工具（与按钮同源）")
    print("=" * 78)
    d, ed = new_doc()
    disp = CommandDispatcher(ed)
    for cmd, tool in [("L", "line"), ("C", "circle"), ("A", "arc"),
                      ("PL", "polyline"), ("M", "move"), ("CO", "copy"),
                      ("RO", "rotate"), ("SC", "scale"), ("MI", "mirror"),
                      ("OF", "offset"), ("TR", "trim")]:
        r = disp.execute(cmd)
        check(f"{cmd} → 工具 {tool}", r.kind == "tool" and r.tool == tool,
              f"{r.kind}/{r.tool}")
    d.close()

    # ---------------------------------------------------------------- 4 变换
    print()
    print("=" * 78)
    print("4. 变换命令（选择集 + 参数）")
    print("=" * 78)
    d, ed = new_doc()
    ed.draw_line((0, 0), (10, 0))
    h = handle_of_type(d, "LINE")
    disp = CommandDispatcher(ed, lambda: [h])
    F = ed.table.F
    r = 0
    disp.execute("M 100,200")
    check("MOVE dx,dy", approx(F.p0x[r], 100) and approx(F.p0y[r], 200))
    disp.execute("U")
    check("U 撤销", approx(F.p0x[r], 0))
    disp.execute("M 0,0 5,5")
    check("MOVE 基点目标", approx(F.p0x[r], 5) and approx(F.p0y[r], 5))
    disp.execute("U")
    disp.execute("CO 20,0")
    check("COPY 生成新实体", len(F) == 2)
    disp.execute("U")
    disp.execute("RO 0,0 90")
    check("ROTATE 90°",
          approx(F.p1x[r], 0, 1e-6) and approx(F.p1y[r], 10))
    disp.execute("U")
    disp.execute("SC 0,0 2")
    check("SCALE ×2", approx(F.p1x[r], 20))
    disp.execute("U")
    disp.execute("MI 0,0 1,0")
    check("MIRROR 关于 Y 轴", approx(F.p0x[r], 0) and approx(F.p1x[r], -10))
    disp.execute("U")
    disp.execute("OF 3")
    check("OFFSET 生成副本", len(F) == 2)
    disp.execute("U")
    disp.execute("AR-R 2 2 10 10")
    check("矩形阵列生成 3 副本", len(F) == 4, str(len(F)))
    disp.execute("U")
    disp.execute("AR-P 4 360")
    check("环形阵列生成 3 副本", len(F) == 4, str(len(F)))
    d.close()

    # ---------------------------------------------------------------- 5 历史/错误
    print()
    print("=" * 78)
    print("5. 空回车重复 / 帮助 / 错误")
    print("=" * 78)
    d, ed = new_doc()
    disp = CommandDispatcher(ed)
    check("空输入无历史 → noop", disp.execute("").kind == "noop")
    r = disp.execute("C 0,0 7")
    check("首次命令执行", r.kind == "executed")
    n = len(ed.table.F)
    check("空回车重复上一条", disp.execute("").kind == "executed"
          and len(ed.table.F) == n + 1, str(len(ed.table.F)))
    r = disp.execute("?")
    check("? 输出帮助", r.kind == "help" and "LINE" in r.message)
    r = disp.execute("NOPE")
    check("未知命令报错", r.kind == "error" and "未知命令" in r.message)
    r = disp.execute("L 1 2 3")
    check("非法坐标报错", r.kind == "error")
    r = disp.execute("M 1,2")       # 无选择集
    check("无选择集报错", r.kind == "error" and "选中" in r.message)
    r = disp.execute("Z")
    check("Z 缩放至范围 → special", r.kind == "special" and r.tool == "fit")
    d.close()

    # ---------------------------------------------------------------- 6 INSERT
    print()
    print("=" * 78)
    print("6. INSERT：命令行插入块")
    print("=" * 78)
    d, ed = new_doc_with_block()
    disp = CommandDispatcher(ed)
    check("I 别名 → INSERT", canonical("I") == "INSERT")
    check("BL 别名 → BLOCKS", canonical("BL") == "BLOCKS")

    r = disp.execute("BL")
    check("BL 列出可用块", r.kind == "help" and "PART" in r.message,
          r.message.replace("\n", " / ")[:70])

    r = disp.execute("I")
    check("I 不带参数 → 弹出块列表", r.kind == "special"
          and r.tool == "insert_menu", f"{r.kind}/{r.tool}")

    r = disp.execute("I PART 10,20")
    check("I 块名 x,y 插入成功", r.kind == "executed", r.message)
    F = ed.table.F
    rows = [i for i in range(len(F))
            if F.types[i].decode("ascii", "replace").strip() == "INSERT"]
    check("模型空间多了一条 INSERT", len(rows) >= 1, str(len(rows)))
    if rows:
        rr = rows[-1]
        check("插入点正确",
              approx(float(F.p0x[rr]), 10) and approx(float(F.p0y[rr]), 20),
              f"{float(F.p0x[rr])},{float(F.p0y[rr])}")

    r = disp.execute("I PART 100,100 2")
    check("I 带比例", r.kind == "executed", r.message)
    r = disp.execute("I PART 200,200 1.5 45")
    check("I 带比例与旋转", r.kind == "executed", r.message)

    r = disp.execute("I NOSUCHBLOCK 0,0")
    check("不存在的块报错", r.kind == "error" and "没有块" in r.message,
          r.message)
    r = disp.execute("I *D1 0,0")
    check("匿名块被拒", r.kind == "error", r.message)
    r = disp.execute("I PART")
    check("缺坐标报错", r.kind == "error" and "用法" in r.message, r.message)

    n_before = len(ed.table.F)
    r = disp.execute("I PART 5,5")
    r = disp.execute("U")
    check("撤销插入", r.kind == "executed" and len(ed.table.F) <= n_before,
          str(len(ed.table.F)))

    # 命令行插入的实体必须能落盘（与 Editor.draw_insert 同一条通路）
    import ezdxf as _ezdxf

    out = Path(tempfile.mkdtemp(prefix="cad_easy_m7ins_")) / "out.dxf"
    disp.execute("I PART 777,888 2 30")
    d.save(out)
    d.close()
    d2 = Document.open_fast(out)
    F2 = d2.fast
    rows2 = [i for i in range(len(F2))
             if F2.types[i].decode("ascii", "replace").strip() == "INSERT"
             and abs(float(F2.p0x[i]) - 777) < 1e-9
             and abs(float(F2.p0y[i]) - 888) < 1e-9]
    check("命令行插入保存后重开仍存在", len(rows2) == 1,
          f"匹配 {len(rows2)} 行")
    e2 = _ezdxf.readfile(str(out))
    check("ezdxf audit 0 错", len(e2.audit().errors) == 0,
          str(len(e2.audit().errors)))
    d2.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
