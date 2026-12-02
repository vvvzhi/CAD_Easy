"""「删除 + 保存」高危路径补强（M3d 教训）。

═══ 为什么单独立一节 ═══

M3d 抓到过两个**数据静默丢失**级缺陷，共同症状是「删了、保存成功、
重开还在」，而且 DXF 语法合法、ezdxf audit 0 错：

  ① `_drop_mask()` 对追加行越界过滤 → 保存直接 ValueError 崩溃
  ② `_append_rows()` 只按行号范围枚举，不看 `_dead_rows`
     → 被逻辑删除的追加实体被重新写回文件

当时只修了 DIMENSION 一条路径并写进 `test_dimension.py` §9。之后新增的
INSERT / HATCH 走的是 `_clone_payloads` 通道（自带完整标签），与 DIMENSION
的 `_dim_payloads` 是两条不同的字节生成路径——**「理论上一并修好了」不等于
测过**。本测试把四类实体放在同一套判据下逐一验证：

    A. 追加 → 删除 → 保存 → 重开：实体消失、无残留字节、audit 0 错
    B. 撤销删除 → 保存 → 重开：实体回来（payload 与 dead 集合同步恢复）
    C. 混合删（普通 + 复合）→ 保存：只有未删的留下
    D. 删源实体（行号 < n_src）+ 删追加实体混合

任何一条出现「保存后仍在 / 撤销后没回来 / audit 报错」都说明
`_dead_rows` 没有贯穿所有下游字节生成器。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

import ezdxf

from app.command import Editor
from app.command.draw import DrawCommand, DeleteCommand
from app.kernel.document import Document
from app.ui.canvas import _dim_params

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


def fixture(with_block: bool = True) -> Path:
    d = ezdxf.new("R2018", setup=True)
    msp = d.modelspace()
    # 两条源实体：一条普通线、一条已有的 INSERT（用于 D 组）
    msp.add_line((-100, -100), (-50, -100))
    if with_block:
        blk = d.blocks.new("PART")
        blk.add_line((0, 0), (10, 0))
        blk.add_line((10, 0), (10, 5))
        msp.add_blockref("PART", (-100, -200))
    p = Path(tempfile.mkdtemp(prefix="cad_easy_del_")) / "src.dxf"
    d.saveas(str(p), encoding="utf-8")
    return p


def handle_at(doc, row: int) -> str:
    return bytes(doc.fast.handles[row]).decode("ascii", "replace").rstrip("\0")


def type_rows(doc, typ: str) -> list[int]:
    F = doc.fast
    return [i for i in range(len(F))
            if F.types[i].decode("ascii", "replace").strip() == typ]


def save_read(doc, path: Path):
    out = doc.save(path)
    e = ezdxf.readfile(str(out))
    return out, e


def main() -> int:
    print("=" * 78)
    print("删除 + 保存：新增实体高危路径补强")
    print("=" * 78)

    # ---------------------------------------------------------------- A/B
    cases = [
        ("LINE", "普通实体", lambda ed: ed.draw_line((1, 1), (50, 1))),
        ("INSERT", "块引用（_clone_payloads）",
         lambda ed: ed.draw_insert("PART", (100, 100))),
        ("HATCH", "实心填充（_clone_payloads）",
         lambda ed: ed.draw_hatch([(200, 0), (230, 0), (230, 20), (200, 20)])),
        ("DIMENSION", "标注（_dim_payloads）",
         lambda ed: ed.run(DrawCommand(
             "DIMLINEAR", _dim_params(
                 "dimlinear", [(0, 0), (300, 0), (150, 100)])))),
    ]
    for typ, label, make in cases:
        print()
        print("-" * 78)
        print(f"A/B  {typ}：{label}")
        print("-" * 78)
        src = fixture(with_block=(typ == "INSERT"))
        doc = Document.open_fast(src)
        ed = Editor(doc)
        n_src = int(doc.fast.src.eb0.size)
        make(ed)
        rows = type_rows(doc, typ)
        check(f"追加 {typ} 成功", len(rows) >= 1, str(len(rows)))
        # 删除前的模型空间同类实体数。fixture 里本就有源 LINE / INSERT，
        # 断言必须用「差一个 / 回到原数」而不是绝对 0/1，否则会把
        # 「源实体还在」误判成缺陷。
        n_before = len(rows)
        r = rows[-1]
        check(f"{typ} 在源实体数之后", r >= n_src,
              f"行 {r} / 源 {n_src}")
        h = handle_at(doc, r)

        # A：删除 → 保存 → 重开（数量必须恰好少一条）
        ed.run(DeleteCommand([h]))
        out = src.parent / f"del_{typ}.dxf"
        try:
            out2, e = save_read(doc, out)
            n = len(list(e.modelspace().query(typ)))
            check(f"删除 {typ} 后保存不崩溃", True)
            check(f"重开后 {typ} 恰好少一条", n == n_before - 1,
                  f"{n}（删除前 {n_before}）")
            check(f"{typ} audit 0 错", not e.audit().errors,
                  str(e.audit().errors[:2]))
        except Exception as ex:                          # noqa: BLE001
            check(f"删除 {typ} 后保存不崩溃", False,
                  f"{type(ex).__name__}: {ex}")
            doc.close()
            continue

        # 残留字节：只有源里本就没有该类实体时才能这样查。
        # INSERT 的源里本就有 PART（块定义 + 引用），字节计数必然非 0，
        # 靠上面的实体数差已足以验证追加引用没被写回。
        blob = out.read_bytes()
        if typ == "HATCH":
            check("无残留填充边界顶点", b"230" not in blob,
                  f"{blob.count(b'230')} 处")

        # B：撤销 → 保存 → 重开（数量必须回到删除前）
        ed.undo()
        out3 = src.parent / f"undo_{typ}.dxf"
        try:
            _, e3 = save_read(doc, out3)
            n3 = len(list(e3.modelspace().query(typ)))
            check(f"撤销删除后 {typ} 回到文件", n3 == n_before,
                  f"{n3}（删除前 {n_before}）")
            check(f"撤销后 {typ} audit 0 错", not e3.audit().errors,
                  str(e3.audit().errors[:2]))
        except Exception as ex:                          # noqa: BLE001
            check(f"撤销删除后 {typ} 回到文件", False,
                  f"{type(ex).__name__}: {ex}")
        doc.close()

    # ---------------------------------------------------------------- C
    print()
    print("-" * 78)
    print("C. 混合删除：四种追加实体只删两条")
    print("-" * 78)
    src = fixture()
    doc = Document.open_fast(src)
    ed = Editor(doc)
    ed.draw_line((1, 1), (20, 1))
    ed.draw_insert("PART", (50, 50))
    ed.draw_hatch([(80, 0), (100, 0), (100, 20), (80, 20)])
    ed.run(DrawCommand("DIMLINEAR", _dim_params(
        "dimlinear", [(0, 0), (200, 0), (100, 80)])))
    hs = {}
    for typ in ("LINE", "INSERT", "HATCH", "DIMENSION"):
        rows = type_rows(doc, typ)
        hs[typ] = handle_at(doc, rows[-1])
    check("四种实体都在", all(hs.values()), str(hs))

    # 删 LINE + HATCH，保留 INSERT + DIMENSION
    ed.run(DeleteCommand([hs["LINE"], hs["HATCH"]]))
    out = src.parent / "mixed.dxf"
    _, e = save_read(doc, out)
    got = {t: len(list(e.modelspace().query(t))) for t in hs}
    # fixture 里本就有 1 条源 LINE 和 1 条源 INSERT，所以用「删一条少一条」判据
    check("删掉的 LINE 恰好少一条", got["LINE"] == 1, str(got))
    check("删掉的 HATCH 恰好少一条", got["HATCH"] == 0, str(got))
    check("保留的 INSERT 一条不少", got["INSERT"] == 2, str(got))
    check("保留的 DIMENSION 一条不少", got["DIMENSION"] == 1, str(got))
    check("混合场景 audit 0 错", not e.audit().errors,
          str(e.audit().errors[:2]))

    ed.undo()
    _, e2 = save_read(doc, src.parent / "mixed_undo.dxf")
    got2 = {t: len(list(e2.modelspace().query(t))) for t in hs}
    check("撤销后 LINE 回来", got2["LINE"] >= 2, str(got2))
    check("撤销后 HATCH 回来", got2["HATCH"] == 1, str(got2))
    doc.close()

    # ---------------------------------------------------------------- D
    print()
    print("-" * 78)
    print("D. 源实体 + 追加实体混合删除")
    print("-" * 78)
    src = fixture()
    doc = Document.open_fast(src)
    ed = Editor(doc)
    n_src = int(doc.fast.src.eb0.size)
    ed.draw_line((1, 1), (20, 1))
    ed.draw_insert("PART", (50, 50))
    new_line = type_rows(doc, "LINE")[-1]
    new_ins = type_rows(doc, "INSERT")[-1]
    check("新增行都在源实体之后", new_line >= n_src and new_ins >= n_src,
          f"{new_line}/{new_ins} vs {n_src}")
    # 源实体的 LINE（行 0）+ 追加的 INSERT
    src_line_h = handle_at(doc, 0)
    ed.run(DeleteCommand([src_line_h, handle_at(doc, new_ins)]))
    out = src.parent / "mixedsrc.dxf"
    try:
        _, e = save_read(doc, out)
        lines = list(e.modelspace().query("LINE"))
        ins = list(e.modelspace().query("INSERT"))
        # fixture 里各有一条源 LINE / 源 INSERT，删除一条后剩 1
        check("源 LINE 被删掉", len(lines) == 1, str(len(lines)))
        check("追加 INSERT 被删掉", len(ins) == 1, str(len(ins)))
        check("源+追加混合 audit 0 错", not e.audit().errors,
              str(e.audit().errors[:2]))
    except Exception as ex:                              # noqa: BLE001
        check("源+追加混合保存不崩溃", False,
              f"{type(ex).__name__}: {ex}")
    doc.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
