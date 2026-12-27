"""协作式取消原语（纯 Python，不依赖 Qt）。

`async_io` 的 GUI 线程封装与 `gen` 的无头生成链路共用同一套取消语义：
    - 调用方持有令牌，置位 `cancel()`；
    - IO 代码在检查点调 `token.check()` 或读取 `.cancelled`，被取消时抛
      `Cancelled`（ODA 子进程会被杀掉再抛）。

放在独立模块是为了让无头路径（CLI / 批量生成）不必导入 PySide6。
`app.io.async_io` 重新导出这两个名字，旧导入路径保持不变。
"""

from __future__ import annotations

import threading


class Cancelled(Exception):
    """工作线程/生成任务被用户取消。"""


class CancelToken:
    """协作式取消令牌（线程安全）。"""

    __slots__ = ("_ev",)

    def __init__(self) -> None:
        self._ev = threading.Event()

    def cancel(self) -> None:
        self._ev.set()

    @property
    def cancelled(self) -> bool:
        return self._ev.is_set()

    def check(self) -> None:
        if self._ev.is_set():
            raise Cancelled()

    def sleep(self, seconds: float) -> None:
        """可被取消打断的等待（用于子进程轮询）。"""
        if self._ev.wait(seconds):
            raise Cancelled()


def check_cancel(cancel) -> None:
    """兼容两种令牌形态：`.check()` 方法（CancelToken）或 `.cancelled` 属性。

    被取消时统一抛 `Cancelled`；`None` 表示不可取消。
    """
    if cancel is None:
        return
    chk = getattr(cancel, "check", None)
    if chk is not None:
        chk()
    elif getattr(cancel, "cancelled", False):
        raise Cancelled()
