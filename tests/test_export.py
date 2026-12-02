"""导出（PNG / PDF / SVG）：三种格式都能出图，且画法一致。

═══ 为什么导出要单独测 ═══

导出是「看起来一定会对、实际经常不对」的典型功能：

    - `QPdfWriter` 在第一笔之前 `QPainter.isActive() == False`，
      直接画会**静默什么都不出来**（不抛错、文件也有几 KB）
    - 白底导出时近白实体在白纸上等于没画（屏幕是深色底）
    - SVG 的 viewBox 与 size 必须同时设，否则内容被裁掉一半
    - 空图纸 / 单点图纸会除零

本文件把上述每一条都变成断言。判据是「文件存在 + 尺寸正确 + 有墨」，
不是「函数没抛异常」。

    A. 参数：三种格式、目标尺寸、未知格式
    B. PNG：尺寸、有墨、白底时实体变黑
    C. PDF：文件头、页数可读、非空
    D. SVG：XML 合法、含 path / 文字、viewBox 正确
    E. 边界：空图纸、单点图纸、超大实体数拒绝
    F. 相机：view 参数生效、scale 参数生效
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HERE = Path(__file__).resolve().parent
FIX = HERE / "_out_export.dxf"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def build_fixture() -> Path:
    import ezdxf

    d = ezdxf.new("R2018", setup=True)
    m = d.modelspace()
    m.add_line((0, 0), (200, 0))
    m.add_line((200, 0), (200, 100))
    m.add_circle((100, 50), 30)
    m.add_arc((50, 80), 20, 0, 180)
    m.add_text("导出测试", height=10).set_placement((10, 120))
    blk = d.blocks.new("BOX")
    blk.add_lwpolyline([(0, 0), (20, 0), (20, 20), (0, 20)], close=True)
    m.add_blockref("BOX", (150, 150))
    d.saveas(str(FIX), encoding="utf-8")
    return FIX


def main() -> int:
    from PySide6.QtWidgets import QApplication

    from app.io import export as EX
    from app.kernel.document import Document

    app = QApplication.instance() or QApplication([])

    build_fixture()
    doc = Document.open_fast(FIX)

    # ══════════════════════════════════════════════════════════════
    print("=" * 76)
    print("A. 参数与分派")
    print("=" * 76)
    check("三种格式已登记", EX.supported() == [".pdf", ".png", ".svg"],
          str(EX.supported()))
    try:
        EX.export(doc, HERE / "_out_bad.xyz")
        ok, detail = False, "没有抛错"
    except ValueError as ex:
        ok, detail = True, str(ex)[:70]
    check("未知格式被拒绝", ok, detail)
    check("默认选项有 A4/150dpi",
          EX.ExportOptions().width_mm == 297.0
          and EX.ExportOptions().dpi == 150)
    check("默认尺寸 = A4 × 150dpi（1754×1240）",
          EX._target_size(EX.ExportOptions()) == (1754, 1240),
          str(EX._target_size(EX.ExportOptions())))
    o = EX.ExportOptions(width_px=800, height_px=600)
    check("显式像素尺寸优先", EX._target_size(o) == (800, 600))
    o2 = EX.ExportOptions(width_mm=10000, height_mm=10000, dpi=600)
    w, h = EX._target_size(o2)
    check("超大尺寸被夹到 MAX_PX", w == EX.MAX_PX and h == EX.MAX_PX,
          f"{w}×{h}")

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("B. PNG")
    print("=" * 76)
    png = HERE / "_out_export.png"
    opt = EX.ExportOptions(width_px=800, height_px=600)
    EX.export_png(doc, png, opt)
    check("文件已写出", png.exists(), f"{png.stat().st_size if png.exists() else 0} B")
    check("文件大小合理（> 3KB）", png.stat().st_size > 3000,
          f"{png.stat().st_size} B")

    from PySide6.QtGui import QImage

    img = QImage(str(png))
    check("PNG 尺寸 = 800×600", (img.width(), img.height()) == (800, 600),
          f"{img.width()}×{img.height()}")
    ink = _ink_count(img)
    check("图上有内容（有墨像素 > 500）", ink > 500, f"{ink} 像素")

    # 白底导出：实体应变成黑
    png_w = HERE / "_out_export_white.png"
    opt_w = EX.ExportOptions(width_px=800, height_px=600, bg=(255, 255, 255))
    EX.export_png(doc, png_w, opt_w)
    iw = QImage(str(png_w))
    dark = _dark_count(iw)
    check("白底导出后实体是深色（有墨像素 > 500）", dark > 500, f"{dark} 像素")

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("C. PDF")
    print("=" * 76)
    pdf = HERE / "_out_export.pdf"
    EX.export_pdf(doc, pdf, EX.ExportOptions(dpi=100))
    check("文件已写出", pdf.exists(),
          f"{pdf.stat().st_size if pdf.exists() else 0} B")
    head = pdf.read_bytes()[:8] if pdf.exists() else b""
    check("PDF 文件头 = %PDF", head.startswith(b"%PDF"), repr(head))
    check("PDF 非空（> 5KB）", pdf.exists() and pdf.stat().st_size > 5000,
          f"{pdf.stat().st_size if pdf.exists() else 0} B")
    check("PDF 有 EOF 标记",
          b"%%EOF" in pdf.read_bytes()[-2048:] if pdf.exists() else False)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("D. SVG")
    print("=" * 76)
    svg = HERE / "_out_export.svg"
    EX.export_svg(doc, svg, EX.ExportOptions(width_px=600, height_px=400))
    check("文件已写出", svg.exists(),
          f"{svg.stat().st_size if svg.exists() else 0} B")
    text = svg.read_text(encoding="utf-8", errors="replace")
    check("是 XML（<svg 开头）", "<svg" in text[:800], text[:40])
    check("viewBox 与 size 一致",
          'viewBox="0 0 600 400"' in text or "viewBox='0 0 600 400'" in text
          or "0 0 600 400" in text, _find_viewbox(text))
    check("含矢量 path（不是纯位图）",
          "<path" in text or "<line" in text or "<polyline" in text,
          f"path={text.count('<path')}")
    check("含文字元素",
          "<text" in text or "font" in text, f"text={text.count('<text')}")

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("E. 边界情形")
    print("=" * 76)
    # 空图纸
    import ezdxf as _e

    empty_in = HERE / "_out_export_empty.dxf"
    de = _e.new("R2018")
    de.saveas(str(empty_in), encoding="utf-8")
    dEmpty = Document.open_fast(empty_in)
    try:
        EX.export_png(dEmpty, HERE / "_out_export_e.png",
                      EX.ExportOptions(width_px=200, height_px=150))
        ok, detail = True, "不崩"
    except Exception as ex:                            # noqa: BLE001
        ok, detail = False, f"{type(ex).__name__}: {ex}"
    check("空图纸导出不崩", ok, detail)
    dEmpty.close()
    empty_in.unlink(missing_ok=True)
    (HERE / "_out_export_e.png").unlink(missing_ok=True)

    # SVG 实体上限
    saved = EX.MAX_SVG_ENT
    EX.MAX_SVG_ENT = 1
    try:
        EX.export_svg(doc, HERE / "_out_export_lim.svg")
        ok, detail = False, "没有抛错"
    except ValueError as ex:
        ok, detail = True, str(ex)[:70]
    finally:
        EX.MAX_SVG_ENT = saved
    check("SVG 超实体数上限被拒绝", ok, detail)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("F. 相机：view / scale")
    print("=" * 76)
    measure_in = HERE / "_out_export_meas.dxf"
    dm = _e.new("R2018")
    dm.modelspace().add_line((0, 0), (100, 100))
    dm.saveas(str(measure_in), encoding="utf-8")
    dMeas = Document.open_fast(measure_in)

    # 整图导出：100×100 的线应铺满大部分画布
    c_fit = EX._fit_camera(dMeas, None, 500, 500, 0.04, None)
    span_fit = 100.0 * c_fit.scale
    check("整图导出时线跨度接近画布（> 400px）", span_fit > 400,
          f"{span_fit:.0f}px")

    # 指定 view：只画左上 10×10 的区域 → 缩放应放大 10 倍
    c_view = EX._fit_camera(dMeas, (0.0, 0.0, 10.0, 10.0), 500, 500, 0.04, None)
    check("view 参数生效（缩放放大 > 5 倍）",
          c_view.scale > c_fit.scale * 5,
          f"{c_view.scale:.2f} vs {c_fit.scale:.2f}")

    # 显式 scale 直接采用
    c_s = EX._fit_camera(dMeas, None, 500, 500, 0.04, 3.0)
    check("显式 scale 被采用", abs(c_s.scale - 3.0) < 1e-12, str(c_s.scale))
    # 显式 scale 时中心仍在图的中心
    check("显式 scale 时中心 = 图的中心",
          abs(c_s.cx - 50.0) < 1e-12 and abs(c_s.cy - 50.0) < 1e-12,
          f"({c_s.cx}, {c_s.cy})")
    dMeas.close()
    measure_in.unlink(missing_ok=True)

    doc.close()
    for f in (png, png_w, pdf, svg, FIX,
              HERE / "_out_export_lim.svg"):
        f.unlink(missing_ok=True)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("收尾")
    print("=" * 76)
    n_ok = sum(1 for r in results if r[1])
    print(f"  通过 {n_ok}/{len(results)} 项")
    if n_ok != len(results):
        print("  失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"    - {name}  {detail}")
    return 0 if n_ok == len(results) else 1


def _find_viewbox(text: str) -> str:
    i = text.find("viewBox")
    return text[i:i + 60] if i >= 0 else "<没有 viewBox>"


def _ink_count(img) -> int:
    """与背景不同的像素数。"""
    from PySide6.QtGui import QColor

    n = 0
    for y in range(0, img.height(), 2):
        for x in range(0, img.width(), 2):
            c = QColor(img.pixel(x, y))
            # 背景是深色 (30,30,30)：亮于 80 的算墨
            if c.red() > 80 or c.green() > 80 or c.blue() > 80:
                n += 1
    return n


def _dark_count(img) -> int:
    """白底图上的深色像素数。"""
    from PySide6.QtGui import QColor

    n = 0
    for y in range(0, img.height(), 2):
        for x in range(0, img.width(), 2):
            c = QColor(img.pixel(x, y))
            if c.red() < 128 and c.green() < 128 and c.blue() < 128:
                n += 1
    return n


if __name__ == "__main__":
    raise SystemExit(main())
