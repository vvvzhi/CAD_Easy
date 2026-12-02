"""P1-0：新建图纸必须能通过命令层编辑、保存、重开。

现状：`Document.new()` 只有 ezdxf 惰性文档，没有 `fast`；`Editor(doc)`
会在 `EditTable.__init__` 抛「文档没有快速路径数据」，界面新建后画不出
任何东西。本测试固定「新建 → 画线 → 保存 → 重开」全链路。

做法：`Document.new()` 生成一份最小空 DXF 源（含 HEADER/TABLES/BLOCKS/
ENTITIES/OBJECTS 基本结构），然后走 `read_entities()` 得到空的
`FastEntities`，使新建文档与打开文档拥有完全一致的编辑/保存链路。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.getcwd())

import ezdxf

from app.command import Editor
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


def main() -> int:
    print("=" * 78)
    print("P1-0：新建图纸可编辑")
    print("=" * 78)

    # ---------------------------------------------------------------- 1
    print()
    print("-" * 78)
    print("1. 新建 → 快速路径就绪")
    print("-" * 78)
    doc = Document.new()
    check("fast 表存在", doc.fast is not None)
    check("fast 源布局存在", doc.fast is not None and doc.fast.src is not None)
    check("初始实体数为 0", doc.fast is not None and len(doc.fast) == 0,
          str(len(doc.fast)) if doc.fast else "-")
    check("图层表可用", "0" in doc.layers.names(), str(doc.layers.names()[:4]))

    # ---------------------------------------------------------------- 2
    print()
    print("-" * 78)
    print("2. 新建 → 画线 → 保存 → 重开")
    print("-" * 78)
    ed = Editor(doc)
    check("Editor 构造成功", ed.table is not None)
    try:
        ed.draw_line((10, 20), (110, 120))
        check("画线成功", len(doc.fast) == 1, str(len(doc.fast)))
    except Exception as exc:
        check("画线成功", False, f"{type(exc).__name__}: {exc}")

    out = Path(tempfile.mkdtemp(prefix="cad_easy_new_")) / "new.dxf"
    try:
        doc.save(out)
        check("保存成功", out.exists(), str(out))
        e = ezdxf.readfile(str(out))
        lines = list(e.modelspace().query("LINE"))
        check("重开后 LINE 存在", len(lines) == 1, str(len(lines)))
        if lines:
            p, q = lines[0].dxf.start, lines[0].dxf.end
            check("坐标无损", abs(p.x - 10) < 1e-9 and abs(p.y - 20) < 1e-9
                  and abs(q.x - 110) < 1e-9 and abs(q.y - 120) < 1e-9,
                  f"({p.x},{p.y})-({q.x},{q.y})")
        check("audit 0 错", not e.audit().errors, str(e.audit().errors[:2]))
    except Exception as exc:
        check("保存成功", False, f"{type(exc).__name__}: {exc}")

    # ---------------------------------------------------------------- 3
    print()
    print("-" * 78)
    print("3. 新建 → 连续画两条 → 连续保存两次")
    print("-" * 78)
    doc2 = Document.new()
    ed2 = Editor(doc2)
    ed2.draw_line((0, 0), (1, 0))
    doc2.save(out.parent / "two_a.dxf")
    ed2.draw_line((0, 10), (1, 10))
    doc2.save(out.parent / "two_b.dxf")
    d2 = Document.open_fast(out.parent / "two_b.dxf")
    check("两次新增都在", len(d2.fast) == 2, str(len(d2.fast)))
    d2.close()
    doc2.close()
    doc.close()

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed}")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
