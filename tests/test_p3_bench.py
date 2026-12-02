"""P3 验收：500k 实体、可见 150k 的平移/缩放帧率。

═══ P3 与 P2 的区别，以及它为什么难 ═══

P2 是 200k 实体、可见 50k，实测 522–549 fps —— 余量充足，因为瓦片光栅
缓存命中时一帧只是几十次 `drawImage`。

P3 把它放大到 2.5 倍实体、3 倍可见数，目标却只要 30 fps。看起来更宽松，
实际更紧，原因是**可见数**才是成本的真正来源：

    平移命中缓存   每帧成本 ≈ 瓦片块数 × blit(20µs) + 探针开销
    缩放未命中     每帧成本 ≈ 预算内重光栅块数 × 1.2ms

500k 图纸的包围盒更大，同一视口内的瓦片数不变，但**每块瓦片里的实体数**
随密度上升而上升。直接后果是：

    - 冷启动光栅时间 × 2.5，会超出 FRAME_BUDGET_MS=100 的兜底
    - 分片重算（P6 的路径）成本 × 2.5
    - 亚像素降级点数 × 2.5（缩小时每个实体一个点）

本文件只**测量并记录**，P3 不达标不算失败 —— M4 的结论要据此决定是否
切 OpenGL。判据是「有数字、可复现」，而不是「必须 30fps」。

═══ 为什么单独生成 500k 文件而不是复用 200k ═══
复用的话「可见 150k」没法控制：200k 全可见也只有 200k。这里按与
`test_e2e_open` 相同的排布生成 500k，缩放系数按包围盒算出「可见
≈150k」的相机位置，保证测量口径可复现。
"""
import gc
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app import config
from app.kernel.document import Document
from app.render.camera import Camera
from app.render.pipeline import RenderPipeline

OUT = Path(__file__).resolve().parent / "_out_500k.dxf"
VW, VH = 1600, 900
N_ENT = 500_000
#: 目标可见实体数。规格 P3 的口径是「可见 150k」。
TARGET_VISIBLE = 150_000

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def report(name, ok, detail=""):
    """只记录、不参与成败（性能测量项）。"""
    results.append((name, None, detail))
    mark = "--  " if ok is None else ("OK  " if ok else "FAIL")
    print(f"  [{mark}] {name}" + (f"  {detail}" if detail else ""))


def gen_500k() -> Path:
    """生成 500k 实体图纸（与 test_e2e_open 同一排布，只是更多）。"""
    if OUT.exists():
        return OUT
    print(f"  生成 {N_ENT:,} 实体…")
    doc = Document.new()
    m = doc.modelspace()
    for i in range(N_ENT):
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
    doc.rebuild_index()
    from app.io.dxf_codec import save_document

    save_document(doc.doc, OUT)
    doc.close()
    return OUT


def working_set_mb() -> float:
    """进程 Working Set（MB）。Windows 用 psapi，其它平台读 VmRSS。"""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD),
                            ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t),
                            ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t)]

            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            # ═══ 必须声明 argtypes/restype ═══
            # `GetCurrentProcess()` 返回的是伪句柄 (HANDLE)-1，即
            # 0xFFFFFFFFFFFFFFFF。不声明 restype 时 ctypes 按 C int 处理，
            # 把它当成 -1；再传给未声明 argtypes 的 `GetProcessMemoryInfo`
            # 就以 -1 → 无符号 64 位溢出，抛
            # `OverflowError: int too long to convert` —— 被外层
            # `except Exception` 吞掉，函数返回 0.0，于是 P8 那一行
            # 永远打印 "0 MB"，看起来像测量没做，实际是隐式截断。
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            h = k32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
                return pmc.WorkingSetSize / (1024 * 1024)
        else:
            with open("/proc/self/status", encoding="ascii") as f:
                for ln in f:
                    if ln.startswith("VmRSS:"):
                        return int(ln.split()[1]) / 1024.0
    except Exception:
        pass
    return 0.0


