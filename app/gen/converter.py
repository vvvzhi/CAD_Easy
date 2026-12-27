"""ConverterBackend：ODA File Converter 后端（免费、无状态、支持批量）。

把「场景 → 暂存 DXF → 一次 ODA 目录调用 → 原子替换目标」封成 `DwgBackend`：

    - 干净场景（`Scene.from_dxf`）：源 DXF 直接交给 ODA 暂存，不重复序列化。
    - 脏场景（`Scene.from_document`）：先用 `fast_write.save_dxf` 把增量改动
      写到暂存 DXF（200k 约 40ms），再交给 ODA。
    - 一批场景共用**一次** ODA 调用：进程启动成本（冷启动可达 3s，热启动
      0.4–0.5s）只付一次。全部产物校验通过后才逐个原子替换目标。

无持久会话：每次 `write_many` 都是全量转换。要突破单文件 200k 的
ODA 转换墙钟，需要 ODA Drawings SDK 的持久 worker（`incremental=True`），
见 `docs/GEN_ARCH_2026-12.md` 的 Phase 2 说明。

两个在 Phase 2 实测出来的吞吐参数：
    - `audit=False`（默认）：ODA 的 audit 开关对 200k 图纸要慢 ~25%，
      产出语义与开启时完全一致（读回逐列 0 误差）；需要 ODA 侧校验时传 True。
    - 目标版本 R12–R2004 且暂存 DXF 含中文时，`dwg.convert_files` 自动把
      暂存副本的 `$DWGCODEPAGE` 设为 ANSI_936，中文 TEXT/MTEXT/图层名无损。
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path
from typing import Sequence

from ..io import dwg as _dwg
from ..io.cancel import check_cancel
from .backend import BackendCapabilities, WriteResult
from .scene import Scene


def _check_cancel(cancel) -> None:
    """兼容 `.check()` 与 `.cancelled` 两种令牌形态。"""
    check_cancel(cancel)


class ConverterBackend:
    """ODA File Converter 后端（免费路径）。"""

    name = "oda-file-converter"
    capabilities = BackendCapabilities(
        name=name,
        batch=True,
        incremental=False,
        commercial=False,
        dwg_versions=tuple(_dwg.DWG_VERSIONS),
        notes="ODA File Converter 命令行；批量目录一次调用；无持久会话；"
              "支持 R12–R2018（ACAD12–ACAD2018）",
    )

    def __init__(self, *, timeout: float = 300.0, audit: bool = False) -> None:
        self.timeout = float(timeout)
        self.audit = bool(audit)

    # ------------------------------------------------------------ DwgBackend
    def write(self, scene: Scene, dst: str | Path, *, version: str | None = None,
              progress=None, cancel=None) -> WriteResult:
        return self.write_many([scene], [dst], version=version,
                               progress=progress, cancel=cancel)

    def write_many(self, scenes: Sequence[Scene], dsts: Sequence[str | Path], *,
                   version: str | None = None, progress=None,
                   cancel=None) -> WriteResult:
        scene_list = list(scenes)
        dst_list = [Path(d) for d in dsts]
        if len(scene_list) != len(dst_list):
            raise ValueError(
                f"scenes 与 dsts 数量不一致：{len(scene_list)} vs {len(dst_list)}")
        if not scene_list:
            return WriteResult(paths=[], backend=self.name, elapsed_ms=0.0)

        t0 = time.perf_counter()
        work = Path(tempfile.mkdtemp(prefix="cadeasy_gen_"))
        try:
            # 1) 脏场景先写成暂存 DXF；干净场景直接用源文件。
            staged: list[Path] = []
            for i, sc in enumerate(scene_list):
                _check_cancel(cancel)
                if sc.is_clean:
                    staged.append(Path(sc.dxf_path))
                else:
                    p = work / f"s{i:05d}.dxf"
                    sc.write_dxf(p)
                    staged.append(p)
                if progress is not None and len(scene_list) > 1 and i + 1 < len(scene_list):
                    # 写暂存阶段占整次调用很小一部分，只报 0–0.1
                    progress(0.1 * (i + 1) / len(scene_list),
                             f"准备场景 {i + 1}/{len(scene_list)}")

            # 2) 一次 ODA 调用转换整批（内部：暂存、转换、校验、原子替换）。
            _check_cancel(cancel)
            if progress is not None:
                progress(-1.0, f"ODA 转换 {len(scene_list)} 个文件")
            st = _dwg.ConvertStats()
            _dwg.convert_files(
                staged, dst_list, output="DWG", version=version,
                timeout=self.timeout, cancel=cancel, stats=st,
                audit=self.audit)
            elapsed = (time.perf_counter() - t0) * 1000.0
            if progress is not None:
                progress(1.0, "完成")
            stats = st.as_dict()
            stats["audit"] = self.audit
            return WriteResult(
                paths=dst_list,
                backend=self.name,
                elapsed_ms=elapsed,
                oda_calls=1,
                input_bytes=st.input_bytes,
                output_bytes=st.output_bytes,
                stats=stats,
            )
        finally:
            shutil.rmtree(work, ignore_errors=True)
