"""Phase 1 验收：Scene IR + DwgBackend + 批量编排 + 无头 CLI。

判据：
    1. 无头链路不导入 PySide6（`import app.gen` 纯 Python）
    2. Scene.from_dxf：干净场景写出 = 原子拷贝，字节一致
    3. Scene.from_document：编辑后的快照写出的 DXF 与 doc.save 逐字节一致，
       且不触发 ensure_ezdxf
    4. ConverterBackend.write：DXF→DWG 成功、往返一致、中文无损、统计完整
    5. write_many：一批 N 个文件只起 1 次 ODA；全部产物可打开且一致；
       批量墙钟 < 逐个调用墙钟
    6. 脏场景经后端生成 DWG：移动/新增的改动真的落进 DWG
    7. 失败原子性：批内有一个坏文件 → 抛错、已有目标文件不被覆盖、好文件不落半成品
    8. 编排器：按版本分批、目标冲突报错、批内失败隔离、按输入顺序返回、
       预取消令牌立即取消且不产出文件、多 worker 并发全部成功
    9. CLI（python -m app.gen）：批量生成、--skip-existing、--json 报告、
       文件名冲突/非 DXF 输入报错退出码 2
   10. Document.save(DWG) 走同一后端，状态闭环（不触发 ezdxf）且往返一致

无 ODA 时与 test_dwg_roundtrip 一致：整体跳过（不判失败）。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

results = []
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


def make_dxf(path: Path, n: int = 24) -> Path:
    """生成含中文 TEXT/MTEXT 与 bulge 多段线的小样例。"""
    import ezdxf

    doc = ezdxf.new("R2018", setup=True)
    doc.layers.add("轮廓", color=1)
    m = doc.modelspace()
    for i in range(n):
        x = (i % 6) * 100.0
        y = (i // 6) * 100.0
        k = i % 4
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40), dxfattribs={"layer": "轮廓"})
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15)
        elif k == 2:
            m.add_arc((x + 20, y + 20), 14, 20, 250)
        else:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb")
    m.add_text("中文测试 ABC", dxfattribs={"height": 12}).set_placement((5, 900))
    m.add_mtext("多行中文\\P第二行", dxfattribs={"char_height": 8}).set_location(
        (5, 980))
    doc.saveas(str(path), encoding="utf-8")
    return path


def entity_count(path: Path) -> int:
    from app.kernel.document import Document

    d = Document.open_fast(path)
    try:
        return len(d.fast)
    finally:
        d.close()


def has_text(path: Path, needle: str) -> bool:
    from app.kernel.document import Document

    d = Document.open_fast(path)
    try:
        F = d.fast
        for r in range(len(F)):
            typ = bytes(F.types[r]).decode("ascii", "replace").strip("\0 ")
            if typ in ("TEXT", "MTEXT") and F.text is not None:
                raw = F.text[r]
                s = (bytes(raw).decode("utf-8", "replace")
                     if isinstance(raw, (bytes, bytearray)) else str(raw))
                if needle in s:
                    return True
        return False
    finally:
        d.close()


def main() -> int:
    print("=" * 76)
    print("1. 环境与无 Qt 依赖")
    print("=" * 76)
    r = subprocess.run(
        [sys.executable, "-c",
         "import sys, app.gen; "
         "print('QT' if 'PySide6' in sys.modules else 'PURE')"],
        cwd=str(ROOT), env=ENV, capture_output=True, text=True)
    pure = r.stdout.strip() == "PURE"
    check("import app.gen 不导入 PySide6", pure, r.stdout.strip() or r.stderr[:200])

    from app.io.dwg import available
    from app.io.cancel import CancelToken, Cancelled
    from app.kernel.document import Document
    from app.gen import (BackendCapabilities, ConverterBackend, DwgBackend,
                         GenJob, GenerationOrchestrator, Scene)

    if not available():
        print("  未安装 ODA File Converter，跳过 Phase 1 生成链路验收。")
        print("  全部通过（跳过）")
        return 0

    work = Path(tempfile.mkdtemp(prefix="cadeasy_test_gen_"))
    try:
        src = make_dxf(work / "src.dxf")
        n_src = entity_count(src)

        print()
        print("=" * 76)
        print("2. Scene.from_dxf（干净场景）")
        print("=" * 76)
        sc = Scene.from_dxf(src)
        check("from_dxf 是干净场景", sc.is_clean)
        out_copy = work / "copy" / "scene.dxf"
        layout: dict = {"stale": 1}
        sc.write_dxf(out_copy, out_layout=layout)
        check("write_dxf 产出与源逐字节相同", out_copy.read_bytes() == src.read_bytes())
        check("干净场景不伪造布局（out_layout 清空）", layout == {})
        fp1 = sc.fingerprint()
        check("fingerprint 稳定且为 16 位 hex",
              len(fp1) == 16 and fp1 == Scene.from_dxf(src).fingerprint(), fp1)
        try:
            Scene.from_dxf(work / "nope.dxf")
            missing_ok = False
        except FileNotFoundError:
            missing_ok = True
        check("不存在的 DXF 抛 FileNotFoundError", missing_ok)

        print()
        print("=" * 76)
        print("3. Scene.from_document（编辑快照）与 doc.save 逐字节一致")
        print("=" * 76)
        from app.command.editor import Editor
        from app.command.modify import MoveCommand

        doc = Document.open_fast(src)
        F = doc.fast
        line_rows = [r for r in range(len(F))
                     if bytes(F.types[r]).decode("ascii", "replace").strip("\0 ")
                     == "LINE"]
        h_move = doc.registry.handle_of(line_rows[0])
        h_del = doc.registry.handle_of(line_rows[1])
        ed = Editor(doc)
        ed.run(MoveCommand([h_move], 111.0, 7.0))
        ed.delete([h_del])
        ed.draw_circle((5000.0, 5000.0), 100.0)
        ed.draw_line((1.0, 2.0), (3.0, 4.0))
        scene = doc.scene_snapshot()
        check("编辑后的文档给出非空快照", scene is not None)
        check("快照不是干净场景", not scene.is_clean)
        check("快照含 append 字节与 append_parts",
              bool(scene.plan and scene.plan.append) and bool(scene.append_parts))
        out_scene = work / "scene_snap.dxf"
        out_doc = work / "doc_save.dxf"
        layout = {}
        scene.write_dxf(out_scene, out_layout=layout)
        doc.save(out_doc)
        check("快照写出 == doc.save 逐字节一致",
              out_scene.read_bytes() == out_doc.read_bytes())
        check("快照写出给出布局", bool(layout.get("keep") is not None))
        check("doc.save 未触发 ezdxf", not doc.has_ezdxf)
        check("快照后重开实体数 = 原 - 1 + 2",
              entity_count(out_scene) == n_src - 1 + 2,
              f"{entity_count(out_scene)} vs {n_src + 1}")
        doc.close()

        print()
        print("=" * 76)
        print("4. ConverterBackend：协议、能力声明、单文件 DXF→DWG")
        print("=" * 76)
        backend = ConverterBackend()
        check("满足 DwgBackend 协议", isinstance(backend, DwgBackend))
        check("能力声明：batch=True / incremental=False",
              backend.capabilities.batch and not backend.capabilities.incremental)
        check("能力声明列出 R2018", "ACAD2018" in backend.capabilities.dwg_versions)
        out_dwg = work / "out" / "src.dwg"
        res = backend.write(Scene.from_dxf(src), out_dwg)
        check("DWG 已产出且非空",
              out_dwg.is_file() and out_dwg.stat().st_size > 0,
              f"{out_dwg.stat().st_size if out_dwg.exists() else 0} B")
        check("结果：1 个文件 / 1 次 ODA / 字节数一致",
              res.files == 1 and res.oda_calls == 1 and res.path == out_dwg
              and res.output_bytes == out_dwg.stat().st_size
              and res.input_bytes == src.stat().st_size)
        check("统计含 prepare/convert/finalize/total",
              all(k in res.stats for k in
                  ("prepare_ms", "convert_ms", "finalize_ms", "total_ms")),
              f"conv={res.stats.get('convert_ms'):.0f}ms total={res.elapsed_ms:.0f}ms")
        check("往返实体数一致", entity_count(out_dwg) == n_src,
              f"{entity_count(out_dwg)} vs {n_src}")
        check("往返中文 TEXT 无损", has_text(out_dwg, "中文测试 ABC"))
        check("往返中文 MTEXT 无损", has_text(out_dwg, "多行中文"))

        print()
        print("=" * 76)
        print("5. write_many：一批只起 1 次 ODA，批量快于逐个")
        print("=" * 76)
        N = 4
        srcs = [make_dxf(work / f"b{i}.dxf", n=24 + i * 4) for i in range(N)]
        counts = [entity_count(p) for p in srcs]
        dsts = [work / "many" / f"b{i}.dwg" for i in range(N)]
        t0 = time.perf_counter()
        bres = backend.write_many([Scene.from_dxf(p) for p in srcs], dsts)
        batch_ms = (time.perf_counter() - t0) * 1000.0
        check("批量结果文件数 = 4、ODA 调用 = 1",
              bres.files == N and bres.oda_calls == 1 and bres.paths == dsts)
        check("批量产物全部存在且非空",
              all(d.is_file() and d.stat().st_size > 0 for d in dsts))
        check("批量产物实体数逐一一致",
              [entity_count(d) for d in dsts] == counts,
              str([entity_count(d) for d in dsts]))
        sep_dsts = [work / "sep" / f"b{i}.dwg" for i in range(N)]
        t0 = time.perf_counter()
        for p, d in zip(srcs, sep_dsts):
            backend.write(Scene.from_dxf(p), d)
        sep_ms = (time.perf_counter() - t0) * 1000.0
        check("批量墙钟 < 逐个调用", batch_ms < sep_ms,
              f"batch={batch_ms:.0f}ms  separate={sep_ms:.0f}ms  "
              f"({sep_ms / batch_ms:.1f}×)")
        check("批量输出字节 = 逐个输出字节之和",
              bres.output_bytes == sum(d.stat().st_size for d in sep_dsts))
        # write_many 空输入
        empty = backend.write_many([], [])
        check("空批量返回空结果且不报错", empty.files == 0 and empty.paths == [])

        print()
        print("=" * 76)
        print("6. 脏场景经后端生成 DWG（改动落进 DWG）")
        print("=" * 76)
        doc = Document.open_fast(src)
        F = doc.fast
        lr = [r for r in range(len(F))
              if bytes(F.types[r]).decode("ascii", "replace").strip("\0 ")
              == "LINE"]
        h0 = doc.registry.handle_of(lr[0])
        x_before = float(F.p0x[lr[0]])
        ed = Editor(doc)
        ed.run(MoveCommand([h0], 111.0, 0.0))
        ed.draw_circle((6000.0, 6000.0), 77.0)
        snap = doc.scene_snapshot()
        out_dirty = work / "dirty.dwg"
        dres = backend.write(snap, out_dirty)
        check("脏场景已生成 DWG", out_dirty.is_file() and dres.output_bytes > 0)
        check("脏场景生成未触发 ezdxf", not doc.has_ezdxf)
        dd = Document.open_fast(out_dirty)
        Fd = dd.fast
        r0 = dd.registry.row_of(h0)
        moved = r0 >= 0 and abs(float(Fd.p0x[r0]) - (x_before + 111.0)) < 1e-6
        check("移动到的新坐标在 DWG 里", moved,
              f"row={r0} x={float(Fd.p0x[r0]) if r0 >= 0 else None}")
        new_circ = sum(1 for r in range(len(Fd))
                       if abs(float(Fd.p0x[r]) - 6000.0) < 1e-6
                       and abs(float(Fd.radius[r]) - 77.0) < 1e-6)
        check("新增的圆在 DWG 里", new_circ == 1)
        check("DWG 实体数 = 原 + 1", len(Fd) == n_src + 1,
              f"{len(Fd)} vs {n_src + 1}")
        dd.close()
        doc.close()

        print()
        print("=" * 76)
        print("7. 失败原子性：坏文件不能覆盖已有目标、不拖出半成品")
        print("=" * 76)
        good = make_dxf(work / "good.dxf", n=8)
        bad = work / "bad.dxf"
        bad.write_bytes(b"this is not a valid dxf file\r\n" * 10)
        keep = work / "atomic" / "keep.dwg"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_bytes(b"ORIGINAL-CONTENT")
        fresh = work / "atomic" / "fresh.dwg"
        raised = False
        try:
            backend.write_many([Scene.from_dxf(good), Scene.from_dxf(bad)],
                               [keep, fresh])
        except Exception as exc:                    # noqa: BLE001
            raised = True
            err_text = f"{type(exc).__name__}: {exc}"
        check("含坏文件的批次抛错", raised, err_text if raised else "没有抛错")
        check("已有目标文件未被覆盖", keep.read_bytes() == b"ORIGINAL-CONTENT")
        check("好文件目标也没有半成品", not fresh.exists())

        print()
        print("=" * 76)
        print("8. GenerationOrchestrator：分批、隔离、取消、并发")
        print("=" * 76)
        orch = GenerationOrchestrator(backend, workers=1, batch_size=2)
        # 8a 按版本分组 + 按 batch_size 切块
        fake_jobs = [GenJob(scene=Scene.from_dxf(src), dst=work / f"p{i}.dwg",
                            version=v)
                     for i, v in enumerate(["R2018", "R2013", "R2018", "R2018",
                                            "R2013", "R2018"])]
        batches = orch.plan_batches(fake_jobs)
        check("按版本分组后按 batch_size 切块",
              batches == [[0, 2], [3, 5], [1, 4]], str(batches))
        nb = GenerationOrchestrator(backend, workers=1, batch_size=4)
        nb.backend = type("NoBatch", (), {
            "capabilities": BackendCapabilities(name="x", batch=False),
            "write_many": backend.write_many, "write": backend.write, "name": "x",
        })()
        check("batch=False 的后端每块只有一个任务",
              nb.plan_batches(fake_jobs) == [[0], [1], [2], [3], [4], [5]])
        # 8b 目标冲突
        dup_jobs = [GenJob(scene=Scene.from_dxf(src), dst=work / "dup.dwg"),
                    GenJob(scene=Scene.from_dxf(src), dst=work / "DUP.dwg")]
        dup_raised = False
        try:
            GenerationOrchestrator(backend).run(dup_jobs)
        except ValueError:
            dup_raised = True
        check("目标冲突（大小写不敏感）直接报 ValueError", dup_raised)
        # 8c 失败隔离：好 + 坏 + 好 同一批，各自有结局
        g1 = make_dxf(work / "iso_g1.dxf", n=4)
        g2 = make_dxf(work / "iso_g2.dxf", n=6)
        iso_jobs = [
            GenJob(scene=Scene.from_dxf(g1), dst=work / "iso" / "g1.dwg"),
            GenJob(scene=Scene.from_dxf(bad), dst=work / "iso" / "bad.dwg"),
            GenJob(scene=Scene.from_dxf(g2), dst=work / "iso" / "g2.dwg"),
        ]
        prog_log = []
        iso = GenerationOrchestrator(backend, workers=1, batch_size=8)
        outcomes = iso.run(iso_jobs, progress=lambda f, m: prog_log.append((f, m)))
        check("按输入顺序返回 3 个结局", len(outcomes) == 3
              and [o.job.label for o in outcomes]
              == ["g1.dwg", "bad.dwg", "g2.dwg"])
        check("隔离结果：好-坏-好", [o.ok for o in outcomes] == [True, False, True],
              str([o.ok for o in outcomes]))
        check("好文件产出、坏文件无目标",
              (work / "iso" / "g1.dwg").is_file()
              and (work / "iso" / "g2.dwg").is_file()
              and not (work / "iso" / "bad.dwg").exists())
        check("坏文件带错误信息", bool(outcomes[1].error),
              (outcomes[1].error or "")[:80])
        check("好文件记录产出字节数与分摊耗时",
              outcomes[0].output_bytes > 0 and outcomes[0].elapsed_ms > 0)
        check("进度回调以 1.0 结束",
              bool(prog_log) and abs(prog_log[-1][0] - 1.0) < 1e-9,
              str(prog_log[-1]) if prog_log else "无")
        # 8d 预取消：立即 Cancelled，不产出任何目标
        pre_jobs = [GenJob(scene=Scene.from_dxf(g1),
                           dst=work / "pre" / f"p{i}.dwg") for i in range(3)]
        tok = CancelToken()
        tok.cancel()
        cancelled_ok = False
        try:
            GenerationOrchestrator(backend, batch_size=8).run(pre_jobs, cancel=tok)
        except Cancelled:
            cancelled_ok = True
        check("预取消令牌立即抛 Cancelled", cancelled_ok)
        check("取消后不产出任何目标文件",
              not any((work / "pre" / f"p{i}.dwg").exists() for i in range(3)))
        # 8e 多 worker 并发：6 个文件 / 2 worker / 每批 2 个
        mw_srcs = [make_dxf(work / f"mw{i}.dxf", n=4 + i) for i in range(6)]
        mw_jobs = [GenJob(scene=Scene.from_dxf(p), dst=work / "mw" / f"mw{i}.dwg")
                   for i, p in enumerate(mw_srcs)]
        mw = GenerationOrchestrator(backend, workers=2, batch_size=2)
        mw_out = mw.run(mw_jobs)
        check("多 worker 全部成功且顺序保持",
              len(mw_out) == 6 and all(o.ok for o in mw_out)
              and [o.job.dst for o in mw_out] == [j.dst for j in mw_jobs],
              str([o.error for o in mw_out if not o.ok]))
        check("多 worker 产物实体数一致",
              [entity_count(o.job.dst) for o in mw_out]
              == [entity_count(p) for p in mw_srcs])

        print()
        print("=" * 76)
        print("9. CLI：python -m app.gen")
        print("=" * 76)
        cli_in = work / "cli_in"
        (cli_in / "sub").mkdir(parents=True, exist_ok=True)
        for i in range(3):
            shutil.copyfile(src, cli_in / f"c{i}.dxf")
        shutil.copyfile(src, cli_in / "sub" / "c9.dxf")
        cli_out = work / "cli_out"
        rep = work / "cli_report.json"

        def run_cli(*args):
            return subprocess.run(
                [sys.executable, "-m", "app.gen", *args],
                cwd=str(ROOT), env=ENV, capture_output=True, text=True,
                encoding="utf-8", errors="replace")

        t0 = time.perf_counter()
        rr = run_cli(str(cli_in), "-o", str(cli_out), "--quiet",
                     "--batch-size", "4", "--json", str(rep))
        cli_ms = (time.perf_counter() - t0) * 1000.0
        check("CLI 退出码 0", rr.returncode == 0,
              (rr.stdout + rr.stderr).strip()[-200:])
        check("CLI 产出 3 个 DWG（非递归）",
              sorted(p.name for p in cli_out.glob("*.dwg"))
              == ["c0.dwg", "c1.dwg", "c2.dwg"])
        check("CLI 可读回且实体数一致",
              all(entity_count(cli_out / f"c{i}.dwg") == n_src for i in range(3)))
        report = json.loads(rep.read_text(encoding="utf-8")) if rep.is_file() else {}
        check("JSON 报告字段完整（ok=3 / failed=0 / backend / elapsed）",
              report.get("ok") == 3 and report.get("failed") == 0
              and report.get("backend") == "oda-file-converter"
              and report.get("elapsed_ms", 0) > 0 and len(report.get("results", [])) == 3,
              f"总耗时 {cli_ms:.0f}ms")
        # 递归 + --skip-existing
        rr2 = run_cli(str(cli_in), "-o", str(cli_out), "-r", "--quiet",
                      "--skip-existing", "--json", str(rep))
        rep2 = json.loads(rep.read_text(encoding="utf-8")) if rep.is_file() else {}
        check("--skip-existing 跳过已有 3 个、只生成新增的 sub/c9",
              rr2.returncode == 0 and rep2.get("ok") == 1
              and len(rep2.get("skipped", [])) == 3
              and (cli_out / "c9.dwg").is_file(),
              (rr2.stdout + rr2.stderr).strip()[-160:])
        # 同名冲突（不同目录同 stem）
        d1 = work / "conf_a"; d2 = work / "conf_b"
        d1.mkdir(); d2.mkdir()
        shutil.copyfile(src, d1 / "same.dxf")
        shutil.copyfile(src, d2 / "same.dxf")
        rr3 = run_cli(str(d1), str(d2), "-o", str(work / "conf_out"))
        check("同名 DXF 输出冲突 → 退出码 2 且提示",
              rr3.returncode == 2 and "冲突" in (rr3.stderr + rr3.stdout),
              (rr3.stderr + rr3.stdout).strip()[-120:])
        # 非 DXF 输入
        bw = work / "not_dxf.dwg"; bw.write_bytes(b"x")
        rr4 = run_cli(str(bw), "-o", str(work / "conf_out"))
        check("非 DXF 输入 → 退出码 2", rr4.returncode == 2,
              (rr4.stderr + rr4.stdout).strip()[-120:])

        print()
        print("=" * 76)
        print("10. Document.save(DWG) 走后端且状态闭环")
        print("=" * 76)
        doc = Document.open_fast(src)
        F = doc.fast
        lr = [r for r in range(len(F))
              if bytes(F.types[r]).decode("ascii", "replace").strip("\0 ")
              == "LINE"]
        h0 = doc.registry.handle_of(lr[0])
        x_before = float(F.p0x[lr[0]])
        Editor(doc).run(MoveCommand([h0], 222.0, 0.0))
        out_save = work / "doc_save.dwg"
        doc.save(out_save)
        check("doc.save(DWG) 未触发 ezdxf", not doc.has_ezdxf)
        d2 = Document.open_fast(out_save)
        r2 = d2.registry.row_of(h0)
        check("doc.save(DWG) 往返坐标改动保留",
              r2 >= 0 and abs(float(d2.fast.p0x[r2]) - (x_before + 222.0)) < 1e-6)
        check("doc.save(DWG) 往返中文保留", has_text(out_save, "中文测试 ABC"))
        # 再改一次再保存（验证保存后重绑的源是转换前的中间 DXF）
        h1 = d2.registry.handle_of([r for r in range(len(d2.fast))
                                    if bytes(d2.fast.types[r]).decode(
                                        "ascii", "replace").strip("\0 ") == "LINE"
                                    and r != r2][0])
        Editor(d2).run(MoveCommand([h1], 0.0, 333.0))
        out_save2 = work / "doc_save2.dwg"
        d2.save(out_save2)
        check("二次保存(DWG) 未触发 ezdxf", not d2.has_ezdxf)
        d3 = Document.open_fast(out_save2)
        check("二次保存(DWG) 实体数不变", len(d3.fast) == n_src,
              f"{len(d3.fast)} vs {n_src}")
        # 文档打开 DWG 再保存 DWG（open_fast 的 DWG 源路径）
        d4 = Document.open_fast(out_save2)
        out_save3 = work / "doc_save3.dwg"
        d4.save(out_save3)
        check("DWG 打开再另存 DWG 未触发 ezdxf", not d4.has_ezdxf)
        d5 = Document.open_fast(out_save3)
        check("DWG 再另存实体数不变", len(d5.fast) == n_src,
              f"{len(d5.fast)} vs {n_src}")
        for d in (d2, d3, d4, d5):
            d.close()
        doc.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print()
    print("=" * 76)
    ok = all(r[1] for r in results)
    n_ok = sum(1 for r in results if r[1])
    print(f"  通过 {n_ok}/{len(results)}"
          + ("" if ok else f"  失败项：{[r[0] for r in results if not r[1]]}"))
    print()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
