"""异步 IO：把打开/保存放到工作线程，UI 不再冻结。

═══ 为什么需要 ═══
M0 的 `_open()` / `_do_save()` 都在主线程同步执行。即使 P1 已经做到 6.6s、
G2 保存做到 38ms，**DWG 的 ODA 转换仍有 6 秒**——这段时间窗口不重绘、
不响应点击，用户看到的是"程序卡死"。这是 G4 要解决的核心问题。

═══ 线程边界 ═══
Qt 对象（尤其 `QPainterPath`）**不能跨线程创建**。好在天然有分界：

    工作线程：解析 DXF/DWG、建注册表、空间索引、图层表   ← 纯 Python + numpy
    主线程：  瓦片构建（`TileGrid.build`，造 QPainterPath）、切换文档、重绘

因此 `open` 的异步只覆盖前半段；瓦片构建回到主线程后在同一个事件循环里
分帧完成（`canvas.prepare()` 已经支持 `progress` 回调）。这样既避免了
跨线程造 Qt 对象，又不会让 UI 卡死。

═══ 取消 ═══
协作式：`CancelToken` 是个带 `threading.Event` 的令牌，IO 代码在检查点
调 `token.check()`，被取消时抛 `Cancelled`。

检查点密度由代价决定：
    - ODA 子进程转换（6s）：50ms 轮询，可立即终止子进程
    - 解析阶段之间（各 1–3s）：在阶段边界检查

不追求「任意指令级中断」：那需要把 numpy 解析拆成小块，收益远小于
复杂度，而且会拖慢正常路径。

═══ 进度 ═══
`progress(frac, msg)`，`frac < 0` 表示无法估计（ODA 转换）→ UI 显示
不确定进度条（QProgressBar 的忙碌动画）。
"""

from __future__ import annotations

import threading
import time
import traceback
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QThread, Signal


class Cancelled(Exception):
    """工作线程被用户取消。"""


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


class IoThread(QThread):
    """在工作线程里跑一个函数，用信号把结果送回主线程。

    用法：
        t = IoThread(lambda tok, prog: Document.open_fast(p, progress=prog,
                                                          cancel=tok))
        t.progress.connect(...)
        t.done.connect(...)
        t.failed.connect(...)
        t.start()

    信号发射是跨线程安全的：Qt 自动用 QueuedConnection 投递到接收者
    所在线程的事件循环，因此槽函数总在主线程执行。
    """

    #: (frac, message)；frac < 0 表示进度未知
    progress = Signal(float, str)
    #: 成功，参数是函数的返回值
    done = Signal(object)
    #: 失败，参数是错误描述（含类型名）
    failed = Signal(str)
    #: 被取消
    aborted = Signal()

    def __init__(self, fn: Callable, parent=None, name: str = "") -> None:
        super().__init__(parent)
        self._fn = fn
        self._token = CancelToken()
        self._label = name or getattr(fn, "__name__", "io")

    # ------------------------------------------------------------ 控制

    def cancel(self) -> None:
        self._token.cancel()

    @property
    def token(self) -> CancelToken:
        return self._token

    @property
    def label(self) -> str:
        return self._label

    # ------------------------------------------------------------ 执行

    def run(self) -> None:
        def report(frac: float, msg: str) -> None:
            # 主线程可能已切走任务；这里只管发，接收端自己判断是否过期
            self.progress.emit(float(frac), str(msg))

        try:
            result = self._fn(self._token, report)
        except Cancelled:
            self.aborted.emit()
        except BaseException as exc:                  # noqa: BLE001
            # 工作线程里的异常绝不能逃逸：QThread.run 抛出会导致进程终止。
            detail = f"{type(exc).__name__}: {exc}"
            if not isinstance(exc, (OSError, ValueError, RuntimeError)):
                detail += "\n" + "".join(
                    traceback.format_exception_only(type(exc), exc))
            self.failed.emit(detail)
        else:
            if self._token.cancelled:
                self.aborted.emit()
            else:
                self.done.emit(result)


# ══════════════════════════════════════════════════════════════════
# 高层封装
# ══════════════════════════════════════════════════════════════════

def open_task(path: str | Path) -> Callable:
    """返回一个可交给 `IoThread` 的「打开文档」函数。

    只做解析 + 索引（纯数据），**不碰 Qt**；瓦片构建由调用方在主线程做。
    """
    p = str(path)

    def run(token: CancelToken, report: Callable[[float, str], None]):
        from ..kernel.document import Document

        return Document.open_fast(p, progress=report, cancel=token)

    run.__name__ = f"open:{Path(p).name}"
    return run


def save_task(doc, path: str | Path, *, dwg_version: str | None = None) -> Callable:
    """返回一个可交给 `IoThread` 的「保存文档」函数。"""
    p = Path(path)
    name = p.name

    def run(token: CancelToken, report: Callable[[float, str], None]):
        token.check()
        report(0.05, f"准备保存 {name}")
        doc.save(p, progress=report, cancel=token, dwg_version=dwg_version)
        return p

    run.__name__ = f"save:{name}"
    return run


def convert_progress(frac: float, msg: str) -> None:
    """占位：供旧代码平滑迁移。"""
    return None
