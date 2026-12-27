"""GenerationOrchestrator：批量生成任务的编排层（Phase 1）。

职责：
    1. 校验（目标冲突）；
    2. 分批：按目标 DWG 版本分组，再按 `batch_size` 切块（一次 ODA 调用
       转换一整块；后端不支持批量时自动退化为每块一个文件）；
    3. 可选并发：`workers` 个线程同时调用后端（`ConverterBackend` 无状态，
       线程安全；每个线程各起一个 ODA 子进程）；
    4. 失败隔离：一整批失败时（例如批里混进一条坏文件导致 ODA 没产出），
       自动逐个任务重试，把坏文件单独标失败，其余文件照常生成；
    5. 结果按输入顺序返回，附带每文件产出字节数与分摊耗时。
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from ..io.cancel import Cancelled
from ..io.dwg import normalize_version
from .backend import DwgBackend
from .scene import Scene

ProgressFn = Callable[[float, str], None]


@dataclass(slots=True)
class GenJob:
    """一个生成任务：场景 → 目标 DWG 路径。"""

    scene: Scene
    dst: Path
    version: str | None = None
    label: str = ""

    def __post_init__(self) -> None:
        self.dst = Path(self.dst)
        if not self.label:
            self.label = self.dst.name


@dataclass(slots=True)
class JobOutcome:
    """单个任务的结局。`elapsed_ms` 是分摊到该文件的墙钟耗时。"""

    job: GenJob
    ok: bool
    error: str | None = None
    output_bytes: int = 0
    elapsed_ms: float = 0.0


def _norm_key(p: Path) -> str:
    return os.path.normcase(str(p.resolve()))


class GenerationOrchestrator:
    """把 `GenJob` 序列交给 `DwgBackend` 批量/并发生成。"""

    def __init__(self, backend: DwgBackend, *, workers: int = 1,
                 batch_size: int = 32, isolate_failures: bool = True) -> None:
        if workers < 1:
            raise ValueError("workers 必须 ≥ 1")
        if batch_size < 1:
            raise ValueError("batch_size 必须 ≥ 1")
        self.backend = backend
        self.workers = int(workers)
        self.batch_size = int(batch_size)
        self.isolate_failures = bool(isolate_failures)

    # ------------------------------------------------------------ 分批策略
    def plan_batches(self, jobs: list[GenJob]) -> list[list[int]]:
        """返回每块的 job 下标列表。

        - 同一次后端调用内的文件必须目标版本相同（ODA 一次调用只有一个
          目标版本参数）。
        - 后端声明 `batch=False` 时，每块只有一个任务。
        """
        chunk = self.batch_size if self.backend.capabilities.batch else 1
        groups: dict[str, list[int]] = {}
        for i, j in enumerate(jobs):
            key = normalize_version(j.version) if chunk > 1 else f"#{i}"
            groups.setdefault(key, []).append(i)
        batches: list[list[int]] = []
        for idxs in groups.values():
            for a in range(0, len(idxs), chunk):
                batches.append(idxs[a:a + chunk])
        return batches

    # ------------------------------------------------------------ 执行
    def run(self, jobs: Iterable[GenJob], *, progress: ProgressFn | None = None,
            cancel=None) -> list[JobOutcome]:
        job_list = list(jobs)
        if not job_list:
            if progress is not None:
                progress(1.0, "没有任务")
            return []

        # 目标冲突校验：并发写同一目标会互相覆盖。
        seen: dict[str, int] = {}
        for i, j in enumerate(job_list):
            k = _norm_key(j.dst)
            if k in seen:
                raise ValueError(
                    f"多个任务指向同一目标：{j.dst}（任务 {seen[k]} 与 {i}）")
            seen[k] = i

        total = len(job_list)
        outcomes: list[JobOutcome | None] = [None] * total
        done = 0
        lock = threading.Lock()

        def report(frac: float, msg: str) -> None:
            if progress is None:
                return
            try:
                progress(frac, msg)
            except Exception:                       # noqa: BLE001
                pass                                # 进度回调异常不影响生成

        def record(idxs: list[int], elapsed_each: float, error: str | None,
                   ok: bool) -> None:
            nonlocal done
            with lock:
                for i in idxs:
                    j = job_list[i]
                    ob = 0
                    if ok:
                        try:
                            ob = j.dst.stat().st_size
                        except OSError:
                            ob = 0
                    outcomes[i] = JobOutcome(
                        job=j, ok=ok, error=error, output_bytes=ob,
                        elapsed_ms=elapsed_each)
                    done += 1
                report(done / total, f"{done}/{total}")

        def run_batch(idxs: list[int]) -> None:
            sub = [job_list[i] for i in idxs]
            try:
                res = self.backend.write_many(
                    [j.scene for j in sub], [j.dst for j in sub],
                    version=sub[0].version, cancel=cancel)
            except Cancelled:
                raise
            except Exception as exc:                # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
                if len(idxs) > 1 and self.isolate_failures:
                    # 批内隔离：逐个重试，找出坏文件，别让一条坏文件拖垮整批。
                    for i2 in idxs:
                        j2 = job_list[i2]
                        try:
                            r2 = self.backend.write_many(
                                [j2.scene], [j2.dst], version=j2.version,
                                cancel=cancel)
                        except Cancelled:
                            raise
                        except Exception as exc2:   # noqa: BLE001
                            record([i2], 0.0, f"{type(exc2).__name__}: {exc2}",
                                   False)
                        else:
                            record([i2], r2.elapsed_ms, None, True)
                    return
                record(idxs, 0.0, err, False)
                return
            except BaseException:
                # 其他 BaseException（如 KeyboardInterrupt）直接向上传播
                raise
            record(idxs, res.elapsed_ms / max(1, len(idxs)), None, True)

        report(0.0, f"0/{total}")
        batches = self.plan_batches(job_list)
        if self.workers > 1 and len(batches) > 1:
            with ThreadPoolExecutor(
                    max_workers=min(self.workers, len(batches)),
                    thread_name_prefix="cadeasy-gen") as ex:
                futures = [ex.submit(run_batch, b) for b in batches]
                for f in futures:
                    f.result()                      # 传播取消/异常
        else:
            for b in batches:
                run_batch(b)

        return [o for o in outcomes if o is not None]
