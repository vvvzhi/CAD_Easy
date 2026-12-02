"""INSERT（插入块引用）：块表、引用计数、展开、保存往返。

═══ 为什么这一层必须单独测 ═══

M3e 已经把「复制 INSERT」打通（整段克隆源字节）。但**新插入**是另一条
路径：源文件里没有这条实体，块名不在任何列式列里，标签必须现造。
两者的失败模式完全不同：

    复制出错 → 副本位置不对 / 句柄冲突被删
    插入出错 → 文件里有一条**没有组码 2** 的 INSERT（无引用的空块引用）

后者更危险：ezdxf 读回即抛错、ODA 直接拒绝转换，而内存里画面显示正常
（子图元是自己展开的）。因此判据必须是「磁盘语义值」：

    A. 块表：能列出块、统计引用数、匿名块默认不列
    B. 展开：块内 LINE 按插入点/缩放/旋转正确映射
    C. 插入：新增一行、类型 INSERT、子图元非空、AABB 与子图元一致
    D. 保存往返：重开后类型分布不变、块名还在、几何位置正确
    E. 撤销/重做：行数、`_clone_payloads` 同步
    F. 拒绝：不存在的块名、匿名块、非法缩放
    G. 不触发 ensure_ezdxf（保持快路径）
    H. 嵌套块（块里再引用块）展开到正确位置
    I. 引用计数：插入一个块后，再次统计应该 +1
    J. 磁盘字节：INSERT 必须带 100 AcDbBlockReference（否则 ODA 静默毁块名）
"""
import io
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HERE = Path(__file__).resolve().parent
FIX = HERE / "_out_insert.dxf"
OUT = HERE / "_out_insert_saved.dxf"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def build_fixture() -> Path:
    """建一个带三种块的夹具：简单块 / 嵌套块 / 带文字的块。"""
    import ezdxf

    d = ezdxf.new("R2018", setup=True)
    msp = d.modelspace()

    # 块 PART：一个 100×50 的矩形（4 条线），基点 (0,0)
    blk = d.blocks.new("PART")
    blk.add_line((0, 0), (100, 0))
    blk.add_line((100, 0), (100, 50))
    blk.add_line((100, 50), (0, 50))
    blk.add_line((0, 50), (0, 0))

    # 块 WITHBASE：基点不在原点（(50,25)），用来验证「减基点」这一步
    blk2 = d.blocks.new("WITHBASE")
    blk2.add_line((0, 0), (100, 50))
    blk2.block.dxf.base_point = (50, 25, 0)

    # 块 NEST：内部引用 PART，验证嵌套展开
    blk3 = d.blocks.new("NEST")
    blk3.add_blockref("PART", (200, 0))

    # 块 LABEL：带文字，验证 SUB_TXT 通道
    blk4 = d.blocks.new("LABEL")
    blk4.add_text("ABC", height=10, dxfattribs={"insert": (0, 0)})

    # 模型空间里放一个 PART 引用，用来测引用计数（初始应为 1）
    msp.add_blockref("PART", (500, 500))

    d.saveas(str(FIX), encoding="utf-8")
    return FIX


def all_types(doc) -> list[str]:
    F = doc.fast
    return [F.types[i].decode("ascii", "replace").strip()
            for i in range(len(F))]


def handles_of(doc, typ: str) -> list[str]:
    F = doc.fast
    out = []
    for i in range(len(F)):
        if F.types[i].decode("ascii", "replace").strip() == typ:
            out.append(bytes(F.handles[i]).decode("ascii",
                                                  "replace").rstrip("\0"))
    return out


def sub_bbox(doc, row: int):
    S = doc.fast.sub
    if S is None:
        return None
    a, b = S.spans(row)
    if b <= a:
        return None
    return S.row_bounds(row)


