"""交互层：捕捉、橡皮筋预览、输入解析等「光标语义」相关逻辑。

与 `app.command` 的分工：
    `app.command` 负责「对文档做什么」（增删改、撤销），必须走命令层；
    `app.interact` 只负责「光标指向哪里」，不修改文档。
"""

from __future__ import annotations

from .snap import (  # noqa: F401
    CENTER,
    ENDPOINT,
    GRID,
    INTERSECTION,
    LABEL,
    MIDPOINT,
    NEAREST,
    PERPENDICULAR,
    QUADRANT,
    TANGENT,
    Snap,
    SnapEngine,
)
