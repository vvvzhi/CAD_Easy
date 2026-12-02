"""golden 保存测试：P-1 改造前的护栏。

═══ 为什么这份测试必须存在 ═══
P-1 要把 `_rebind_source()` 从「重扫全文件」改成「消费写器返回的布局」。
那是全项目最危险的一次改动，因为它动的是**保存后的状态闭环**：
`fast.src` 一旦与新文件的真实字节不一致，下一次增量保存就会按错位的
偏移去改字节。症状极其恶劣——文件语法合法、audit 0 错、只有「打开
看内容」才发现实体串了位或整片消失。

`test_save_consistency.py` 只覆盖了 8 条路径，`test_delete_save.py` 只
覆盖删除。缺的是「全类型语料 + 每类改动 × 双读器交叉」这张网。

═══ 三层判据，缺一不可 ═══
① 语义断言：改动确实按预期落盘（各 case 内部）
② 双读器交叉：自家 `open_fast` 与 ezdxf 读同一产物，精确字段必须一致
   —— 抓写器缺陷（少写组码、顶点写串、句柄错位）
③ 基准锁：产物与仓库里提交的历史基准逐实体比对
   —— 抓「今天对了、明天悄悄退化」

②③ 分开的原因：② 的两个读器算法不同，只能比精确语义字段；
③ 两侧都是 ezdxf，连包围盒一起比（最灵敏的整图漂移探针）。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import ezdxf

from app.command import Editor
from app.command.draw import DeleteCommand, DrawCommand
from app.kernel.document import Document
from tests.golden_util import (check_lock, corpus, diff_snapshots,
                               handle_at, rows_of_type, snapshot_fast,
                               snapshot_file, workdir)

_passed = 0
_failed = 0
CASES: list = []


def report(label: str, ok: bool, extra: str = "") -> None:
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [OK  ] {label}" + (f"  {extra}" if extra else ""))
    else:
        _failed += 1
        print(f"  [FAIL] {label}" + (f"  {extra}" if extra else ""))


def note(label: str, extra: str = "") -> None:
    """只打印不判定（用于记录走了哪条保存路径）。"""
    print(f"  [····] {label}" + (f"  {extra}" if extra else ""))


def case(fn):
    CASES.append(fn)
    return fn


def copy_corpus(name: str, tmp: Path) -> Path:
    """把语料复制进临时目录，避免测试写坏仓库里的输入。"""
    dst = tmp / f"{name}.dxf"
    shutil.copyfile(corpus(name), dst)
    return dst


def x_of(doc, row: int) -> float:
    return float(doc.fast.p0x[row])


def audit_ok(out: Path) -> bool:
    return not ezdxf.readfile(str(out)).audit().errors


# ════════════════════════════════════════════════════════════════ 场景
# 每个 case 返回「最终产物路径」。harness 负责②③两层判据。

@case
def c01_noop_basic(tmp: Path) -> Path:
    """零修改保存：必须纯字节拷贝，且不触发 ezdxf。"""
    src = copy_corpus("basic", tmp)
    before = snapshot_file(src)
    doc = Document.open_fast(src)
    out = tmp / "out.dxf"
    doc.save(out)
    report("零修改保存未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()
    # 零修改的强判据：产物与原文件逐字节相同。这不是「语义等价，
    # 也等价」的偷懒——`save_dxf` 在零脏行时就是把源字节整段搬过去，
    # 若这里出现差异，说明它在不该重写的地方动了字节。
    report("零修改产物与源文件逐字节相同", out.read_bytes() == src.read_bytes())
    # 再确认一份语义快照没变（防止字节相同但解析出别的意思）
    report("零修改语义不变", snapshot_file(out) == before)
    return out


@case
def c02_move_line(tmp: Path) -> Path:
    """改单实体坐标：增量 patch，未编辑实体字节零拷贝。"""
    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    row = rows_of_type(doc, "LINE")[0]
    h = handle_at(doc, row)
    ed.move([h], 7.0, 3.0)
    out = tmp / "out.dxf"
    doc.save(out)
    report("单实体编辑未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()

    d2 = Document.open_fast(out)
    r2 = d2.registry.row_of(h)
    ok = r2 >= 0 and abs(x_of(d2, r2) - 7.0) < 1e-9
    report("重开后坐标已更新", ok,
           f"x={x_of(d2, r2) if r2 >= 0 else None}")
    report("重开后实体总数不变", len(d2.registry) == len(snapshot_file(src)["handles"]))
    d2.close()
    return out


@case
def c03_delete_one(tmp: Path) -> Path:
    """删 1 条：drop 路径，句柄必须从产物中消失。"""
    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    h = handle_at(doc, rows_of_type(doc, "CIRCLE")[0])
    ed.delete([h])
    out = tmp / "out.dxf"
    doc.save(out)
    report("删除后保存未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()

    d2 = Document.open_fast(out)
    report("被删实体句柄不再出现", d2.registry.row_of(h) < 0)
    report("其余实体全部保留",
           len(d2.registry) == len(snapshot_file(src)["handles"]) - 1,
           str(len(d2.registry)))
    d2.close()
    return out


@case
def c04_delete_many(tmp: Path) -> Path:
    """批量删除（小语料上删光某类）：墓碑 + 有效槽不足时压缩。"""
    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    hs = [handle_at(doc, r) for r in rows_of_type(doc, "LINE")]
    ed.delete(hs)
    out = tmp / "out.dxf"
    doc.save(out)
    report("批量删除未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()

    d2 = Document.open_fast(out)
    report("重开后 LINE 一条不剩", not rows_of_type(d2, "LINE"),
           str(rows_of_type(d2, "LINE")))
    for h in hs:
        report(f"句柄 {h} 已消失", d2.registry.row_of(h) < 0)
    d2.close()
    return out


@case
def c05_append_line(tmp: Path) -> Path:
    """追加 1 条：`_append_rows` + 子类标记，曾经整段丢失过。"""
    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    n0 = len(doc.fast)
    ed.draw_line((11.0, 22.0), (33.0, 44.0))
    out = tmp / "out.dxf"
    doc.save(out)
    report("追加后保存未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    report("内存行数 +1", len(doc.fast) == n0 + 1)
    doc.close()

    d2 = Document.open_fast(out)
    n2 = len(d2.registry)
    report("重开后实体数 +1", n2 == len(snapshot_file(src)["handles"]) + 1,
           str(n2))
    box = d2.fast.aabb
    hit = [r for r in rows_of_type(d2, "LINE")
           if abs(x_of(d2, r) - 11.0) < 1e-9]
    report("新增线端点无损", len(hit) == 1, str(hit))
    d2.close()
    # 子类标记写过一次就丢过整张图：这里直接查字节
    raw = out.read_bytes()
    report("新增 LINE 带 AcDbLine 子类标记", b"AcDbLine" in raw)
    return out


@case
def c06_append_dimension(tmp: Path) -> Path:
    """追加标注：`_dim_payloads` 是独立字节生成路径，与 clone 通道不同。"""
    from app.ui.canvas import _dim_params

    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    n0 = len(doc.fast)
    ed.run(DrawCommand("DIMLINEAR",
                       _dim_params("dimlinear",
                                   [(0.0, 0.0), (300.0, 0.0), (150.0, 100.0)])))
    out = tmp / "out.dxf"
    doc.save(out)
    report("追加标注未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    report("内存行数 +1", len(doc.fast) == n0 + 1)
    doc.close()

    d2 = Document.open_fast(out)
    report("重开后 DIMENSION 多一条",
           len(rows_of_type(d2, "DIMENSION")) == 2,
           str(rows_of_type(d2, "DIMENSION")))
    d2.close()
    raw = out.read_bytes()
    report("新增标注带 AcDbDimension 子类标记", b"AcDbDimension" in raw)
    return out


@case
def c07_layer_table(tmp: Path) -> Path:
    """改图层表 + 实体换层换色。

    图层表改动会走完整路径（`ensure_ezdxf`）——那是设计如此，不是缺陷。
    这里只断言**结果正确**，并把路径记录下来，P-1 之后如果哪天变成
    快速路径，这行输出会立刻提醒。
    """
    src = copy_corpus("styles", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    ed.new_layer("新增层", color=6)
    h = handle_at(doc, rows_of_type(doc, "CIRCLE")[0])
    ed.set_properties([h], layer="新增层", color=3)
    out = tmp / "out.dxf"
    doc.save(out)
    note("图层表保存路径", "完整路径" if doc.has_ezdxf else "快速路径")
    doc.close()

    d2 = Document.open_fast(out)
    report("重开后图层名含新增层", "新增层" in d2.registry.layer_names(),
           str(d2.registry.layer_names()))
    r2 = d2.registry.row_of(h)
    report("实体仍在", r2 >= 0)
    if r2 >= 0:
        report("实体图层已改到新增层",
               d2.registry.layer_name(int(d2.registry.layer_ids[r2])) == "新增层")
        report("实体颜色已改为 3", int(d2.fast.colors[r2]) == 3,
               str(int(d2.fast.colors[r2])))
    d2.close()

    e = ezdxf.readfile(str(out))
    layers = {lay.dxf.name for lay in e.layers}
    report("ezdxf 侧也看到新增层", "新增层" in layers, str(sorted(layers)))
    return out


@case
def c08_saveas_twice(tmp: Path) -> Path:
    """另存为 → 再次编辑 → 再另存为：两次改动都要在（P0-1 回归）。"""
    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    rows = rows_of_type(doc, "LINE")
    h0, h1 = handle_at(doc, rows[0]), handle_at(doc, rows[1])
    ed.move([h0], 5.0, 0.0)
    a = tmp / "a.dxf"
    doc.save(a)
    report("第一次另存为后 src 已重绑",
           Path(doc.fast.src.path).resolve() == a.resolve(),
           str(doc.fast.src.path))
    ed.move([h1], 105.0, 0.0)
    b = tmp / "b.dxf"
    doc.save(b)
    report("第二次另存为未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()

    d2 = Document.open_fast(b)
    r0, r1 = d2.registry.row_of(h0), d2.registry.row_of(h1)
    report("第一次改动保留", r0 >= 0 and abs(x_of(d2, r0) - 5.0) < 1e-9,
           f"x={x_of(d2, r0) if r0 >= 0 else None}")
    report("第二次改动保留", r1 >= 0 and abs(x_of(d2, r1) - 105.0) < 1e-9,
           f"x={x_of(d2, r1) if r1 >= 0 else None}")
    d2.close()
    return b


@case
def c09_undo_after_save(tmp: Path) -> Path:
    """保存 → 撤销 → 再保存：撤销必须真的落盘（P0-2 回归）。"""
    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    h = handle_at(doc, rows_of_type(doc, "LINE")[0])
    x0 = x_of(doc, doc.registry.row_of(h))
    ed.move([h], 7.0, 0.0)
    doc.save(src)
    ed.undo()
    doc.save(src)
    report("撤销后保存未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()

    d2 = Document.open_fast(src)
    r2 = d2.registry.row_of(h)
    report("撤销后坐标回到原值", r2 >= 0 and abs(x_of(d2, r2) - x0) < 1e-9,
           f"x={x_of(d2, r2) if r2 >= 0 else None} 期望 {x0}")
    d2.close()
    return src


@case
def c10_undo_delete_after_save(tmp: Path) -> Path:
    """保存 → 撤销删除 → 再保存：payload 与 dead 集合必须同步恢复。"""
    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    h = handle_at(doc, rows_of_type(doc, "CIRCLE")[0])
    ed.run(DeleteCommand([h]))
    doc.save(src)
    ed.undo()
    doc.save(src)
    report("撤销删除后保存未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()

    d2 = Document.open_fast(src)
    report("撤销删除后实体回到文件", d2.registry.row_of(h) >= 0)
    d2.close()
    return src


@case
def c11_chinese_roundtrip(tmp: Path) -> Path:
    """中文与 UTF-8：改文字后重开，中文必须无损（§3.1 铁律）。"""
    src = copy_corpus("chinese", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    rows = rows_of_type(doc, "TEXT")
    h = handle_at(doc, rows[0])
    ed.set_text(h, "中文往返②")
    out = tmp / "out.dxf"
    doc.save(out)
    report("改中文文字未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()

    d2 = Document.open_fast(out)
    r2 = d2.registry.row_of(h)
    got = str(d2.fast.text[r2]) if r2 >= 0 else None
    report("快速路径读回中文无损", got == "中文往返②", repr(got))
    d2.close()

    e = ezdxf.readfile(str(out))
    texts = [x.dxf.text for x in e.modelspace().query("TEXT")]
    report("ezdxf 读回中文无损", "中文往返②" in texts, str(texts))
    raw = out.read_bytes()
    report("产物是 UTF-8（无 \\U+ 转义残留）",
           "中文往返②".encode("utf-8") in raw)
    return out


@case
def c12_empty_append(tmp: Path) -> Path:
    """空 ENTITIES 段里画实体：曾经「保存成功、重开什么都没有」。"""
    src = copy_corpus("empty", tmp)
    doc = Document.open_fast(src)
    report("空图纸仍有增量布局", doc.fast.src is not None)
    ed = Editor(doc)
    ed.draw_line((1.0, 2.0), (3.0, 4.0))
    ed.draw_circle((50.0, 60.0), 7.5)
    out = tmp / "out.dxf"
    doc.save(out)
    report("空图纸保存未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    doc.close()

    d2 = Document.open_fast(out)
    tps = sorted(bytes(d2.fast.types[i]).decode().strip("\0 ")
                 for i in range(len(d2.fast)))
    report("重开后两个实体都在", tps == ["CIRCLE", "LINE"], str(tps))
    d2.close()
    return out


@case
def c13_edit_then_edit_again(tmp: Path) -> Path:
    """同一实体连续改两次（相对增量要正确叠加，`current ∘ baked⁻¹`）。"""
    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    ed = Editor(doc)
    h = handle_at(doc, rows_of_type(doc, "LINE")[0])
    x0 = x_of(doc, doc.registry.row_of(h))
    for dx in (10.0, 20.0, 30.0):
        ed.move([h], dx, 0.0)
    out = tmp / "out.dxf"
    doc.save(out)
    doc.save(out)          # 二次保存：baked 必须被正确吸收
    doc.close()

    d2 = Document.open_fast(out)
    r2 = d2.registry.row_of(h)
    want = x0 + 60.0
    report("连续三次移动正确累加", r2 >= 0 and abs(x_of(d2, r2) - want) < 1e-9,
           f"x={x_of(d2, r2) if r2 >= 0 else None} 期望 {want}")
    d2.close()
    return out


@case
def c14_save_after_reopen_chain(tmp: Path) -> Path:
    """保存 → 重开 → 再改 → 再保存：三段链路，每段都要走增量。"""
    src = copy_corpus("basic", tmp)
    h = None
    for i in range(3):
        doc = Document.open_fast(src)
        ed = Editor(doc)
        rows = rows_of_type(doc, "LINE")
        h = handle_at(doc, rows[0])
        ed.move([h], 10.0, 0.0)
        doc.save(src)
        report(f"第 {i + 1} 轮未触发 ezdxf", not doc.has_ezdxf,
               str(doc.fast_save_fallback))
        doc.close()
    d2 = Document.open_fast(src)
    r2 = d2.registry.row_of(h)
    got = x_of(d2, r2) if r2 >= 0 else None
    report("三轮累计位移正确", got is not None and abs(got - 30.0) < 1e-9,
           f"x={got} 期望 30.0")
    d2.close()
    return src


@case
def c15_dwg_roundtrip(tmp: Path) -> Path | None:
    """DWG 往返：DXF → DWG → 再打开，实体数与坐标一致。"""
    from app.io.dwg import available

    if not available():
        note("未安装 ODA File Converter，本条跳过（返回 None 表示不入基准）")
        return None

    src = copy_corpus("basic", tmp)
    doc = Document.open_fast(src)
    h = handle_at(doc, rows_of_type(doc, "LINE")[0])
    Editor(doc).move([h], 12.0, 0.0)
    dwg = tmp / "out.dwg"
    doc.save(dwg)
    report("DWG 保存未触发 ezdxf", not doc.has_ezdxf,
           str(doc.fast_save_fallback))
    n_src = len(doc.registry)
    doc.close()

    d2 = Document.open_fast(dwg)
    report("DWG 重开实体数一致", len(d2.registry) == n_src,
           f"{len(d2.registry)} vs {n_src}")
    r2 = d2.registry.row_of(h)
    report("DWG 重开后坐标保留", r2 >= 0 and abs(x_of(d2, r2) - 12.0) < 1e-6,
           f"x={x_of(d2, r2) if r2 >= 0 else None}")
    d2.close()
    return dwg


# ════════════════════════════════════════════════════════════════ 驱动

def run_case(fn) -> None:
    name = fn.__name__
    print()
    print("-" * 78)
    print(f"{name}  {fn.__doc__ or ''}".rstrip())
    print("-" * 78)
    tmp = workdir(name)
    try:
        out = fn(tmp)
    except Exception as exc:                            # noqa: BLE001
        import traceback

        traceback.print_exc()
        report(f"{name} 执行未抛异常", False, f"{type(exc).__name__}: {exc}")
        return
    if out is None:
        note(f"{name} 未产出产物（环境缺失），跳过比对")
        return
    out = Path(out)
    if not out.exists():
        report(f"{name} 产物存在", False, str(out))
        return

    if out.suffix.lower() == ".dwg":
        # ezdxf 读不了 DWG（那是 ODA 的活）。这一路只做两件事：
        # 快速读器快照 + 基准锁。跨读器交叉没有第二方，只能省掉；
        # 但 DWG 的正确性已在 case 内用「重开后实体数/坐标」断言过。
        d = Document.open_fast(out)
        snap = snapshot_fast(d)
        d.close()
        report(f"{name} 快速读器可读（{len(snap['handles'])} 实体）",
               bool(snap["handles"]))
        check_lock(name, snap, report)
        return

    # ② 双读器交叉：同一产物，两个独立读器必须读出同一份语义
    try:
        d = Document.open_fast(out)
        fast_snap = snapshot_fast(d)
        d.close()
        ez_snap = snapshot_file(out)
        diffs = diff_snapshots(ez_snap, fast_snap,
                               label_a="ezdxf", label_b="fast")
        report(f"{name} 双读器语义一致（{len(ez_snap['handles'])} 实体）",
               not diffs)
        for ln in diffs[:6]:
            print(f"         {ln}")
    except Exception as exc:                            # noqa: BLE001
        report(f"{name} 双读器交叉校验", False,
               f"{type(exc).__name__}: {exc}")
        return

    # audit
    try:
        report(f"{name} audit 0 错", audit_ok(out))
    except Exception as exc:                            # noqa: BLE001
        report(f"{name} audit 0 错", False, f"{type(exc).__name__}: {exc}")

    # ③ 基准锁：同读器（ezdxf）比历史基准，连包围盒一起比
    check_lock(name, ez_snap, report)


def main() -> int:
    print("=" * 78)
    print("golden 保存链路测试（P-1 护栏）")
    print("=" * 78)
    for fn in CASES:
        run_case(fn)
    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed}")
    if _failed:
        print("提示：基准缺失时用 GOLDEN_UPDATE=1 生成，"
              "但必须先确认语义断言全部通过。")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
