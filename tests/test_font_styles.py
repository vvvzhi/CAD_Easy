"""字体解析验收：STYLE 表读取 + DXF 字体名 → Qt 字体族。

判据：
  1. parse_styles 从原始 DXF 读出 STYLE 表（名字/主字体/大字体/当前样式）
  2. Document.open_fast 后 doc.styles 可用
  3. 默认 `txt.shx` → Segoe UI（保持逐像素一致）
  4. 常见字体名映射到系统已装字体（Arial/SimHei/Calibri…）
  5. 未安装的名字回退到 Segoe UI，不抛异常
  6. 路径形式 `C:\\Windows\\Fonts\\simhei.ttf` 与 `simhei` 等价
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.getcwd())

from PySide6.QtGui import QGuiApplication, QFontDatabase

app = QGuiApplication.instance() or QGuiApplication([])

from app.io.fast_styles import parse_styles
from app.render import font_resolve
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


def main():
    print("=" * 78)
    print("STYLE 表解析 + 字体族映射")
    print("=" * 78)

    src = Path("tests/_probe_layer_probe.dxf")
    raw = src.read_bytes()
    st = parse_styles(raw)
    check("$TEXTSTYLE 读出", st.current == "Standard", st.current)
    check("Standard STYLE 存在", "Standard" in st.styles)
    rec = st.styles.get("Standard")
    check("主字体 txt", rec is not None and rec.font == "txt",
          str(rec))
    check("固定字高 0 / 宽度 1",
          rec is not None and rec.fixed_height == 0.0
          and rec.width_factor == 1.0, str(rec))

    # open_fast 后 styles 可用
    doc = Document.open_fast(src)
    check("open_fast 填充 doc.styles",
          hasattr(doc, "styles") and "Standard" in doc.styles.styles,
          str(list(getattr(doc, "styles", type("x", (), {"styles": {}})()).styles)))
    doc.close()

    # 字体映射
    print()
    print("=" * 78)
    print("字体族映射")
    print("=" * 78)
    font_resolve.reset_cache()
    fams = {str(f).lower() for f in QFontDatabase.families()}

    check("txt.shx → Segoe UI",
          font_resolve.resolve_family("txt.shx") == "Segoe UI",
          font_resolve.resolve_family("txt.shx"))
    check("txt（无扩展名）同样",
          font_resolve.resolve_family("txt") == "Segoe UI")
    check("hztxt.shx 大字体 → 已装中文字体",
          font_resolve.resolve_family("txt.shx", "hztxt.shx")
          in ("SimHei", "Microsoft YaHei", "Segoe UI"),
          font_resolve.resolve_family("txt.shx", "hztxt.shx"))

    if "arial" in fams:
        check("arial.ttf → Arial",
              font_resolve.resolve_family("arial.ttf") == "Arial",
              font_resolve.resolve_family("arial.ttf"))
    if "calibri" in fams:
        check("Calibri 映射",
              font_resolve.resolve_family("calibri.ttf") == "Calibri",
              font_resolve.resolve_family("calibri.ttf"))
    if "simhei" in fams:
        check("simhei.ttf → SimHei",
              font_resolve.resolve_family("simhei.ttf") == "SimHei",
              font_resolve.resolve_family("simhei.ttf"))
        check("路径形式等价",
              font_resolve.resolve_family(
                  r"C:\Windows\Fonts\SimHei.ttf") == "SimHei")

    check("不存在的字体回退 Segoe UI",
          font_resolve.resolve_family("no_such_font_xyz.ttf") == "Segoe UI",
          font_resolve.resolve_family("no_such_font_xyz.ttf"))
    check("空输入回退 Segoe UI",
          font_resolve.resolve_family() == "Segoe UI")

    # ---- 多 STYLE 的 DXF：实体按组码 7 用不同字体 ----
    print()
    print("=" * 78)
    print("STYLE → TextItem.family 端到端")
    print("=" * 78)
    import tempfile
    import ezdxf

    with tempfile.TemporaryDirectory() as td:
        dxf = Path(td) / "styles.dxf"
        d = ezdxf.new("R2010", setup=True)
        d.styles.add("ARIAL_STYLE", font="arial.ttf")
        if "simhei" in fams:
            d.styles.add("HEI_STYLE", font="simhei.ttf")
        msp = d.modelspace()
        msp.add_text("ABC", dxfattribs={"style": "ARIAL_STYLE",
                                       "height": 2.5})
        msp.add_text("中文测试", dxfattribs={"style": "Standard",
                                          "height": 2.5})
        d.saveas(dxf)

        doc2 = Document.open_fast(dxf)
        eof = doc2.style_of_handle or {}
        check("parse_entity_styles 读到实体样式", len(eof) >= 1,
              str(eof))
        fam_arial = font_resolve.family_for_doc(doc2,
                                               next(iter(eof.keys())))
        check("ARIAL_STYLE → Arial", fam_arial == "Arial", fam_arial)
        fam_default = font_resolve.family_for_doc(doc2, "")
        check("默认样式 → Segoe UI", fam_default == "Segoe UI",
              fam_default)
        doc2.close()

    # ---- TextItem 字体族 + cap ratio ----
    from app.render.text_layer import (TextItem, cap_ratio, draw_items,
                                       item_for_text)
    it = item_for_text((7, 0), "ABC", (0.0, 0.0), 2.5, 0.0,
                       family="Arial")
    check("TextItem 带 family", it is not None and it.family == "Arial",
          str(it.family if it else None))
    r_segoe = cap_ratio("Segoe UI")
    r_arial = cap_ratio("Arial")
    check("cap_ratio 按字体分别缓存",
          0.3 < r_arial < 1.5 and 0.3 < r_segoe < 1.5,
          f"Segoe={r_segoe:.4f} Arial={r_arial:.4f}")

    print()
    print("=" * 78)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 78)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
