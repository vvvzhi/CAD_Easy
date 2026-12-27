"""全量回归：逐个跑 tests/test_*.py，汇总通过情况。

用法：
    python _regress.py            # 全部
    python _regress.py text dim   # 只跑名字匹配的子集
"""
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TESTS = ROOT / "tests"

#: 顺序按「基础 → 派生 → GUI」排，早期失败时更容易读输出
ORDER = [
    "test_aabb", "test_geometry", "test_fast_dxf", "test_fast_render",
    "test_save_fast", "test_e2e_open", "test_m0_smoke",
    "test_command", "test_text", "test_snap", "test_dimension",
    "test_edit_commands",
    "test_command_dispatch", "test_command_dispatch_gui", "test_props",
    "test_font_styles", "test_hatch_create", "test_hatch_pattern",
    "test_delete_save", "test_save_consistency", "test_golden_save",
    "test_new_document",
    "test_close_guard", "test_io_lock_ui", "test_spatial_sync",
    "test_composite_edit", "test_xform_ui", "test_insert",
    "test_raster_zoom", "test_async_io", "test_export", "test_p3_bench",
    "test_layers", "test_coverage_audit",
    "test_dwg_roundtrip", "test_gen_backend", "test_gen_cow_cache",
    "test_gen_versions", "test_command_gui", "test_gui_canvas",
    "test_gui_fast", "test_snap_gui", "test_insert_ui",
    "test_export_ui", "test_panels_ui", "test_m4_hardening",
    "test_packaging", "test_packaged_exe",
]

ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")


def main(argv) -> int:
    picked = [n for n in ORDER
              if not argv or any(a.lower() in n.lower() for a in argv)]
    if not picked:
        print(f"没有匹配的测试：{argv}")
        return 2

    rows = []
    t_all = time.perf_counter()
    for name in picked:
        path = TESTS / f"{name}.py"
        if not path.exists():
            rows.append((name, "MISSING", 0.0, ""))
            print(f"  [MISS] {name}")
            continue
        t0 = time.perf_counter()
        r = subprocess.run([sys.executable, str(path)], cwd=str(ROOT),
                           env=ENV, capture_output=True)
        dt = time.perf_counter() - t0
        out = r.stdout.decode("utf-8", "replace")
        err = r.stderr.decode("utf-8", "replace")
        # 从输出里捞最后一行结论（各测试都打印 "通过 N/M" 或 "全部通过"）
        tail = ""
        for ln in reversed(out.strip().splitlines()):
            s = ln.strip()
            if "通过" in s or "全部" in s:
                tail = s
                break
        status = "OK" if r.returncode == 0 else f"FAIL({r.returncode})"
        rows.append((name, status, dt, tail))
        mark = "OK  " if r.returncode == 0 else "FAIL"
        print(f"  [{mark}] {name:<22} {dt:6.1f}s  {tail}")
        if r.returncode != 0:
            # 打印失败细节，省得再单独跑一次
            for ln in (out + err).strip().splitlines():
                if "FAIL" in ln or "Error" in ln or "错误" in ln:
                    print(f"        {ln}")

    total = time.perf_counter() - t_all
    ok = sum(1 for r in rows if r[1] == "OK")
    print()
    print("=" * 78)
    print(f"通过 {ok}/{len(rows)} 个测试文件，总耗时 {total:.1f}s")
    print("=" * 78)
    bad = [r for r in rows if r[1] != "OK"]
    if bad:
        for name, st, _dt, _tail in bad:
            print(f"  - {name}  {st}")
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
