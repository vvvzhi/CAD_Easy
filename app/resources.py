"""随包静态资源定位。

═══ 为什么需要这个模块 ═══
`Document.new()` 早先调用 `ezdxf.new("R2018")` 现造空模板，实测 986–1210ms
（`import ezdxf` + 构建默认表 + 序列化），而 P10 冷启动判据是 1.5s。同一份
空模板每次启动都重新生成，产物却逐字节相同 —— 纯浪费。改为随包发布一份
预生成的 `data/blank_r2018.dxf`（18KB），启动时复制到临时目录后走
`open_fast()`，实测 23.5ms。

═══ 冻结版（PyInstaller）路径 ═══
onedir 模式下资源被解到 `sys._MEIPASS`；源码运行时就在 `app/data/`。
`resource_path()` 两种都覆盖，调用方不必关心自己是不是被打包过。
"""

from __future__ import annotations

import sys
from pathlib import Path

#: 空白 R2018 模板（UTF-8、无实体、含 LAYER 0 与 *Model_Space/*Paper_Space）
BLANK_TEMPLATE = "blank_r2018.dxf"


def resource_path(name: str) -> Path:
    """返回随包资源的绝对路径（不保证存在，调用方需自检）。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "app" / "data" / name
    return Path(__file__).resolve().parent / "data" / name


def blank_template() -> Path | None:
    """空白模板路径；文件缺失时返回 None，让调用方退回 `ezdxf.new()`。"""
    p = resource_path(BLANK_TEMPLATE)
    return p if p.is_file() else None