def main() -> int:
    print("=" * 76)
    print(f"P3：{N_ENT:,} 实体、可见 ≈{TARGET_VISIBLE:,}")
    print("=" * 76)

    p = gen_500k()
    print(f"  {p.name}  {p.stat().st_size / 1e6:.1f} MB")
    gc.collect()
    mem0 = working_set_mb()

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("1. 打开（P1 的 500k 变体，仅记录）")
    print("=" * 76)
    t0 = time.perf_counter()
    doc = Document.open_fast(p)
    open_ms = (time.perf_counter() - t0) * 1000
    n = len(doc.registry)
    print(f"  open_fast                {open_ms:8.0f} ms   实体 {n:,}")

    pipe = RenderPipeline()
    t0 = time.perf_counter()
    pipe.ensure_built(doc)
    tile_ms = (time.perf_counter() - t0) * 1000
    print(f"  瓦片构建                 {tile_ms:8.0f} ms   "
          f"{len(pipe.grid)} 瓦片 / {sum(t.chunk_n for t in pipe.grid.tiles.values())} 片")
    check("实体数 = 500,000", n == N_ENT, f"{n:,}")
    report("打开总计（仅记录）", None, f"{open_ms + tile_ms:.0f} ms")

    mem1 = working_set_mb()
    print(f"  常驻内存（瓦片后）        {mem1:8.0f} MB")
    report("P8 500k 常驻（仅记录）", None, f"{mem1:.0f} MB")

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print(f"2. 定位到可见 ≈{TARGET_VISIBLE:,} 的视图")
    print("=" * 76)
    xmin, ymin, xmax, ymax = doc.bounds()

    # ═══ 用 AABB 直接数可见实体，不要靠瓦片 ═══
    # `render()` 报的 `visible_entities` 是「相交瓦片里**全部**实体」之和，
    # 粒度是整块瓦片（本例每块约 6250 个）。拿它来对「可见 ≈150k」的判据，
    # 实测 150k 目标的视图会报 400k —— 差的是瓦片边界，不是几何。
    # 这里用 registry 的 AABB 数组做向量化相交测试，得到**精确**可见数，
    # 再二分搜索出「可见 ≈ 目标」的缩放。
    boxes = np.asarray(doc.registry.aabb)
    bx0, by0, bx1, by1 = (boxes[:, 0], boxes[:, 1],
                         boxes[:, 2], boxes[:, 3])

    def count_visible(cx: float, cy: float, scale: float) -> int:
        hw = VW * 0.5 / scale
        hh = VH * 0.5 / scale
        rx0, ry0, rx1, ry1 = cx - hw, cy - hh, cx + hw, cy + hh
        # AABB 与视口矩形相交（不是包含）：屏幕上能看到的就都算。
        hit = ((bx1 >= rx0) & (bx0 <= rx1)
               & (by1 >= ry0) & (by0 <= ry1))
        return int(hit.sum())

    cx = (xmin + xmax) * 0.5
    cy = (ymin + ymax) * 0.5
    cam = Camera()
    cam.fit(xmin, ymin, xmax, ymax, VW, VH)
    s_fit = cam.scale
    n_fit = count_visible(cx, cy, s_fit)
    print(f"  全图可见实体             {n_fit:,}（缩放 {s_fit:.5f} px/单位）")

    # 二分：可见数单调递减于 scale（放大 → 视口缩小 → 可见变少）
    lo, hi = s_fit, s_fit * 20.0
    for _ in range(30):
        mid = (lo + hi) * 0.5
        if count_visible(cx, cy, mid) > TARGET_VISIBLE:
            lo = mid
        else:
            hi = mid
    cam.scale = (lo + hi) * 0.5
    cam.cx, cam.cy = cx, cy
    n_exact = count_visible(cx, cy, cam.scale)
    print(f"  二分后可见实体           {n_exact:,}"
          f"（缩放 {cam.scale:.5f} px/单位，×{cam.scale / s_fit:.2f}）")
    check(f"可见实体数 = {TARGET_VISIBLE:,}（±5%）",
          abs(n_exact - TARGET_VISIBLE) <= TARGET_VISIBLE * 0.05,
          f"{n_exact:,}")

    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)

    def draw():
        im.fill(QColor(*config.BG_COLOR))
        pa = QPainter(im)
        t = time.perf_counter()
        st = pipe.render(pa, doc, cam, VW, VH)
        ms = (time.perf_counter() - t) * 1000
        pa.end()
        return ms, st

    # 收敛（冷块清零）
    t_cold = 0.0
    frames_cold = 0
    for _ in range(60):
        ms, st = draw()
        t_cold += ms
        frames_cold += 1
        if pipe.last_cold == 0 and pipe.last_drawn:
            break
    print(f"  收敛用                   {frames_cold} 帧 / {t_cold:.0f} ms"
          f"（渲染器报的瓦片级可见 {st.visible_entities:,}）")

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("3. P3：平移帧率（连续拖动 3s）")
    print("=" * 76)

    def pan_bench(seconds: float = 3.0):
        """连续平移，量每帧耗时；返回 (中位, p1, max, 帧数)。"""
        times = []
        t_end = time.perf_counter() + seconds
        i = 0
        while time.perf_counter() < t_end:
            i += 1
            # 8 方向循环，覆盖「瓦片从边界进出」的路径
            cam.pan_pixels(9.0 * (1 if i % 4 < 2 else -1),
                           5.0 * (1 if i % 8 < 4 else -1))
            ms, _st = draw()
            times.append(ms)
        times.sort()
        if not times:
            return 0.0, 0.0, 0.0, 0
        p1 = times[max(0, int(len(times) * 0.01) - 1)]
        med = times[len(times) // 2]
        return med, p1, times[-1], len(times)

    med, p1, mx, nf = pan_bench(3.0)
    fps_med = 1000.0 / med if med > 0 else 0.0
    fps_p1 = 1000.0 / p1 if p1 > 0 else 0.0
    print(f"  帧数                     {nf}")
    print(f"  中位帧时                 {med:6.2f} ms  →  {fps_med:5.1f} fps")
    print(f"  第 1 百分位帧时          {p1:6.2f} ms  →  {fps_p1:5.1f} fps")
    print(f"  最慢帧                   {mx:6.2f} ms  →  {1000.0 / mx if mx else 0:5.1f} fps")
    print(f"  光栅命中/重算            "
          f"{pipe.last_raster_hits} / {pipe.last_restale}（末帧）")
    report("P3 平移 ≥ 30 fps（规格判据：第 1 百分位帧时）",
           fps_p1 >= 30.0, f"{fps_p1:.1f} fps（中位 {fps_med:.1f}）")

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("4. P3：缩放帧率（连续缩放 3s，含重光栅）")
    print("=" * 76)
    # 缩放会让瓦片缓存失效，是真正的压力测试：预算内每帧重光栅 N 块。
    times_z = []
    t_end = time.perf_counter() + 3.0
    i = 0
    base_scale = cam.scale
    while time.perf_counter() < t_end:
        i += 1
        f = 1.06 if (i // 12) % 2 == 0 else 1 / 1.06
        cam.zoom_at(f, VW * 0.5, VH * 0.5, VW, VH)
        ms, _st = draw()
        times_z.append(ms)
    cam.scale = base_scale
    times_z.sort()
    medz = times_z[len(times_z) // 2] if times_z else 0.0
    p1z = times_z[max(0, int(len(times_z) * 0.01) - 1)] if times_z else 0.0
    print(f"  帧数                     {len(times_z)}")
    print(f"  中位帧时                 {medz:6.2f} ms  →  "
          f"{1000.0 / medz if medz else 0:5.1f} fps")
    print(f"  第 1 百分位帧时          {p1z:6.2f} ms  →  "
          f"{1000.0 / p1z if p1z else 0:5.1f} fps")
    report("P3 缩放 ≥ 30 fps", (1000.0 / p1z if p1z else 0) >= 30.0,
           f"{1000.0 / p1z if p1z else 0:.1f} fps")

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("5. 协调诊断：成本落在哪里")
    print("=" * 76)
    # 让用户（和后续 M4 决策）能区分「光栅化慢」与「blit 慢」。
    # 冷启动时把所有瓦片光栅一遍，量出单位成本。
    pipe.invalidate_rasters()
    t0 = time.perf_counter()
    cold_frames = 0
    cold_tiles = 0
    for _ in range(200):
        ms, st = draw()
        cold_frames += 1
        cold_tiles += pipe.last_cold
        if pipe.last_cold == 0 and pipe.last_drawn:
            break
    cold_ms = (time.perf_counter() - t0) * 1000
    per_tile = cold_ms / cold_tiles if cold_tiles else 0.0
    print(f"  冷光栅总耗时             {cold_ms:8.0f} ms   "
          f"{cold_tiles} 块 / {cold_frames} 帧")
    print(f"  单块光栅                 {per_tile:8.2f} ms")
    print(f"  可见瓦片数               {pipe.last_drawn}")
    print(f"  亚像素点数               {pipe.last_points:,}（末帧）")
    # 平移一帧的成本拆解：纯 blit（全部命中）
    blit_times = []
    for _ in range(40):
        cam.pan_pixels(6.0, 4.0)
        ms, _st = draw()
        blit_times.append(ms)
    blit_times.sort()
    print(f"  纯命中平移帧时           "
          f"中位 {blit_times[len(blit_times) // 2]:6.2f} ms")
    print(f"  → 每块 blit              "
          f"{blit_times[len(blit_times) // 2] / max(pipe.last_drawn, 1):8.3f} ms")

    mem2 = working_set_mb()
    print(f"  常驻内存（渲染后）        {mem2:8.0f} MB   "
          f"（基线 {mem0:.0f}）")
    report("P8 500k 渲染后常驻（仅记录）", None, f"{mem2:.0f} MB")

    del pipe, doc, im
    gc.collect()

    # 保留 _out_500k.dxf：生成一次要十几秒，下次跑直接复用
    print()
    print("=" * 76)
    print("结论")
    print("=" * 76)
    hard = [r for r in results if r[1] is not None]
    n_ok = sum(1 for r in hard if r[1])
    print(f"  必过项 {n_ok}/{len(hard)} 通过；性能项见上表")
    for name, ok, detail in results:
        if ok is False:
            print(f"    失败：{name}  {detail}")
    return 0 if n_ok == len(hard) else 1


if __name__ == "__main__":
    raise SystemExit(main())
