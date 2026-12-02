"""M5 打包资源静态验收（不实际构建，秒级）。

判据：
  1. 入口 main.py 存在，图标可用（多尺寸 ICO）
  2. spec 的入口/main、图标、ezdxf 字体、隐藏导入齐全
  3. build.py / associate.py / installer.iss / 用户手册 / LICENSE 齐全
  4. spec 排除了测试夹具与 pytest（不能把 30MB 基准数据打进包）
  5. 打包产物目录“整包复制”语义：exe 与资源都在 dist/CAD_Easy 下
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.getcwd())

ROOT = Path(os.getcwd())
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


def main() -> int:
    print("=" * 76)
    print("M5：打包资源静态验收")
    print("=" * 76)

    print()
    print("1. 入口与图标")
    check("main.py 存在", (ROOT / "main.py").is_file())
    check("requirements.txt 存在", (ROOT / "requirements.txt").is_file())
    ico = ROOT / "assets" / "app.ico"
    check("图标存在", ico.is_file())
    if ico.is_file():
        from PIL import Image
        with Image.open(ico) as im:
            sizes = sorted(im.info.get("sizes", []))
            check("图标含多尺寸", len(sizes) >= 5, f"{sizes}")
            check("图标含 256×256", (256, 256) in sizes)

    print()
    print("2. PyInstaller spec")
    spec = ROOT / "CAD_Easy.spec"
    check("spec 存在", spec.is_file())
    if spec.is_file():
        s = spec.read_text(encoding="utf-8")
        check("入口指向 main.py", "'main.py'" in s)
        check("图标被打包进资源", "('assets')" in s or "'assets'" in s)
        check("ezdxf 字体被收集", "collect_data_files('ezdxf'" in s
              and "fonts/*" in s)
        for mod in ("PySide6.QtWidgets", "PySide6.QtPdf", "ezdxf.addons.odafc"):
            check(f"隐藏导入 {mod}", mod in s)
        check("排除 pytest / 测试夹具",
              "'pytest'" in s and "'tests'" in s)
        check("onedir（COLLECT）", "COLLECT(" in s)
        check("无控制台窗口", "console=False" in s)

    print()
    print("2b. 随包空白模板（P10 冷启动依赖它）")
    from app.resources import BLANK_TEMPLATE, blank_template, resource_path
    tpl = blank_template()
    check("源码树里模板可定位", tpl is not None, str(resource_path(BLANK_TEMPLATE)))
    if tpl is not None:
        check("模板非空且体积合理", 8_000 < tpl.stat().st_size < 100_000,
              f"{tpl.stat().st_size} 字节")
        raw = tpl.read_bytes()
        check("模板是 R2018", b"AC1032" in raw)
        check("模板无实体（ENTITIES 立即结束）",
              b"  2\r\nENTITIES\r\n  0\r\nENDSEC\r\n" in raw)
        check("模板含 LAYER 0 与两个空间",
              b"*Model_Space" in raw and b"*Paper_Space" in raw)
    if spec.is_file():
        check("spec 把模板打进包", "blank_r2018.dxf" in s
              and "'app/data'" in s)

    print()
    print("3. 发布配套")
    for name in ("tools/build.py", "tools/associate.py", "tools/installer.iss",
                 "docs/USER_MANUAL.md", "LICENSE"):
        check(f"{name} 存在", (ROOT / name).is_file())

    build = ROOT / "tools" / "build.py"
    if build.is_file():
        s = build.read_text(encoding="utf-8")
        check("build.py 使用 spec", "CAD_Easy.spec" in s)
        check("build.py 输出到 dist/CAD_Easy",
              "dist" in s and "CAD_Easy.exe" in s)

    manual = ROOT / "docs" / "USER_MANUAL.md"
    if manual.is_file():
        s = manual.read_text(encoding="utf-8")
        check("手册覆盖 ODA 安装", "ODA_FILE_CONVERTER" in s
              and "get_oda.py" in s)
        check("手册覆盖文件关联", "associate.py" in s)
        check("手册列出已知限制", "已知限制" in s)

    print()
    print("=" * 76)
    print(f"通过 {_passed}/{_passed + _failed} 项")
    print("=" * 76)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
