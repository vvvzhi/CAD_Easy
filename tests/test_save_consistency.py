"""保存链路状态闭环：连续保存 / 另存为 / 撤销 / 克隆高危路径。

═══ 为什么单独立一节 ═══
架构审查用最小复现抓到两个「保存成功但改动丢失」级缺陷：

  P0-1  `_after_save()` 只改 `doc.path`，不重绑 `fast.src`
        → 另存为后再保存，第二次只叠加新 patch，第一次改动丢失。
  P0-2  原地保存改变源文件 mtime → `check_fresh()` 失败 → 静默退回
        完整路径；完整路径从不应用 `_pending_patch`，第二次改动丢失。
  P0-4  `_clone_composite()` 从磁盘原文克隆，只叠加本次复制位移，
        不叠加源行累计的 `xlat/xform` → 移动后再复制，副本错位。

这些缺陷的共同症状：文件合法、audit 0 错、只有「保存后重开」才看得见。
本测试把每条路径固定成回归用例。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

import ezdxf
from unittest.mock import patch

from app.command import Editor
from app.io.fast_write import WriteError
from app.command.draw import DeleteCommand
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


def fixture() -> tuple[Path, Path]:
    """两条 LINE + 一个 PART 块引用。返回 (源路径, 临时目录)。"""
    d = ezdxf.new("R2018", setup=True)
    msp = d.modelspace()
    msp.add_line((0, 0), (10, 0))
    msp.add_line((100, 0), (110, 0))
    blk = d.blocks.new("PART")
    blk.add_line((0, 0), (5, 0))
    msp.add_blockref("PART", (0, 0))
    tmp = Path(tempfile.mkdtemp(prefix="cad_easy_save_consistency_"))
    src = tmp / "src.dxf"
    d.saveas(str(src), encoding="utf-8")
    return src, tmp


def handle(doc, row: int) -> str:
    return bytes(doc.fast.handles[row]).decode("ascii", "replace").rstrip("\0")


def reopen(path: Path) -> Document:
    return Document.open_fast(path)


def x_of(doc, row: int) -> float:
    return float(doc.fast.p0x[row])


def main() -> int:
    print("=" * 78)
    print("保存链路状态闭环")
    print("=" * 78)

    # ---------------------------------------------------------------- 1
    print()
    print("-" * 78)
    print("1. 另存为 → 编辑 → 再保存：两次改动都在")
    print("-" * 78)
    src, tmp = fixture()
    a = tmp / "a.dxf"
    b = tmp / "b.dxf"
    doc = Document.open_fast(src)
    ed = Editor(doc)
    ed.move([handle(doc, 0)], 5, 0)
    doc.save(a)                                    # 另存为
    check("另存为后 src 重绑到新文件",
          Path(doc.fast.src.path).resolve() == a.resolve(),
          str(doc.fast.src.path))
    ed.move([handle(doc, 1)], 105, 0)
    doc.save(b)                                    # 再另存为
    d2 = reopen(b)
    check("另存为后第一次改动保留", abs(x_of(d2, 0) - 5.0) < 1e-9,
          f"x0={x_of(d2, 0)}")
    check("另存为后第二次改动保留", abs(x_of(d2, 1) - 205.0) < 1e-9,
          f"x1={x_of(d2, 1)}")
    d2.close()
    doc.close()

    # ---------------------------------------------------------------- 2
    print()
    print("-" * 78)
    print("2. 原地连续保存 3 次：每次都走快速路径，改动全部落盘")
    print("-" * 78)
    src, tmp = fixture()
    doc = Document.open_fast(src)
    ed = Editor(doc)
    for i in range(3):
        ed.move([handle(doc, i)], 10 * (i + 1), 0)
        doc.save(src)
        check(f"第 {i + 1} 次保存未 fallback",
              doc.fast_save_fallback is None, str(doc.fast_save_fallback))
    d2 = reopen(src)
    # fixture 第二行起点是 x=100，所以三次移动后的坐标是 10/120/30。
    expected = [10.0, 120.0, 30.0]
    ok = all(abs(x_of(d2, i) - expected[i]) < 1e-9 for i in range(3))
    check("原地连续保存三次改动都在", ok,
          f"x={[x_of(d2, i) for i in range(3)]}")
    d2.close()
    doc.close()

    # ---------------------------------------------------------------- 3
    print()
    print("-" * 78)
    print("3. 保存 → 撤销 → 再保存：撤销生效")
    print("-" * 78)
    src, tmp = fixture()
    doc = Document.open_fast(src)
    ed = Editor(doc)
    ed.move([handle(doc, 0)], 7, 0)
    doc.save(src)
    ed.undo()
    doc.save(src)
    d2 = reopen(src)
    check("保存后撤销落盘", abs(x_of(d2, 0)) < 1e-9,
          f"x0={x_of(d2, 0)}")
    d2.close()
    doc.close()

    # ---------------------------------------------------------------- 4
    print()
    print("-" * 78)
    print("4. 复合实体移动后再复制：保存重开后副本位置正确")
    print("-" * 78)
    src, tmp = fixture()
    doc = Document.open_fast(src)
    ed = Editor(doc)
    h = handle(doc, 2)                             # INSERT
    ed.move([h], 100, 0)
    ed.copy([h], 0, 50)
    row_c = len(doc.fast) - 1
    check("内存副本位置正确",
          abs(x_of(doc, row_c) - 100.0) < 1e-9,
          f"x={x_of(doc, row_c)}")
    out = tmp / "copied.dxf"
    doc.save(out)
    d2 = reopen(out)
    ins = [i for i in range(len(d2.fast))
           if d2.fast.types[i].decode("ascii", "replace").strip() == "INSERT"]
    check("副本行数正确", len(ins) == 2, str(len(ins)))
    ok = (abs(x_of(d2, ins[0]) - 100.0) < 1e-9
          and abs(x_of(d2, ins[1]) - 100.0) < 1e-9)
    check("重开后源与副本都保留移动量", ok,
          f"x={[x_of(d2, i) for i in ins]}")
    e = ezdxf.readfile(str(out))
    check("复合实体复制后 audit 0 错", not e.audit().errors,
          str(e.audit().errors[:2]))
    d2.close()
    doc.close()

    # ---------------------------------------------------------------- 5
    print()
    print("-" * 78)
    print("5. 追加实体属性改动 → 保存 → 重开：属性保留（防回归）")
    print("-" * 78)
    src, tmp = fixture()
    doc = Document.open_fast(src)
    ed = Editor(doc)
    ed.draw_line((50, 50), (60, 60))
    row = len(doc.fast) - 1
    ed.set_properties([handle(doc, row)], color=1)
    out = tmp / "props.dxf"
    doc.save(out)
    d2 = reopen(out)
    check("追加实体颜色保留", int(d2.fast.colors[-1]) == 1,
          str(d2.fast.colors[-1]))
    d2.close()
    doc.close()

    # ---------------------------------------------------------------- 6
    print()
    print("-" * 78)
    print("6. LWPOLYLINE 保存 → 撤销 → 再保存：顶点池索引正确（防回归）")
    print("-" * 78)
    d = ezdxf.new("R2018", setup=True)
    msp = d.modelspace()
    msp.add_lwpolyline([(0, 0), (10, 0), (10, 10)])
    msp.add_lwpolyline([(100, 100), (110, 100), (110, 110)])
    tmp = Path(tempfile.mkdtemp(prefix="cad_easy_save_poly_"))
    src = tmp / "poly.dxf"
    d.saveas(str(src), encoding="utf-8")
    doc = Document.open_fast(src)
    ed = Editor(doc)
    ed.move([handle(doc, 0)], 7, 0)
    doc.save(src)
    ed.undo()
    doc.save(src)
    d2 = reopen(src)
    got = [float(x) for x in d2.fast.vert_x[:3]]
    ok = all(abs(a - b) < 1e-9 for a, b in zip(got, [0.0, 10.0, 10.0]))
    check("撤销后顶点回到原值", ok, f"x={got}")
    got2 = [float(x) for x in d2.fast.vert_x[3:6]]
    ok2 = all(abs(a - b) < 1e-9 for a, b in zip(got2, [100.0, 110.0, 110.0]))
    check("未编辑的多段线不受影响", ok2, f"x={got2}")
    d2.close()
    doc.close()

    # ---------------------------------------------------------------- 7
    print()
    print("-" * 78)
    print("7. P0-3：快速保存失败时，有/无未保存改动的处理")
    print("-" * 78)
    src, tmp = fixture()
    doc = Document.open_fast(src)
    ed = Editor(doc)
    ed.move([handle(doc, 0)], 3, 0)
    with patch("app.io.fast_write.save_dxf",
               side_effect=WriteError("模拟布局失效")):
        try:
            doc.save(src)
            check("有未保存改动时拒绝 fallback", False, "静默回退会丢改动")
        except WriteError:
            check("有未保存改动时拒绝 fallback", True)
    doc.close()

    doc = Document.open_fast(src)       # 干净文档：无改动
    with patch("app.io.fast_write.save_dxf",
               side_effect=WriteError("模拟布局失效")):
        try:
            doc.save(src)
            check("无改动时安全 fallback 且留痕",
                  doc.fast_save_fallback is not None,
                  str(doc.fast_save_fallback))
        except Exception as exc:
            check("无改动时安全 fallback 且留痕", False,
                  f"{type(exc).__name__}: {exc}")
    doc.close()

    # ---------------------------------------------------------------- 8
    print()
    print("-" * 78)
    print("8. 语义属性保存 → 撤销 → 再保存：文字/颜色/线宽都回退")
    print("-" * 78)
    src, tmp = fixture()
    doc = Document.open_fast(src)
    ed = Editor(doc)
    # 文字：用独立夹具（fixture 里没有 TEXT）
    dtext = ezdxf.new("R2018", setup=True)
    dtext.modelspace().add_text("OLD", height=10,
                                dxfattribs={"insert": (0, 0)})
    text_src = tmp / "text.dxf"
    dtext.saveas(str(text_src), encoding="utf-8")
    tdoc = Document.open_fast(text_src)
    ted = Editor(tdoc)
    ted.set_text(handle(tdoc, 0), "NEW")
    tdoc.save(text_src)
    ted.undo()
    tdoc.save(text_src)
    rd = ezdxf.readfile(str(text_src))
    texts = [e.dxf.text for e in rd.modelspace().query("TEXT")]
    check("文字撤销后落盘", texts == ["OLD"], str(texts))
    tdoc.close()

    # 颜色 + 线宽：源文件里缺省（BYLAYER），编辑写入组码 62/370，
    # 保存后撤销必须把它们真正删掉，不能写一个默认值残留。
    pdoc = Document.open_fast(src)
    ped = Editor(pdoc)
    h0 = handle(pdoc, 0)
    ped.set_properties([h0], color=1, lineweight=50)
    pdoc.save(src)
    r1 = reopen(src)
    check("保存后颜色/线宽写入",
          int(r1.fast.colors[0]) == 1 and int(r1.fast.lineweights[0]) == 50,
          f"color={r1.fast.colors[0]} lw={r1.fast.lineweights[0]}")
    r1.close()
    ped.undo()
    pdoc.save(src)
    r2 = ezdxf.readfile(str(src))
    ent = next(iter(r2.modelspace().query("LINE")))
    check("颜色撤销后落盘（随层）", ent.dxf.color == 256,
          str(ent.dxf.color))
    check("线宽撤销后落盘（随层）", ent.dxf.lineweight in (0, -1),
          str(ent.dxf.lineweight))
    pdoc.close()
    doc.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed}")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