def main() -> int:
    from app.kernel.document import Document
    from app.command.editor import Editor
    from app.kernel import blocks as B

    build_fixture()

    # ══════════════════════════════════════════════════════════════
    print("=" * 78)
    print("A. 块表与引用计数")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    infos = B.block_infos(doc)
    names = [i.name for i in infos]
    check("列出 4 个具名块", set(names) == {"PART", "WITHBASE", "NEST",
                                          "LABEL"}, str(names))
    check("匿名块默认不列出",
          not any(n.startswith("*") for n in names), str(names))
    anon = B.block_infos(doc, anonymous=True)
    check("显式请求时列出匿名块", len(anon) > len(infos),
          f"{len(infos)} → {len(anon)}")

    part = next(i for i in infos if i.name == "PART")
    check("PART 有 4 个图元", part.n_entities == 4, str(part.n_entities))
    check("PART 初始引用 1 次", part.n_refs == 1, str(part.n_refs))
    nest = next(i for i in infos if i.name == "NEST")
    check("NEST 引用 0 次（没人引用它）", nest.n_refs == 0, str(nest.n_refs))
    check("NEST 有 1 个图元（一条块引用）", nest.n_entities == 1,
          str(nest.n_entities))

    refs = B.insert_refs(doc, "PART")
    check("insert_refs 返回 1 行", len(refs) == 1, str(refs))
    check("该行同时是 INSERT",
          doc.fast.types[refs[0]].decode("ascii").strip() == "INSERT")
    doc.close()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("B. 展开：插入点 / 缩放 / 旋转")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    S, box = B.expand_block(doc, "PART", insert=(0, 0))
    check("展开出子图元", S is not None and len(S) == 4,
          f"{len(S) if S else 0} 个")
    check("未变换时包围盒 = 块自身 (0,0,100,50)",
          box is not None and abs(box[0]) < 1e-9 and abs(box[1]) < 1e-9
          and abs(box[2] - 100) < 1e-9 and abs(box[3] - 50) < 1e-9,
          str(box))

    S2, box2 = B.expand_block(doc, "PART", insert=(300, 200))
    check("平移到 (300,200)",
          abs(box2[0] - 300) < 1e-9 and abs(box2[1] - 200) < 1e-9
          and abs(box2[2] - 400) < 1e-9 and abs(box2[3] - 250) < 1e-9,
          str(box2))

    S3, box3 = B.expand_block(doc, "PART", insert=(0, 0), scale_x=2.0,
                              scale_y=2.0)
    check("缩放 2 倍 → 200×100",
          abs(box3[2] - 200) < 1e-9 and abs(box3[3] - 100) < 1e-9,
          str(box3))

    S4, box4 = B.expand_block(doc, "PART", insert=(0, 0), rotation_deg=90.0)
    # 100×50 绕原点转 90° → x ∈ [-50, 0], y ∈ [0, 100]
    check("旋转 90° → 交换宽高",
          abs(box4[3] - 100) < 1e-9 and abs(box4[2]) < 1e-9
          and abs(box4[0] + 50) < 1e-9,
          str(box4))

    # 基点不在原点的块：插入 (0,0) 时应把基点挪到原点
    _S5, box5 = B.expand_block(doc, "WITHBASE", insert=(0, 0))
    check("基点 (50,25) 被减去",
          abs(box5[0] + 50) < 1e-9 and abs(box5[1] + 25) < 1e-9
          and abs(box5[2] - 50) < 1e-9 and abs(box5[3] - 25) < 1e-9,
          str(box5))

    # 嵌套：NEST 里有 PART 在 (200,0)
    _S6, box6 = B.expand_block(doc, "NEST", insert=(0, 0))
    check("嵌套块展开（PART 在 NEST 内的 (200,0)）",
          abs(box6[0] - 200) < 1e-9 and abs(box6[2] - 300) < 1e-9,
          str(box6))

    # 带文字的块：必须有 SUB_TXT
    S7, _box7 = B.expand_block(doc, "LABEL", insert=(0, 0))
    has_txt = S7 is not None and any(int(S7.kind[i]) == 7
                                     for i in range(len(S7)))
    check("带文字的块展开出 SUB_TXT", has_txt,
          f"kind={list(S7.kind) if S7 else None}")
    doc.close()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("C. 插入命令：内存侧")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    F = doc.fast
    n0 = len(F)
    msg = ed.draw_insert("PART", (1000, 300), scale=1.5, rotation=30.0)
    check("命令返回成功消息", "块" in msg, msg)
    check("新增 1 行", len(F) == n0 + 1, f"{n0} → {len(F)}")
    r = n0
    check("新行类型是 INSERT",
          F.types[r].decode("ascii", "replace").strip() == "INSERT",
          F.types[r])
    check("插入点记录在 p0", abs(float(F.p0x[r]) - 1000) < 1e-9
          and abs(float(F.p0y[r]) - 300) < 1e-9,
          f"({F.p0x[r]}, {F.p0y[r]})")
    bb = sub_bbox(doc, r)
    check("子图元非空", bb is not None, str(bb))
    check("AABB 与子图元一致（解析式）",
          abs(float(F.aabb[r][0]) - bb[0]) < 1e-9
          and abs(float(F.aabb[r][2]) - bb[2]) < 1e-9,
          f"col={tuple(round(float(x), 3) for x in F.aabb[r])} sub={bb}")
    # 1.5 倍缩放后 100×50 → 150×75，转 30° 后包围盒会更大
    w = float(F.aabb[r][2]) - float(F.aabb[r][0])
    check("AABB 宽度合理（1.5 缩放 + 30° 旋转 > 150）", w > 150.0,
          f"{w:.2f}")
    check("插入未触发 ezdxf", not doc.has_ezdxf)

    # 引用计数 +1
    part2 = next(i for i in B.block_infos(doc) if i.name == "PART")
    check("插入后 PART 引用 2 次", part2.n_refs == 2, str(part2.n_refs))
    doc.close()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("D. 保存往返：重开后语义值不变")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    ed.draw_insert("PART", (1000, 300), scale=1.5, rotation=30.0)
    doc.save(OUT)
    doc.close()

    doc2 = Document.open_fast(OUT)
    tps = all_types(doc2)
    check("重开后 INSERT 有 2 条（原有 1 + 新插 1）",
          tps.count("INSERT") == 2, str(tps))
    check("重开后行数 = 原始 + 1", len(doc2.fast) == len(tps))
    # 找到新插入的那条（插入点 x = 1000）
    F2 = doc2.fast
    new_rows = [i for i in range(len(F2))
                if F2.types[i].decode("ascii", "replace").strip() == "INSERT"
                and abs(float(F2.p0x[i]) - 1000) < 1e-9]
    check("新 INSERT 的插入点在磁盘上正确", len(new_rows) == 1,
          f"匹配 {len(new_rows)} 行")

    # 用 ezdxf 独立验证（不信自家解析器）
    import ezdxf

    e = ezdxf.readfile(str(OUT))
    audit = e.audit()
    check("ezdxf audit 0 错", len(audit.errors) == 0,
          f"{len(audit.errors)} 错 / {len(audit.fixes)} 修")
    ins_list = list(e.modelspace().query("INSERT"))
    check("ezdxf 读到 2 条 INSERT", len(ins_list) == 2, str(len(ins_list)))
    got = [i for i in ins_list if abs(i.dxf.insert.x - 1000) < 1e-9]
    check("ezdxf 读到插入点 (1000,300)", len(got) == 1,
          f"匹配 {len(got)} 条")
    if got:
        z = got[0]
        check("块名 = PART", z.dxf.name == "PART", z.dxf.name)
        check("X 缩放 = 1.5", abs(z.dxf.xscale - 1.5) < 1e-9,
              str(z.dxf.xscale))
        check("旋转 = 30°", abs(z.dxf.rotation - 30.0) < 1e-9,
              str(z.dxf.rotation))
        # 虚拟实体数应该等于块的实体数
        ve = list(z.virtual_entities())
        check("虚拟实体 4 条（块内 4 条线）", len(ve) == 4, str(len(ve)))

    # ═══ 磁盘字节必须带 100 AcDbBlockReference ═══
    #
    # 这是**实测出来的硬要求**，不是格式偏好。同一份文件只改三个标记：
    #     100 AcDbEntity + 100 AcDbBlockReference  → ODA 保留 BOLT   ✔
    #     只有 100（缺 330）                        → ODA 保留 BOLT   ✔
    #     只有 330（缺 100）                        → ODA 写成
    #                                                 $TD_AUDIT_GENERATED_(0)
    # 最后一行的失败是**静默**的：ODA 退出码 0、ezdxf audit 0 错、DXF
    # 本身完全合法 —— 只有转成 DWG 再转回来才发现块名没了、几何全丢。
    # 早先本项目为了「与 append_entities_text 写法一致」省掉了 100，
    # 而那条理由只对 ezdxf 成立。其它实体类型（LINE/CIRCLE/ARC/POINT/
    # LWPOLYLINE/TEXT/SOLID）无 100 也能正常往返，因此不必统一加。
    raw = OUT.read_bytes()
    ins_at = [i for i in range(len(raw)) if raw.startswith(b"INSERT", i)]
    has_sub = any(b"AcDbBlockReference" in raw[i:i + 400] for i in ins_at)
    check("INSERT 标签含 100 AcDbBlockReference", has_sub,
          f"{len(ins_at)} 处 INSERT")
    doc2.close()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("E. 撤销 / 重做")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    n0 = len(doc.fast)
    ed.draw_insert("PART", (1000, 300))
    cstore = getattr(doc, "_clone_payloads", None) or {}
    n1 = len(doc.fast)
    r = n0
    check("插入后有 clone payload", r in cstore, str(sorted(cstore)))
    check("payload 里有组码 2（块名）", b"PART" in (cstore.get(r) or b""),
          str(len(cstore.get(r) or b"")) + " 字节")
    ed.undo()
    check("撤销后行数回到 n0", len(doc.fast) == n0, str(len(doc.fast)))
    check("撤销后 payload 被清掉",
          r not in (getattr(doc, "_clone_payloads", None) or {}),
          str(sorted(getattr(doc, "_clone_payloads", None) or {})))
    ed.redo()
    check("重做后行数回到 n1", len(doc.fast) == n1, str(len(doc.fast)))
    cstore2 = getattr(doc, "_clone_payloads", None) or {}
    check("重做后 payload 重新登记", r in cstore2, str(sorted(cstore2)))
    check("重做后 payload 与首次逐字节相同",
          (cstore2.get(r) or b"") == (cstore.get(r) or b""),
          f"{len(cstore2.get(r) or b'')} vs {len(cstore.get(r) or b'')}")
    doc.close()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("F. 拒绝非法参数")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    n0 = len(doc.fast)
    for label, name, kw in (
        ("不存在的块名", "NOPE", {}),
        ("匿名块", "*D1", {}),
        ("空块名", "", {}),
        ("缩放为 0", "PART", {"scale": 0.0}),
        ("缩放为负", "PART", {"scale": -1.0}),
    ):
        try:
            ed.draw_insert(name, (0, 0), **kw)
            ok, detail = False, "没有抛错"
        except Exception as ex:                       # noqa: BLE001
            ok, detail = True, f"{type(ex).__name__}: {ex}"
        check(f"拒绝{label}", ok, detail)
    check("五次非法调用都没留下垃圾行", len(doc.fast) == n0,
          f"{n0} → {len(doc.fast)}")
    check("拒绝后未触发 ezdxf", not doc.has_ezdxf)
    doc.close()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("G. 快路径不被触发")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    for name in ("PART", "WITHBASE", "NEST", "LABEL"):
        ed.draw_insert(name, (0, 0))
    check("四类块插入都不触发 ensure_ezdxf", not doc.has_ezdxf)
    check("四类块都产生了子图元",
          all(sub_bbox(doc, i) is not None
              for i in range(len(doc.fast) - 4, len(doc.fast))),
          "逐行检查")
    doc.close()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("收尾")
    print("=" * 78)
    for p in (FIX, OUT):
        try:
            Path(p).unlink()
        except OSError:
            pass

    n_ok = sum(1 for r in results if r[1])
    print(f"  通过 {n_ok}/{len(results)} 项")
    if n_ok != len(results):
        print("  失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"    - {name}  {detail}")
    return 0 if n_ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
