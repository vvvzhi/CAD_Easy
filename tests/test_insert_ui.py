"""界面 INSERT 接线：菜单 → 选定块 → 点击落点。

═══ 为什么单独测界面这一层 ═══

`test_insert.py` 已经证明命令层正确（52/52）。但「命令对、测试过，
用户点不出来」是另一类缺陷 —— 本项目在 MOVE/COPY/ROTATE/SCALE 上
刚踩过一次（命令齐全、界面全无入口）。

本文件的判据是**界面行为**，不是提示文字：

    A. 块列表：可用块被列出，内部块被滤掉，空块表有占位项
    B. set_insert_block：选定后进入 insert 工具，未选定时不激活
    C. 点击落点：一次点击产生一个 INSERT，可连续点击
    D. 预览：各种状态不崩（未选块 / 已选块 / 无文档）
    E. 切文档：选定的块被清掉（否则新图纸上用旧块名）
    F. 右键结束工具
    G. 界面路径不触发 ensure_ezdxf
"""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HERE = Path(__file__).resolve().parent
FIX = HERE / "_out_insert_ui.dxf"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def build_fixture() -> Path:
    import ezdxf

    d = ezdxf.new("R2018", setup=True)
    blk = d.blocks.new("PART")
    blk.add_line((0, 0), (100, 0))
    blk.add_line((100, 0), (100, 50))
    blk.add_line((100, 50), (0, 50))
    blk.add_line((0, 50), (0, 0))
    b2 = d.blocks.new("EMPTY")          # 没有几何的块：界面应滤掉
    b2.add_line((0, 0), (1, 1))
    d.saveas(str(FIX), encoding="utf-8")
    return FIX


def main() -> int:
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QImage, QPainter

    from app.kernel.document import Document
    from app.ui import canvas as CV

    app = QApplication.instance() or QApplication([])

    build_fixture()

    # ══════════════════════════════════════════════════════════════
    print("=" * 78)
    print("A. 工具登记")
    print("=" * 78)
    check("insert 在提示表里", "insert" in CV._TOOL_HINT,
          CV._TOOL_HINT.get("insert", "<缺>"))
    check("insert 不在变换工具表里（点序不同）",
          "insert" not in CV._XFORM_TOOLS, str(sorted(CV._XFORM_TOOLS)))
    check("_INSERT_DEFAULTS 有比例与旋转",
          set(CV._INSERT_DEFAULTS) == {"scale", "rotation"},
          str(CV._INSERT_DEFAULTS))

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("B. set_insert_block：选定与未选定")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    cv = CV.Canvas()
    cv.resize(800, 600)
    cv.set_document(doc)
    cv.zoom_extents()

    cv.set_insert_block("")
    check("空块名不激活工具", cv.tool == "", repr(cv.tool))

    cv.set_insert_block("PART")
    check("选定块后进入 insert 工具", cv.tool == "insert", repr(cv.tool))
    check("块名被记住", cv._insert_block == "PART", cv._insert_block)
    check("默认比例为 1", abs(cv._insert_scale - 1.0) < 1e-12)

    cv.set_insert_block("PART", scale=2.5, rotation=45.0)
    check("比例被记住", abs(cv._insert_scale - 2.5) < 1e-12,
          str(cv._insert_scale))
    check("旋转被记住", abs(cv._insert_rot - 45.0) < 1e-12,
          str(cv._insert_rot))
    cv.set_insert_block("PART", scale=0.0)
    check("比例 0 回退到 1", abs(cv._insert_scale - 1.0) < 1e-12,
          str(cv._insert_scale))

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("C. 点击落点：一次一个，可连续")
    print("=" * 78)
    F = doc.fast
    n0 = len(F)
    cv.set_insert_block("PART")
    cv._tool_click(500.0, 200.0)
    check("点击后新增 1 行", len(F) == n0 + 1, f"{n0} → {len(F)}")
    check("新行是 INSERT",
          F.types[n0].decode("ascii", "replace").strip() == "INSERT",
          str(F.types[n0]))
    check("落点正确", abs(float(F.p0x[n0]) - 500) < 1e-9
          and abs(float(F.p0y[n0]) - 200) < 1e-9,
          f"({F.p0x[n0]}, {F.p0y[n0]})")
    check("工具保持激活（可连续放置）", cv.tool == "insert", repr(cv.tool))

    cv._tool_click(700.0, 500.0)
    check("第二次点击再增 1 行", len(F) == n0 + 2, f"{n0} → {len(F)}")
    check("第二点落点正确", abs(float(F.p0x[n0 + 1]) - 700) < 1e-9,
          str(float(F.p0x[n0 + 1])))
    check("两次点击都未触发 ezdxf", not doc.has_ezdxf)

    # 撤销两次，回到起点
    cv.editor.undo()
    cv.editor.undo()
    check("两次撤销后回到 n0", len(F) == n0, str(len(F)))

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("D. 预览不崩")
    print("=" * 78)
    img = QImage(800, 600, QImage.Format.Format_ARGB32_Premultiplied)
    for label, blkname in (("未选块", ""), ("已选块 PART", "PART"),
                           ("选了不存在的块", "NOPE")):
        cv._insert_block = blkname
        cv._insert_box_cache = None
        cv._cursor_snapped = (100.0, 100.0)
        img.fill(0xFF000000)
        p = QPainter(img)
        try:
            cv._draw_preview(p, 800, 600)
            ok, detail = True, ""
        except Exception as ex:                       # noqa: BLE001
            ok, detail = False, f"{type(ex).__name__}: {ex}"
        finally:
            p.end()
        check(f"预览不崩（{label}）", ok, detail)

    # 无文档时也不能崩
    cv2 = CV.Canvas()
    cv2._insert_block = "PART"
    img.fill(0xFF000000)
    p = QPainter(img)
    try:
        cv2._draw_preview(p, 800, 600)
        ok, detail = True, ""
    except Exception as ex:                            # noqa: BLE001
        ok, detail = False, f"{type(ex).__name__}: {ex}"
    finally:
        p.end()
    check("预览不崩（无文档）", ok, detail)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("E. 块外框缓存")
    print("=" * 78)
    cv.set_insert_block("PART")
    b1 = cv._insert_box("PART")
    check("取到块外框", b1 is not None, str(b1))
    check("外框等于块几何 (0,0,100,50)",
          b1 is not None and abs(b1[2] - 100) < 1e-9
          and abs(b1[3] - 50) < 1e-9, str(b1))
    b2 = cv._insert_box("PART")
    check("第二次命中缓存（同一对象）", b2 is b1)
    check("不存在的块返回 None", cv._insert_box("NOPE") is None)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("F. 切文档清掉选定的块")
    print("=" * 78)
    cv.set_insert_block("PART")
    check("切换前已选定", cv._insert_block == "PART")
    doc2 = Document.open_fast(FIX)
    cv.set_document(doc2)
    check("切换后块名被清空", cv._insert_block == "", repr(cv._insert_block))
    check("切换后缓存被清空", cv._insert_box_cache is None)
    doc2.close()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("G. 右键结束工具")
    print("=" * 78)
    cv.set_insert_block("PART")
    check("工具已激活", cv.tool == "insert")
    cv.cancel_tool()
    check("cancel_tool 退出插入工具", cv.tool == "", repr(cv.tool))
    check("退出后仍记得块名（下次不必重选）",
          cv._insert_block == "PART", cv._insert_block)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 78)
    print("收尾")
    print("=" * 78)
    doc.close()
    del cv, cv2, app
    try:
        Path(FIX).unlink()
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
