"""cadeasy-gen：无头批量生成标准 DWG 的命令行入口（Phase 1）。

用法（仓库根目录）：
    python -m app.gen a.dxf b.dxf -o out/
    python -m app.gen drawings/ -r -o dwg_out/ --workers 2 --batch-size 64
    python -m app.gen drawings/ -o dwg_out/ --version R2013 --json report.json
    python -m app.gen drawings/ -o dwg_out/ --cache            # 结果缓存

约定：
    - 输入只接受 .dxf（UTF-8）；目录默认只扫一层，-r 递归。
    - 输出固定为 `<out>/<stem>.dwg`；不同源目录的同名 DXF 会冲突，直接报错。
    - 所有文件一次性（按批）交给 ODA File Converter；过程中按批打印进度，
      失败文件不拖垮其他文件（逐文件隔离重试），退出码 0/1/130。
    - `--skip-existing`：目标已存在则跳过（构建型批处理的增量模式）。
    - `--cache`：按内容寻址的结果缓存（默认关闭；`--cache-dir` 隐含启用）。
      命中时直接从缓存原子拷贝，0 次 ODA 调用；键含源文件字节哈希、目标
      版本、后端名与冻结的增量计划摘要。
    - `--audit`：让 ODA 对每个产物做 audit（默认关闭，200k 约慢 25%）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

from ..io import dwg as _dwg
from ..io.cancel import CancelToken, Cancelled
from .cache import CachedBackend, ResultCache, default_cache_dir
from .converter import ConverterBackend
from .orchestrator import GenerationOrchestrator, GenJob, JobOutcome
from .scene import Scene


def collect_sources(inputs: list[str], *, recursive: bool) -> list[Path]:
    """展开输入（文件/目录）为去重、排序后的 DXF 列表；非 DXF / 不存在直接报错。"""
    found: list[Path] = []
    seen: set[str] = set()

    def add(p: Path) -> None:
        key = os.path.normcase(str(p.resolve()))
        if key not in seen:
            seen.add(key)
            found.append(p)

    for raw in inputs:
        p = Path(raw)
        if p.is_dir():
            pattern = "**/*.dxf" if recursive else "*.dxf"
            hits = sorted(
                (q for q in p.glob(pattern)
                 if q.is_file() and q.suffix.lower() == ".dxf"),
                key=lambda q: os.path.normcase(str(q)))
            if not hits:
                print(f"警告：目录里没有 DXF：{p}", file=sys.stderr)
            for q in hits:
                add(q)
        elif p.is_file():
            if p.suffix.lower() != ".dxf":
                raise ValueError(f"只接受 DXF 输入（DWG 请用打开/导出）：{p}")
            add(p)
        else:
            raise FileNotFoundError(f"输入不存在：{p}")
    return found


def build_jobs(sources: list[Path], out_dir: Path, *, version: str | None,
               skip_existing: bool) -> tuple[list[GenJob], list[Path], list[tuple[Path, Path]]]:
    """返回 (待生成任务, 跳过的目标, 目标冲突列表)。"""
    jobs: list[GenJob] = []
    skipped: list[Path] = []
    conflicts: list[tuple[Path, Path]] = []
    by_dst: dict[str, Path] = {}
    out_dir = Path(out_dir)
    for src in sources:
        dst = out_dir / (src.stem + ".dwg")
        key = os.path.normcase(str(dst.resolve()))
        if key in by_dst:
            conflicts.append((by_dst[key], src))
            continue
        by_dst[key] = src
        if skip_existing and dst.is_file() and dst.stat().st_size > 0:
            skipped.append(dst)
            continue
        jobs.append(GenJob(scene=Scene.from_dxf(src), dst=dst, version=version,
                           label=src.name))
    return jobs, skipped, conflicts


class _ProgressPrinter:
    """把 0..1 进度压到最多 ~20 行（无头 CLI 的 stderr）。"""

    def __init__(self, *, quiet: bool = False) -> None:
        self.quiet = quiet
        self._last = -2

    def __call__(self, frac: float, msg: str) -> None:
        if self.quiet:
            return
        if frac < 0:
            print(f"  {msg}", file=sys.stderr, flush=True)
            self._last = -1
            return
        step = int(frac * 20)
        if step != self._last:
            self._last = step
            print(f"  [{frac * 100:5.1f}%] {msg}", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="cadeasy-gen",
        description="无头批量生成标准 DWG（DXF → ODA File Converter → DWG）")
    ap.add_argument("srcs", nargs="+", help="DXF 文件或目录")
    ap.add_argument("-o", "--out", required=True, help="输出目录")
    ap.add_argument("--version", default=None,
                    help="目标 DWG 版本（R12/R2000/…/R2018，默认 R2018）")
    ap.add_argument("-r", "--recursive", action="store_true",
                    help="递归扫描子目录")
    ap.add_argument("--workers", type=int, default=1,
                    help="并发 ODA 进程数（默认 1；4 核机上 >2 通常变慢）")
    ap.add_argument("--batch-size", type=int, default=32,
                    help="每次 ODA 调用转换的文件数（默认 32）")
    ap.add_argument("--timeout", type=float, default=300.0,
                    help="单次 ODA 调用超时秒数（默认 300）")
    ap.add_argument("--skip-existing", action="store_true",
                    help="目标 DWG 已存在（非空）则跳过")
    ap.add_argument("--no-isolate", action="store_true",
                    help="关闭批内失败隔离（默认一批失败时逐个重试）")
    ap.add_argument("--audit", action="store_true",
                    help="让 ODA 对每个产物做 audit（默认关闭，200k 约慢 25%%）")
    ap.add_argument("--cache", action="store_true",
                    help="启用按内容寻址的结果缓存（相同内容/版本命中时跳过 ODA）")
    ap.add_argument("--cache-dir", default=None,
                    help=f"结果缓存目录（隐含 --cache；默认 {default_cache_dir()}）")
    ap.add_argument("--cache-max-entries", type=int, default=0,
                    help="缓存最多保留条数，0 = 不限（默认 0）")
    ap.add_argument("--json", default=None, help="把生成报告写成 JSON 文件")
    ap.add_argument("--quiet", action="store_true", help="不打印进度")
    args = ap.parse_args(argv)

    t_start = time.perf_counter()
    try:
        sources = collect_sources(args.srcs, recursive=args.recursive)
    except (ValueError, FileNotFoundError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if not sources:
        print("错误：没有可生成的 DXF 文件", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    version = _dwg.normalize_version(args.version) if args.version else None
    jobs, skipped, conflicts = build_jobs(
        sources, out_dir, version=version, skip_existing=args.skip_existing)
    if conflicts:
        for a, b in conflicts:
            print(f"错误：输出文件名冲突：{a} 与 {b}", file=sys.stderr)
        print("提示：请把同名 DXF 分批生成到不同输出目录", file=sys.stderr)
        return 2

    if jobs and not _dwg.available():
        print("错误：未找到 ODA File Converter，无法生成 DWG。"
              "请运行 tools/get_oda.py --install 安装。", file=sys.stderr)
        return 2

    inner = ConverterBackend(timeout=args.timeout, audit=args.audit)
    cache_enabled = bool(args.cache or args.cache_dir is not None)
    cache: ResultCache | None = None
    backend = inner
    if cache_enabled:
        cache = ResultCache(args.cache_dir or default_cache_dir(),
                            max_entries=args.cache_max_entries or None)
        backend = CachedBackend(inner, cache)
    orch = GenerationOrchestrator(
        backend, workers=args.workers, batch_size=args.batch_size,
        isolate_failures=not args.no_isolate)
    prog = _ProgressPrinter(quiet=args.quiet)

    if not args.quiet:
        extra = (f"，缓存 {cache.root}" if cache is not None else "")
        extra += ("，audit" if args.audit else "")
        print(f"cadeasy-gen：{len(sources)} 个 DXF → {len(jobs)} 个 DWG"
              + (f"，跳过已存在 {len(skipped)} 个" if skipped else "")
              + f"（后端 {backend.name}，workers={args.workers}，"
                f"batch={args.batch_size}{extra}）", file=sys.stderr)

    # 把执行放进工作线程：主线程只在 0.2s 轮询里等待，Ctrl+C 能立刻置位
    # 取消令牌，由 dwg 层杀掉正在跑的 ODA 子进程。
    token = CancelToken()
    box: dict = {}

    def target() -> None:
        try:
            box["outcomes"] = orch.run(jobs, progress=prog, cancel=token)
        except BaseException as exc:            # noqa: BLE001
            box["error"] = exc

    th = threading.Thread(target=target, name="cadeasy-gen", daemon=True)
    th.start()
    cancelled = False
    try:
        while th.is_alive():
            th.join(0.2)
    except KeyboardInterrupt:
        cancelled = True
        token.cancel()
        print("\n正在取消（终止 ODA 子进程）…", file=sys.stderr)
        try:
            th.join(10.0)
        except KeyboardInterrupt:
            pass
    elapsed_ms = (time.perf_counter() - t_start) * 1000.0

    outcomes: list[JobOutcome] = list(box.get("outcomes") or [])
    error = box.get("error")
    if isinstance(error, Cancelled):
        cancelled = True
        error = None
    if error is not None and not isinstance(error, Cancelled):
        print(f"错误：{type(error).__name__}: {error}", file=sys.stderr)

    ok = [o for o in outcomes if o.ok]
    failed = [o for o in outcomes if not o.ok]
    for o in failed:
        print(f"  ✗ {o.job.label}: {o.error}", file=sys.stderr)

    n_files = len(jobs)
    rate = (len(ok) / (elapsed_ms / 1000.0)) if elapsed_ms > 0 else 0.0
    if cancelled:
        status = "已取消"
        code = 130
    elif error is not None or failed or len(ok) != n_files:
        status = "有失败"
        code = 1
    else:
        status = "完成"
        code = 0
    cache_note = ""
    if cache is not None:
        cs = cache.stats
        cache_note = (f"，缓存命中 {cs.hits}/{cs.hits + cs.misses}"
                      f"（写入 {cs.stores}）")
    print(f"{status}：成功 {len(ok)} / 失败 {len(failed)} / 跳过 {len(skipped)}"
          f"，耗时 {elapsed_ms:.0f} ms（{rate:.1f} 文件/s）{cache_note}",
          flush=True)

    if args.json:
        report = {
            "status": status,
            "backend": backend.name,
            "inner_backend": inner.name,
            "audit": bool(args.audit),
            "version": version or _dwg.DWG_VERSION,
            "oda": str(_dwg.find_converter()),
            "out_dir": str(out_dir),
            "cache_enabled": cache is not None,
            "cache_dir": str(cache.root) if cache is not None else None,
            "cache_stats": cache.stats.as_dict() if cache is not None else None,
            "total": n_files,
            "ok": len(ok),
            "failed": len(failed),
            "skipped": [str(p) for p in skipped],
            "cancelled": cancelled,
            "elapsed_ms": round(elapsed_ms, 1),
            "files_per_s": round(rate, 2),
            "results": [
                {
                    "src": str(o.job.scene.dxf_path),
                    "dst": str(o.job.dst),
                    "ok": o.ok,
                    "error": o.error,
                    "output_bytes": o.output_bytes,
                    "elapsed_ms": round(o.elapsed_ms, 1),
                }
                for o in outcomes
            ],
        }
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return code


if __name__ == "__main__":                              # pragma: no cover
    raise SystemExit(main())
