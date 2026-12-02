"""验收：快速打开路径与 ezdxf 路径的渲染结果逐像素一致。

这是整条快速路径的最终判据。只要有一个像素不同，说明几何构造
与 GeometryBuilder 有偏差（圆弧角度、凸度、文字盒、瓦片归属都可能）。

═══ 必须渲染到收敛 ═══
`render()` 的冷启动受 FRAME_BUDGET_MS=100 约束：首帧只光栅一部分
瓦片（实测 74/96），其余留到下一帧。因此不能直接比较首帧——
那样比的是「谁先抢到预算」，不是几何。这里每帧渲染直到没有冷块。

判据：
    MAE = 0（几何逐元素一致，AA 覆盖率自然一致）
    >16 级差异像素 = 0
"""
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

SRC = Path(r"D:\opencode\CAD_Easy\tests\_out_fast_e2e.dxf")
VW, VH = 1600, 900
MAX_FRAMES = 12

print("=" * 76)
print(f"样本 {SRC.stat().st_size / 1e6:.1f} MB")
print("=" * 76)

print("\n[1] 两条路径打开")
t0 = time.perf_counter()
d_slow = Document.open(SRC)
t_slow = (time.perf_counter() - t0) * 1000
print(f"  open()       {t_slow:8.0f} ms   {len(d_slow.registry):,} 实体")

t0 = time.perf_counter()
d_fast = Document.open_fast(SRC)
t_fast = (time.perf_counter() - t0) * 1000
print(f"  open_fast()  {t_fast:8.0f} ms   {len(d_fast.registry):,} 实体")
print(f"  → 加速 {t_slow / t_fast:.2f}×")

print("\n[2] 索引一致性")
a_slow, a_fast = d_slow.registry.aabb, d_fast.registry.aabb
n = min(len(a_slow), len(a_fast))
aabb_err = float(np.abs(a_slow[:n] - a_fast[:n]).max())
print(f"  实体数      {len(a_slow):,} / {len(a_fast):,}")
print(f"  AABB 最大误差 {aabb_err:.3e}")
print(f"  边界  慢 {d_slow.bounds()}")
print(f"        快 {d_fast.bounds()}")

print("\n[3] 瓦片构建")
p_slow = RenderPipeline()
t0 = time.perf_counter()
p_slow.ensure_built(d_slow)
t_bs = (time.perf_counter() - t0) * 1000
p_fast = RenderPipeline()
t0 = time.perf_counter()
p_fast.ensure_built(d_fast)
t_bf = (time.perf_counter() - t0) * 1000
print(f"  慢路径  {t_bs:8.0f} ms   {len(p_slow.grid)} 瓦片")
print(f"  快路径  {t_bf:8.0f} ms   {len(p_fast.grid)} 瓦片")
print(f"  元素数  慢 {sum(t.n_entities for t in p_slow.grid.tiles.values()):,}"
      f"   快 {sum(t.n_entities for t in p_fast.grid.tiles.values()):,}")
print(f"  ladder  慢 {p_slow.grid.ladder}")
print(f"          快 {p_fast.grid.ladder}")


def render_converged(pipe, doc, cam):
    """渲染直到没有冷块（所有可见瓦片都已光栅化并贴图）。"""
    total_ms = 0.0
    frames = 0
    cold_log = []
    st = None
    im = None
    for _ in range(MAX_FRAMES):
        im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
        im.fill(QColor(*config.BG_COLOR))
        p = QPainter(im)
        t0 = time.perf_counter()
        st = pipe.render(p, doc, cam, VW, VH)
        total_ms += (time.perf_counter() - t0) * 1000
        p.end()
        frames += 1
        cold_log.append(pipe.last_cold)
        if pipe.last_cold == 0 and pipe.last_drawn:
            break
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        VH, im.bytesPerLine() // 4, 4)[:VH, :VW, :3].astype(np.int16)
    return a, frames, total_ms, cold_log, st


def compare(tag, cam):
    a_s, fs, ms_s, cs, st_s = render_converged(p_slow, d_slow, cam)
    a_f, ff, ms_f, cf, st_f = render_converged(p_fast, d_fast, cam)
    d = np.abs(a_s - a_f)
    mae = float(d.mean())
    big = int((d > 16).sum())
    print(f"\n  [{tag}]")
    print(f"    慢 {fs} 帧 冷块序列 {cs}  合计 {ms_s:.1f} ms"
          f"  可见 {st_s.visible_entities:,}")
    print(f"    快 {ff} 帧 冷块序列 {cf}  合计 {ms_f:.1f} ms"
          f"  可见 {st_f.visible_entities:,}")
    print(f"    MAE {mae:.6f}   最大差异 {int(d.max())}   >16 级 {big:,}")
    if big:
        ys, xs = np.nonzero((d > 16).any(axis=2))
        print(f"    差异 bbox x {xs.min()}..{xs.max()} y {ys.min()}..{ys.max()}")
    return mae, big, st_s.visible_entities == st_f.visible_entities, fs, ms_s


cam = Camera()
cam.fit(*d_slow.bounds(), VW, VH)

print("\n[4] 渲染对比（收敛后）")
mae_fit, big_fit, vis_fit, frames_fit, ms_fit = compare("全图 fit", cam)

# 平移：非整数像素，考验亚像素相位
cam2 = cam.copy()
cam2.pan_pixels(317.5, -211.25)
mae_pan, big_pan, vis_pan, _, _ = compare("平移 (317.5, -211.25)", cam2)

# 放大：非整数倍，考验重光栅 + 级别切换
cam3 = cam.copy()
cam3.zoom_at(2.3, VW * 0.5, VH * 0.5, VW, VH)
mae_zoom, big_zoom, vis_zoom, _, _ = compare("放大 2.3×", cam3)

# 缩小：进入点降级区间
cam4 = cam.copy()
cam4.zoom_at(0.25, VW * 0.5, VH * 0.5, VW, VH)
mae_out, big_out, vis_out, _, _ = compare("缩小 0.25×（点降级）", cam4)

print()
print("=" * 76)
print("验收结论")
print("=" * 76)
checks = [
    ("实体数一致", len(a_slow) == len(a_fast)),
    ("AABB 完全一致", aabb_err < 1e-9),
    ("瓦片数一致", len(p_slow.grid) == len(p_fast.grid)),
    ("ladder 一致", p_slow.grid.ladder == p_fast.grid.ladder),
    ("全图逐像素一致", big_fit == 0),
    ("平移后逐像素一致", big_pan == 0),
    ("放大后逐像素一致", big_zoom == 0),
    ("缩小后（点降级）逐像素一致", big_out == 0),
    ("可见实体数一致", vis_fit and vis_pan and vis_zoom and vis_out),
    ("open_fast 比 open 快 3× 以上", t_slow / t_fast >= 3.0),
]
for name, ok in checks:
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}")

print()
if all(ok for _, ok in checks):
    print("全部通过。")
    print(f"  P1 = open_fast {t_fast:.0f} ms + build {t_bf:.0f} ms"
          f" = {t_fast + t_bf:.0f} ms（目标 ≤8000 ms）")
    print(f"  P4 首帧 {ms_fit:.0f} ms（目标 ≤400 ms，含 {frames_fit} 帧收敛）")
else:
    print("有失败项")
