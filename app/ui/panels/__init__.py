"""侧边面板：图层管理器 / 属性 / 命令行。

每个面板都是普通 QWidget，由 `MainWindow` 装进 QDockWidget。面板本身
不直接改文档 —— 所有变更经 `Canvas.editor`（命令层）走，保证撤销与
增量保存语义一致。
"""

from .command_line import CommandLinePanel
from .layers_panel import LayerPanel
from .properties_panel import PropertiesPanel

__all__ = ("LayerPanel", "PropertiesPanel", "CommandLinePanel")
