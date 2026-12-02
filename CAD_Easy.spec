# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（onedir，Windows）。

构建：
    python tools/build.py

产物：
    dist/CAD_Easy/CAD_Easy.exe

关键点：
  * `main.py` 要排除测试基准夹具（tests/ 不打包）
  * PySide6 的 Qt 平台插件由 hook 自动收集
  * ezdxf 的字体资源需显式带入（文字渲染要用到 SHX/TTF 索引）
  * `app/data/blank_r2018.dxf` 必须带入：`Document.new()` 复制它来建空图，
    缺了会退回 `ezdxf.new()`，冷启动多花约 1s（见 docs/REVIEW_2026-12.md §1.2）
  * ODA File Converter 是外部程序，不随包分发；由 tools/get_oda.py 安装
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPEC_DIR if 'SPEC_DIR' in globals() else '.').resolve()

ICON = ROOT / 'assets' / 'app.ico'

a = Analysis(
    [str(ROOT / 'main.py')],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ICON), 'assets'),
        # 空白模板：`app/resources.py` 在冻结版里按 sys._MEIPASS/app/data 找
        (str(ROOT / 'app' / 'data' / 'blank_r2018.dxf'), 'app/data'),
    ] + collect_data_files('ezdxf', includes=['fonts/*', 'fonts/**/*']),
    hiddenimports=[
        'PySide6.QtCore', 'PySide6.QtGui', 'PySide6.QtWidgets',
        'PySide6.QtSvg', 'PySide6.QtPdf', 'PySide6.QtPdfWidgets',
        'PySide6.QtNetwork',
        'numpy',
        'ezdxf', 'ezdxf.addons.odafc', 'ezdxf.addons.drawing',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'pytest', 'tkinter', 'matplotlib', 'scipy',
        'PyInstaller', 'tests',
    ],
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='CAD_Easy',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON) if ICON.is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='CAD_Easy',
)
