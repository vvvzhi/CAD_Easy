"""DWG 生成后端协议与公共结果类型（Phase 1）。

`DwgBackend` 是生成内核的唯一边界：输入 `Scene`，输出标准 DWG。
当前实现是 `ConverterBackend`（ODA File Converter，免费、无状态、支持批量）；
将来接入 ODA Drawings SDK 时新增 `OdaSdkBackend`（常驻 worker、持久会话、
增量 apply），编排器、CLI、测试与 Scene 都不用改。

能力声明（`BackendCapabilities`）不撒谎：
    - `batch`：一次调用能否转换多个文件（Converter = True）
    - `incremental`：能否在持久会话里对场景增量 apply 后再整库写出
      （Converter = False，每次都是全量转换；SDK 后端的增量也仅指
      「内存库增量 apply + 整库写」，不是 DWG 字节级补丁）
    - `commercial`：是否需要商业授权
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Sequence, runtime_checkable

from .scene import Scene


@dataclass(slots=True)
class BackendCapabilities:
    """后端的静态能力声明（供编排器/CLI 决定分批与并发策略）。"""

    name: str
    batch: bool = False
    incremental: bool = False
    commercial: bool = False
    dwg_versions: tuple[str, ...] = ()
    notes: str = ""


@dataclass(slots=True)
class WriteResult:
    """一次写入调用（单文件或一批）的结果。

    `paths` 是本次调用写出的全部目标（与输入一一对应、顺序一致）；
    `elapsed_ms` 是整次调用的墙钟时间；`oda_calls` 是付出多少个子进程
    启动成本（批量 = 1，逐个转换 = 文件数）。
    """

    paths: list[Path]
    backend: str
    elapsed_ms: float
    oda_calls: int = 0
    input_bytes: int = 0
    output_bytes: int = 0
    stats: dict = field(default_factory=dict)

    @property
    def files(self) -> int:
        return len(self.paths)

    @property
    def path(self) -> Path:
        """单文件写入的便捷访问。"""
        if len(self.paths) != 1:
            raise ValueError(f"本批有 {len(self.paths)} 个文件，请用 paths")
        return self.paths[0]


@runtime_checkable
class DwgBackend(Protocol):
    """DWG 生成后端协议。

    实现约定：
        - `write_many` 必须线程安全（编排器可并发调用同一个后端实例）。
        - 失败时不得留下半成品覆盖已有目标（由后端实现保证原子替换）。
        - `progress(frac, msg)`：frac < 0 表示进度未知；`cancel` 只需支持
          `.cancelled` 属性或 `.check()` 方法（`app.io.cancel.CancelToken` 两者都有）。
        - 被取消时抛 `app.io.cancel.Cancelled`，不要吞掉。
    """

    name: str
    capabilities: BackendCapabilities

    def write(self, scene: Scene, dst: str | Path, *, version: str | None = None,
              progress=None, cancel=None) -> WriteResult:
        ...

    def write_many(self, scenes: Sequence[Scene], dsts: Sequence[str | Path], *,
                   version: str | None = None, progress=None,
                   cancel=None) -> WriteResult:
        ...
