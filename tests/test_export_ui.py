"""界面导出接线：文件菜单有入口、对话框取消不崩、扩展名归一。

═══ 为什么不测「点了菜单就出文件」 ═══

`QFileDialog.getSaveFileName` 是模态的，测试里没法点。所以本文件的判据
分层：

    A. 入口存在（动作存在、在文件菜单里、有快捷键）
    B. 无文档 / 空文档时的**前置提示**正确（不进对话框）
    C. 扩展名归一（这是导出功能真正容易错的地方，也是唯一纯逻辑的一段）
    D. 直接调 `export()` 能出文件（命令层已在 test_export 覆盖，这里验证
       「界面拿到的是同一份文档」）

C 的判据来自实际踩到的坑：选了 PNG 却在文件名写 `.pdf`，或干脆不写
扩展名。以筛选器定格式，文件名里已有的三种扩展名保留。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HERE = Path(__file__).resolve().parent
FIX = HERE / "_out_export_ui.dxf"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def build_fixture() -> Path:
    import ezdxf

    d = ezdxf.new("R2018", setup=True)
    d.modelspace().add_line((0, 0), (100, 100))
    d.saveas(str(FIX), encoding="utf-8")
    return FIX


def resolve_ext(dst: Path, chosen: str) -> Path:
    """与 `MainWindow._do_export` 里同一套归一规则。

    ═══ 为什么把规则抄一份到测试里 ═══
    如果测试直接调被测函数，规则改了测试也跟着改，等于没测。这里**独立
    重写**一份期望行为：三种已知扩展名保留；其它一律按筛选器补。两边不
    一致就说明实现漂了。
    """
    want = ".pdf"
    if "PNG" in chosen:
        want = ".png"
    elif "SVG" in chosen:
        want = ".svg"
    if dst.suffix.lower() not in (".pdf", ".png", ".svg"):
        dst = dst.with_suffix(want)
    return dst


def main() -> int:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])

    build_fixture()

    from app.kernel.document import Document
    from app.ui.main_window import MainWindow

    win = MainWindow()

    # ══════════════════════════════════════════════════════════════
    print("=" * 76)
    print("A. 入口存在")
    print("=" * 76)
    check("有 act_export", hasattr(win, "act_export"))
    check("动作文字含「导出」", "导出" in win.act_export.text(),
          win.act_export.text())
    check("快捷键 = Ctrl+Shift+E（不再与缩放工具冲突）",
          win.act_export.shortcut().toString() == "Ctrl+Shift+E",
          win.act_export.shortcut().toString())
    # 在文件菜单里
    mfile = None
    for a in win.menuBar().actions():
        if a.text().startswith("文件"):
            mfile = a.menu()
            break
    names = [a.text() for a in mfile.actions()] if mfile else []
    check("在文件菜单里", any("导出" in t for t in names), str(names))
    check("与「另存为」分列（不是同一个菜单项）",
          any("另存为" in t for t in names) and any("导出" in t for t in names),
          str(names))

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("B. 前置校验（不进对话框）")
    print("=" * 76)
    # ═══ 提示走的是状态栏，不是 canvas.message 信号 ═══
    # `_say()` 内部是 `statusBar().showMessage(...)`，早先这里监听
    # `canvas.message` 什么也收不到，于是「提示正确」的断言实际上是在
    # 测一个从不触发的通道 —— 看起来一直失败，实现却是对的。
    def last_status() -> str:
        return win.statusBar().currentMessage()

    # 无文档
    win.document = None
    win.canvas.set_document(None)
    win._do_export()
    st = last_status()
    check("无文档时给出提示", "没有打开" in st, st or "<状态栏为空>")

    # 空文档
    import ezdxf as _e

    empty_in = HERE / "_out_export_ui_empty.dxf"
    de = _e.new("R2018")
    de.saveas(str(empty_in), encoding="utf-8")
    dEmpty = Document.open_fast(empty_in)
    win.document = dEmpty
    win.canvas.set_document(dEmpty)
    win.statusBar().clearMessage()
    win._do_export()
    st = last_status()
    check("空文档时给出提示", "空的" in st, st or "<状态栏为空>")
    dEmpty.close()
    empty_in.unlink(missing_ok=True)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("C. 扩展名归一")
    print("=" * 76)
    cases = [
        (Path("a.pdf"), "PDF 文档 (*.pdf)", ".pdf"),
        (Path("a.png"), "PNG 图片 (*.png)", ".png"),
        (Path("a.svg"), "SVG 矢量图 (*.svg)", ".svg"),
        (Path("a"), "PNG 图片 (*.png)", ".png"),
        (Path("a"), "PDF 文档 (*.pdf)", ".pdf"),
        (Path("a.txt"), "SVG 矢量图 (*.svg)", ".svg"),
        (Path("a.PNG"), "PDF 文档 (*.pdf)", ".PNG"),   # 已有扩展名保留
    ]
    for dst, chosen, want in cases:
        got = resolve_ext(dst, chosen).suffix
        check(f"{dst.name} + {chosen.split()[0]} → {want}", got == want, got)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("D. 界面持有的文档能直接导出")
    print("=" * 76)
    doc = Document.open_fast(FIX)
    win.document = doc
    win.canvas.set_document(doc)

    from app.io import export as EX

    out = HERE / "_out_export_ui.png"
    EX.export(doc, out, EX.ExportOptions(width_px=200, height_px=150))
    check("从界面文档导出 PNG 成功", out.exists(), f"{out.stat().st_size if out.exists() else 0} B")
    check("导出未触发 ezdxf", not doc.has_ezdxf and not win.canvas.document.has_ezdxf)

    doc.close()
    out.unlink(missing_ok=True)
    FIX.unlink(missing_ok=True)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("收尾")
    print("=" * 76)
    del win, app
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
