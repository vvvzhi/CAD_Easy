"""运行日志。

═══ 为什么自己写而不用 `logging` ═══

本项目的日志需求只有三条，标准库要写三十行配置才能覆盖，而多出来的
Handler/Formatter/Filter 体系反倒是维护负担：

    1. 出问题时用户能把日志发过来 —— 必须是**文件**，且不能被控制台
       编码问题打断（Windows 控制台默认 GBK，遇到路径里的中文全都
       抛 UnicodeEncodeError）。
    2. 大循环里打点不能被日志拖慢 —— 关闭时必须是**一次布尔判断**，
       不是「构造字符串再丢弃」。
    3. 引擎内部的性能数字（P1/P2/P9）和用户的「打开失败」要能一起看。
       用同一个文件、同一个时间轴，才看得出「慢」和「错」的先后。

因此实现上是：一个惰性的文件句柄 + 一个环形内存缓冲（崩溃时把最近
200 条一起写进文件，因为崩溃现场往往只剩这几条有用）。
"""

from __future__ import annotations

import os
import sys
import time
import traceback
from collections import deque
from pathlib import Path

#: 内存里保留的最近日志条数。崩溃转储时整体写出。
_RING = 200

#: 全局开关。`set_enabled(False)` 之后 `log()` 只做一次 `if` 就返回。
_enabled = True
#: 是否同步刷盘。调试时打开，正常运行时靠缓冲区合并写入。
_flush_each = False

_ring: deque[tuple[float, str, str]] = deque(maxlen=_RING)
_path: Path | None = None
_fh = None


# ---------------------------------------------------------------- 路径

def default_log_path() -> Path:
    """日志文件位置：用户目录下的 `CAD_Easy/cadeasy.log`。

    ═══ 为什么不写在程序目录 ═══
    程序可能装在 `C:\\Program Files\\`（需要管理员权限才可写），也可能
    从 U 盘运行（拔掉就没了）。用户目录是唯一保证可写且稳定的位置。
    """
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        d = Path(base) / "CAD_Easy"
    else:
        d = Path.home() / ".cadeasy"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return Path.home() / "cadeasy.log"
    return d / "cadeasy.log"


def set_path(path: str | Path | None) -> Path:
    """指定日志文件（None = 回到默认位置）。已有句柄会被关闭。"""
    global _path, _fh
    _close_fh()
    _path = Path(path) if path is not None else default_log_path()
    return _path


def _get_fh():
    """惰性打开日志文件。

    ═══ 为什么不在 import 时打开 ═══
    测试会导入整个 `app` 包几十次。import 时开文件等于每次测试都往用户
    目录写一个文件，且多个进程/测试并发时会互相截断。
    """
    global _path, _fh
    if _fh is not None:
        return _fh
    if _path is None:
        _path = default_log_path()
    try:
        _path.parent.mkdir(parents=True, exist_ok=True)
        _fh = open(_path, "a", encoding="utf-8", buffering=1, errors="replace")
    except OSError:
        _fh = None
    return _fh


def _close_fh() -> None:
    global _fh
    if _fh is not None:
        try:
            _fh.close()
        except OSError:
            pass
        _fh = None


# ---------------------------------------------------------------- 开关

def set_enabled(on: bool) -> None:
    """总开关。性能测试里关掉可以排除日志本身的干扰。"""
    global _enabled
    _enabled = bool(on)


def enabled() -> bool:
    return _enabled


def set_flush_each(on: bool) -> None:
    """每条都刷盘（调试用）。正常运行时合并写入快一个数量级。"""
    global _flush_each
    _flush_each = bool(on)


def path() -> Path | None:
    return _path


# ---------------------------------------------------------------- 写入

_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
_min_level = 20                       # 默认 INFO；DEBUG 要显式打开


def set_level(level: str) -> None:
    global _min_level
    _min_level = _LEVELS.get(str(level).upper(), 20)


