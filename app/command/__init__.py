"""命令层（G3）：绘制、选择、修改、撤销。

分层：
    editable.py  列式数组的可写视图（唯一碰 `FastEntities` 的地方）
    delta.py     Delta / EditSet / UndoStack（撤销数据）
    base.py      Command / Transaction（唯一写入口）
    draw.py      绘制与删除命令
    modify.py    移动 / 复制 / 旋转等
    editor.py    门面：命令执行 + 撤销栈 + 渲染失效

**核心约束**：命令层全程不调用 `ensure_ezdxf()`。打开 200k 图纸后
`Document.doc` 保持 None，第一次画线不该等 14 秒。
"""

from .base import Command, CommandError, Transaction
from .delta import Delta, EditSet, UndoStack
from .draw import DeleteCommand, DrawCommand
from .editable import EditError, EditTable
from .editor import Editor
from .grip import GripCommand
from .modify import CopyCommand, MoveCommand, RotateCommand, ScaleCommand
from .mirror import MirrorCommand
from .array import RectArrayCommand, PolarArrayCommand
from .offset import OffsetCommand
from .trim import TrimCommand
from .select import Selection, grip_hit, grip_points, hit_test, hit_test_box

__all__ = [
    "Command", "CommandError", "Transaction",
    "Delta", "EditSet", "UndoStack",
    "DrawCommand", "DeleteCommand",
    "MoveCommand", "CopyCommand", "RotateCommand", "ScaleCommand",
    "GripCommand",
    "MirrorCommand", "RectArrayCommand", "PolarArrayCommand",
    "OffsetCommand", "TrimCommand",
    "Selection", "hit_test", "hit_test_box", "grip_points", "grip_hit",
    "EditError", "EditTable", "Editor",
]
