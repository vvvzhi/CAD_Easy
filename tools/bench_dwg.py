"""Phase 0：可重复的 DWG 生成基准矩阵（零产品代码依赖改动）。

量三件事，给“DWG 生成”建立决策线：

1. 单文件规模曲线：空模板 / 1 / 1k / 10k / 100k / 200k 实体
   → 冷启动（本进程首次调用，含 ODA 冷启动）与热态中位耗时；
   → 用 `ConvertStats` 拆成 prepare（暂存拷贝）/ convert（ODA 子进程）/
     finalize（校验 + 原子替换），看时间到底花在哪。
2. 批量摊薄曲线：1 / 10 / 100 个文件（每文件 1k 实体）
   → 逐个调用（N 次 ODA 启动） vs 一次目录调用（1 次 ODA 启动）
   vs 进程池（K 个并发 ODA，每个处理一批）。
3. 输出 JSON + Markdown，便于复现与写进文档。

用法（在仓库根目录）：
    python tools/bench_dwg.py                       # 全部（约数分钟）
    python tools/bench_dwg.py --mode matrix         # 只跑规模曲线
    python tools/bench_dwg.py --mode batch --batch-counts 1,10 --workers 1,2,4
    python tools/bench_dwg.py --json out.json --md out.md

说明：
    - 样例文件缓存在系统临时目录 `cadeasy_bench_dwg/`，200k 直接复用
      `tests/_bench_big.dxf`（200,100 实体），生成耗时不计入测量。
    - 没有 ODA File Converter 时直接退出（退出码 2）。
    - 不测 ODA Drawings SDK：需要商业授权与本地安装，本脚本不伪造数据。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.io.dwg import (  # noqa: E402
    ConvertStats, available, dxf_many_to_dwg, dxf_to_dwg, find_converter,
    normalize_version,
)

DEFAULT_SIZES = (0, 1, 1000, 10000, 100000, 200000)
DEFAULT_BATCH_COUNTS = (1, 10, 100)
DEFAULT_WORKERS = (2, 4)
BIG_SRC = ROOT / "tests" / "_bench_big.dxf"


# ══════════════════════════════════════════════════════════════════
# 样例文件
# ══════════════════════════════════════════════════════════════════

def _gen_dxf(n: int, path: Path) -> None:
    """与 `tests/test_save_fast.ensure_big` 相同的实体图案（line/circle/arc/lwpoly）。"""
    import ezdxf

    doc = ezdxf.new("R2018", setup=True)
    m = doc.modelspace()
    for i in range(n):
        x = (i % 800) * 50.0
        y = (i // 800) * 50.0
        k = i % 4
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40))
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15)
        elif k == 2:
            m.add_arc((x + 20, y + 20), 14, 20, 250)
        else:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb")
    tmp = path.with_suffix(".tmp.dxf")
    doc.saveas(str(tmp), encoding="utf-8")
    tmp.replace(path)


def ensure_fixture(work: Path, n: int, verbose: bool = True) -> Path:
    """返回 n 实体的 DXF 样例（缓存；200k 复用 tests/_bench_big.dxf）。"""
    fx = work / "fixtures"
    fx.mkdir(parents=True, exist_ok=True)
    dst = fx / f"n{n}.dxf"
    if dst.is_file() and dst.stat().st_size > 0:
        return dst
    if n == 0:
        src = ROOT / "app" / "data" / "blank_r2018.dxf"
        if not src.is_file():
            raise SystemExit(f"缺少空模板：{src}")
        shutil.copyfile(src, dst)
        return dst
    if n == 200000 and BIG_SRC.is_file():
        return BIG_SRC                      # 只读复用，不复制 30MB
    if verbose:
        print(f"  生成样例 {n:,} 实体（只生成一次，缓存）…", flush=True)
    _gen_dxf(n, dst)
    return dst


def entities_of(path: Path) -> int:
    """轻量数一遍 ENTITIES 段的实体（只用于报告，不计入测量）。"""
    try:
        from app.io.fast_dxf import parse_entities_section

        return int(parse_entities_section(path).n_ent)
    except Exception:
        return -1


# ══════════════════════════════════════════════════════════════════
# 单文件规模曲线
# ══════════════════════════════════════════════════════════════════

def bench_matrix(fixtures: dict[int, Path], out_dir: Path, repeat: int) -> list[dict]:
    print()
    print("=" * 78)
    print(f"1. 单文件规模曲线（每个规模 {repeat} 次：第 1 次冷态，其余热态）")
    print("=" * 78)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    for n, src in fixtures.items():
        runs: list[dict] = []
        for i in range(repeat):
            dst = out_dir / f"m{n}_{i}.dwg"
            st = ConvertStats()
            t0 = time.perf_counter()
            dxf_to_dwg(src, dst, stats=st)
            wall = (time.perf_counter() - t0) * 1000.0
            size = dst.stat().st_size if dst.is_file() else 0
            rec = {"wall_ms": round(wall, 1), "out_bytes": size,
                   **st.as_dict()}
            runs.append(rec)
            print(f"  n={n:>7,}  run{i + 1}  wall={wall:8.0f}ms  "
                  f"prep={st.prepare_ms:5.0f}  conv={st.convert_ms:8.0f}  "
                  f"fin={st.finalize_ms:5.0f}  out={size / 1e6:.2f}MB",
                  flush=True)
            dst.unlink(missing_ok=True)
        cold = runs[0]
        warm_runs = runs[1:] or runs
        warm_wall = statistics.median(r["wall_ms"] for r in warm_runs)
        warm_conv = statistics.median(r["convert_ms"] for r in warm_runs)
        row = {
            "entities": n,
            "src_bytes": src.stat().st_size,
            "cold_ms": cold["wall_ms"],
            "cold_convert_ms": cold["convert_ms"],
            "warm_median_ms": round(warm_wall, 1),
            "warm_convert_ms": round(warm_conv, 1),
            "out_bytes": warm_runs[-1]["out_bytes"],
            "runs": runs,
        }
        rows.append(row)
    return rows


# ══════════════════════════════════════════════════════════════════
# 批量摊薄曲线
# ══════════════════════════════════════════════════════════════════

def _clean_dir(d: Path) -> None:
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)


def _batch_inputs(work: Path, count: int, fixture: Path) -> list[Path]:
    in_dir = work / "batch_in" / f"n{count}"
    if not (in_dir / "f000.dxf").is_file():
        _clean_dir(in_dir)
        for i in range(count):
            shutil.copyfile(fixture, in_dir / f"f{i:03d}.dxf")
    return [in_dir / f"f{i:03d}.dxf" for i in range(count)]


def _run_directory(srcs: list[Path], out_dir: Path) -> dict:
    """一次 ODA 调用转换整批。"""
    _clean_dir(out_dir)
    dsts = [out_dir / f"f{i:03d}.dwg" for i in range(len(srcs))]
    st = ConvertStats()
    t0 = time.perf_counter()
    dxf_many_to_dwg(srcs, dsts, stats=st)
    wall = (time.perf_counter() - t0) * 1000.0
    ok = sum(1 for d in dsts if d.is_file() and d.stat().st_size > 0)
    return {"wall_ms": round(wall, 1), "ok": ok,
            "calls": 1, "convert_ms": round(st.convert_ms, 1),
            "prepare_ms": round(st.prepare_ms, 1),
            "finalize_ms": round(st.finalize_ms, 1)}


def _run_separate(srcs: list[Path], out_dir: Path) -> dict:
    """每个文件单独调用一次 ODA（现状路径）。"""
    _clean_dir(out_dir)
    dsts = [out_dir / f"f{i:03d}.dwg" for i in range(len(srcs))]
    total_conv = 0.0
    t0 = time.perf_counter()
    for s, d in zip(srcs, dsts):
        st = ConvertStats()
        dxf_to_dwg(s, d, stats=st)
        total_conv += st.convert_ms
    wall = (time.perf_counter() - t0) * 1000.0
    ok = sum(1 for d in dsts if d.is_file() and d.stat().st_size > 0)
    return {"wall_ms": round(wall, 1), "ok": ok, "calls": len(srcs),
            "convert_ms": round(total_conv, 1)}


def _run_pool(srcs: list[Path], out_dir: Path, workers: int) -> dict:
    """把文件分成 workers 组，每组一次 ODA 调用，线程并行。"""
    _clean_dir(out_dir)
    k = max(1, min(workers, len(srcs)))
    groups = [list(range(i, len(srcs), k)) for i in range(k)]
    dsts_all = [out_dir / f"f{i:03d}.dwg" for i in range(len(srcs))]

    def work(idx: list[int]) -> float:
        sub_src = [srcs[i] for i in idx]
        sub_dst = [dsts_all[i] for i in idx]
        st = ConvertStats()
        dxf_many_to_dwg(sub_src, sub_dst, stats=st)
        return st.convert_ms

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=k) as ex:
        convs = list(ex.map(work, groups))
    wall = (time.perf_counter() - t0) * 1000.0
    ok = sum(1 for d in dsts_all if d.is_file() and d.stat().st_size > 0)
    return {"wall_ms": round(wall, 1), "ok": ok, "calls": k,
            "convert_ms": round(sum(convs), 1),
            "workers": k}


def bench_batch(work: Path, counts: tuple[int, ...], entities: int,
                workers: tuple[int, ...], repeat: int) -> list[dict]:
    print()
    print("=" * 78)
    print(f"2. 批量摊薄曲线（每文件 {entities:,} 实体；中位耗时）")
    print("=" * 78)
    fixture = ensure_fixture(work, entities)
    out_root = work / "batch_out"
    rows: list[dict] = []
    for count in counts:
        srcs = _batch_inputs(work, count, fixture)
        modes: dict[str, list[dict]] = {}
        plan: list[tuple[str, callable]] = [
            ("separate", lambda s, d: _run_separate(s, d)),
            ("directory", lambda s, d: _run_directory(s, d)),
        ]
        for w in workers:
            plan.append((f"pool{w}", lambda s, d, w=w: _run_pool(s, d, w)))
        for name, fn in plan:
            runs = []
            for _ in range(repeat):
                out = out_root / f"n{count}" / name
                runs.append(fn(srcs, out))
            med_wall = statistics.median(r["wall_ms"] for r in runs)
            rec = {
                "name": name,
                "median_ms": round(med_wall, 1),
                "ms_per_file": round(med_wall / count, 1),
                "files_per_s": round(count / (med_wall / 1000.0), 2),
                "oda_calls": runs[0]["calls"],
                "ok": all(r["ok"] == count for r in runs),
                "runs": runs,
            }
            modes[name] = [rec]
            print(f"  files={count:>3}  {name:<10} {med_wall:9.0f}ms  "
                  f"{rec['ms_per_file']:7.1f}ms/文件  {rec['files_per_s']:7.1f} 文件/s  "
                  f"oda×{runs[0]['calls']}  ok={rec['ok']}", flush=True)
        rows.append({"files": count, "entities_per_file": entities,
                     "modes": {k: v[0] for k, v in modes.items()}})
        for name in [p[0] for p in plan]:
            shutil.rmtree(out_root / f"n{count}" / name, ignore_errors=True)
    return rows


# ══════════════════════════════════════════════════════════════════
# 报告
# ══════════════════════════════════════════════════════════════════

def to_markdown(report: dict) -> str:
    lines: list[str] = []
    oda = report["oda"]
    lines.append("### 环境")
    lines.append("")
    lines.append(f"- ODA File Converter: `{oda['exe']}`（目标版本 {oda['version']}）")
    lines.append(f"- Python {report['machine']['python']} / "
                 f"{report['machine']['platform']} / "
                 f"CPU×{report['machine']['cpu_count']}")
    lines.append("")
    if report.get("matrix"):
        lines.append("### 单文件规模曲线（DXF→DWG）")
        lines.append("")
        lines.append("| 实体数 | 源文件 | 冷启动总耗时 | 冷启动 ODA | 热态中位总耗时 | 热态 ODA | 产物 |")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|")
        for r in report["matrix"]:
            lines.append(
                f"| {r['entities']:,} | {r['src_bytes'] / 1e6:.2f} MB | "
                f"{r['cold_ms']:.0f} ms | {r['cold_convert_ms']:.0f} ms | "
                f"{r['warm_median_ms']:.0f} ms | {r['warm_convert_ms']:.0f} ms | "
                f"{r['out_bytes'] / 1e6:.2f} MB |")
        lines.append("")
    if report.get("batch"):
        lines.append("### 批量摊薄曲线（每文件 "
                     f"{report['batch'][0]['entities_per_file']:,} 实体）")
        lines.append("")
        lines.append("| 文件数 | 方式 | ODA 调用次数 | 总耗时 | 每文件 | 吞吐 | 全部成功 |")
        lines.append("|---:|---|---:|---:|---:|---:|---|")
        for row in report["batch"]:
            for name, m in row["modes"].items():
                lines.append(
                    f"| {row['files']} | {name} | {m['oda_calls']} | "
                    f"{m['median_ms']:.0f} ms | {m['ms_per_file']:.1f} ms | "
                    f"{m['files_per_s']:.1f} 文件/s | {'是' if m['ok'] else '否'} |")
        lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DWG 生成基准（Phase 0）")
    ap.add_argument("--mode", choices=("matrix", "batch", "all"), default="all")
    ap.add_argument("--sizes", default=",".join(map(str, DEFAULT_SIZES)),
                    help="单文件规模曲线的实体数（逗号分隔）")
    ap.add_argument("--repeat", type=int, default=3,
                    help="单文件每个规模的重复次数（第 1 次算冷态）")
    ap.add_argument("--batch-counts", default=",".join(map(str, DEFAULT_BATCH_COUNTS)))
    ap.add_argument("--batch-entities", type=int, default=1000)
    ap.add_argument("--workers", default=",".join(map(str, DEFAULT_WORKERS)))
    ap.add_argument("--batch-repeat", type=int, default=2)
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--json", default=None, help="把完整结果写成 JSON")
    ap.add_argument("--md", default=None, help="把 Markdown 表格写成文件")
    args = ap.parse_args(argv)

    if not available():
        print("未找到 ODA File Converter，无法运行 DWG 基准。")
        return 2
    work = Path(args.workdir) if args.workdir else (
        Path(tempfile.gettempdir()) / "cadeasy_bench_dwg")
    work.mkdir(parents=True, exist_ok=True)

    exe = find_converter()
    report: dict = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "oda": {"exe": str(exe), "version": normalize_version(None)},
        "machine": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
        },
        "matrix": [],
        "batch": [],
    }
    print(f"ODA: {exe}")
    print(f"workdir: {work}")

    if args.mode in ("matrix", "all"):
        sizes = tuple(int(x) for x in args.sizes.split(",") if x.strip())
        fixtures = {n: ensure_fixture(work, n) for n in sizes}
        report["matrix"] = bench_matrix(fixtures, work / "matrix_out",
                                        max(1, args.repeat))

    if args.mode in ("batch", "all"):
        # 先预热一次 ODA（冷启动不计入批量曲线，否则 N=1 的 first run 被放大）
        warm_out = work / "warmup.dwg"
        dxf_to_dwg(ensure_fixture(work, 0), warm_out)
        warm_out.unlink(missing_ok=True)
        counts = tuple(int(x) for x in args.batch_counts.split(",") if x.strip())
        workers = tuple(int(x) for x in args.workers.split(",") if x.strip())
        report["batch"] = bench_batch(work, counts, args.batch_entities,
                                      workers, max(1, args.batch_repeat))

    md = to_markdown(report)
    print()
    print(md)
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON → {args.json}")
    if args.md:
        Path(args.md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.md).write_text(md, encoding="utf-8")
        print(f"Markdown → {args.md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