def log(msg: str, level: str = "INFO") -> None:
    """写一条日志。

    ═══ 调用点要便宜 ═══
    `enabled()` 未开时第一行就返回。**不要**在调用点拼 f-string 之外的
    重活（例如 `", ".join(str(x) for x in huge_list)`）—— 那种开销发生
    在进入本函数之前，这里拦不住。
    """
    if not _enabled:
        return
    lv = _LEVELS.get(level, 20)
    if lv < _min_level:
        return
    ts = time.time()
    text = str(msg)
    _ring.append((ts, level.upper(), text))
    fh = _get_fh()
    if fh is None:
        return
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        fh.write(f"{stamp}.{int(ts * 1000) % 1000:03d} "
                 f"{level.upper():5s} {text}\n")
        if _flush_each:
            fh.flush()
    except (OSError, ValueError):
        pass


def debug(msg: str) -> None:
    log(msg, "DEBUG")


def info(msg: str) -> None:
    log(msg, "INFO")


def warn(msg: str) -> None:
    log(msg, "WARN")


def error(msg: str) -> None:
    log(msg, "ERROR")


def exception(msg: str, exc: BaseException | None = None) -> None:
    """记一条异常（含栈）。用于「捕获了但要看得出原因」的地方。"""
    if exc is None:
        text = traceback.format_exc()
    else:
        text = "".join(traceback.format_exception(
            type(exc), exc, exc.__traceback__))
    log(f"{msg}\n{text.rstrip()}", "ERROR")


# ---------------------------------------------------------------- 崩溃转储

def dump_ring(reason: str = "") -> Path | None:
    """把内存里最近 `_RING` 条日志整体写进文件。

    `main.py` 的 excepthook 调它：崩溃时进程可能没机会刷缓冲区，
    而缓冲区里的最后几十条往往正是出事前的那几步。
    返回写出的文件路径（失败返回 None）。
    """
    fh = _get_fh()
    if fh is None:
        return None
    try:
        fh.write(f"\n===== 崩溃转储 {time.strftime('%Y-%m-%d %H:%M:%S')} "
                 f"=====\n")
        if reason:
            fh.write(f"原因：{reason}\n")
        for ts, level, text in _ring:
            stamp = time.strftime("%H:%M:%S", time.localtime(ts))
            fh.write(f"  {stamp}.{int(ts * 1000) % 1000:03d} "
                     f"{level:5s} {text}\n")
        fh.write("===== 转储结束 =====\n")
        fh.flush()
    except (OSError, ValueError):
        return None
    return _path


def clear() -> None:
    """清空内存缓冲与日志文件（测试用）。"""
    _ring.clear()
    if _path is not None and _path.exists():
        try:
            _close_fh()
            _path.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- 便捷计时

class Timer:
    """`with Timer("打开文件"): ...` → 结束时写一条带耗时的 INFO。

    ═══ 为什么不用 `time.perf_counter()` 手写 ═══
    性能打点在这个项目里有二十多处（P1/P2/P4/P5/P6/P7/P9/P10）。手写
    每次都要三行样板，且容易漏掉异常分支的计时（`finally` 里才写）。
    """

    __slots__ = ("label", "t0", "level")

    def __init__(self, label: str, level: str = "INFO") -> None:
        self.label = label
        self.level = level
        self.t0 = 0.0

    def __enter__(self) -> "Timer":
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, *exc) -> bool:
        if _enabled:
            ms = (time.perf_counter() - self.t0) * 1000.0
            tail = ""
            if exc and exc[0] is not None:
                tail = f"（异常 {exc[0].__name__}）"
            log(f"{self.label}  {ms:.1f} ms{tail}", self.level)
        return False                 # 不吞异常


def stdout_safe() -> None:
    """把 stdout/stderr 改成「遇到无法编码的字符就替换」。

    ═══ 为什么必须做 ═══
    Windows 控制台默认 GBK。本项目日志里有中文路径、用户文本、
    AutoCAD 的 `%%` 控制码 —— 任何 `print()` 都可能抛
    `UnicodeEncodeError`，而 print 抛异常发生在**正常流程**里，
    表现为「打开某张图就崩」，栈里却只有 print。启动时调一次即可。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError):
            pass
