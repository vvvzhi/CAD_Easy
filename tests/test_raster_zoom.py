"""M3b 回归：高倍放大时瓦片光栅的尺寸与帧预算。

缺陷背景（实测得出）：
    瓦片光栅原本按「整块瓦片的屏幕跨度」建图。放大 100 倍后一块瓦片
    是 7203×7202 像素 = 52 Mpx ≈ 208MB，一张图就超过整个缓存上限
    （192MB）。缓存把刚放进去的块立刻挤出去，于是**每帧都重新光栅化**：
    实测一帧 123.8ms、常驻缓存 0 块。而文字恰恰在放大到能看清时才被
    查看，所以这个缺陷直接废掉文字功能。

    修复：只光栅化「瓦片与视口相交」的那一块，并把覆盖区域记进
    `RasterEntry.ox/oy`，`usable()` 额外检查覆盖是否足够。

判据：
    1. 单块光栅永不超过视口量级（不再有 52Mpx 的图）
    2. 放大 1/10/50/100 倍，稳态一帧 ≤ FRAME_BUDGET_MS
    3. 缓存常驻内存收敛（不随放大倍数线性增长）
    4. 裁剪后的画面与「整块光栅」逐像素一致（不能为了快而错）
    5. 平移 1 像素仍便宜（覆盖判定不能把每次都变成重光栅）
    6. 贴图不缩放（`blit` 时图像尺寸 == 目标尺寸，不能糊）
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
from app.render.raster_cache import blit, rasterize

HERE = Path(__file__).resolve().parent
BIG = HERE / "_bench_big.dxf"
VW, VH = 1600, 1000
MAX_RATIO = 3.0          # 单块图面积 / 屏幕面积 的上限

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def new_frame(pipe, doc, cam):
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    t0 = time.perf_counter()
    pipe.render(p, doc, cam, VW, VH)
    ms = (time.perf_counter() - t0) * 1000
    p.end()
    arr = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        VH, im.bytesPerLine() // 4, 4)[:VH, :VW, :3].astype(np.int16).copy()
    return ms, arr


def render_full_tile(pipe, doc, cam, limit=4096):
    """参照实现：每块瓦片**整块**光栅化（修复前的行为），不做裁剪。"""
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    grid = pipe.grid
    ts = grid.tile_size
    level = pipe._level_for(
        config.MIN_VISIBLE_PX / max(cam.scale, config.MIN_SCALE))
    tr = cam.qtransform(VW, VH)
    m11, m22, dxc, dyc = tr.m11(), tr.m22(), tr.dx(), tr.dy()
    for key in grid.visible_keys(cam.visible_rect(VW, VH)):
        tile = grid.tiles.get(key)
        if tile is None:
            continue
        x0 = key[0] * ts
        y1 = (key[1] + 1) * ts
        dx0 = int(round(m11 * x0 + dxc))
        dy0 = int(round(m22 * y1 + dyc))
        pw = int(round(m11 * (x0 + ts) + dxc)) - dx0
        ph = int(round(m22 * key[1] * ts + dyc)) - dy0
        if pw <= 0 or ph <= 0:
            continue
        # 整块光栅的代价随放大平方增长：x400 时单块 28811^2 = 3.3GB。
        # 超过上限的倍率不造参照图（见第 3 节 3b）。
        if pw > limit or ph > limit:
            continue
        e = rasterize(tile, (dx0 - dxc) / m11, (dy0 - dyc) / m22,
                      abs(m11), pw, ph, level,
                      resolve_style=pipe._resolve_style_cached,
                      layer_visible=pipe._layer_visible, antialias=True)
        blit(p, e, dx0, dy0)
    p.end()
    return np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        VH, im.bytesPerLine() // 4, 4)[:VH, :VW, :3].astype(np.int16).copy()


def render_full_tile_rgba(pipe, doc, cam, limit=4096):
    """同 render_full_tile，但背景透明并保留 alpha —— 用于比较「墨迹覆盖」。

    `render_full_tile` 用不透明背景填充后只返回 RGB；判断「有没有落墨」
    需要 alpha 通道，而用「与背景色不同」代替会踩 BGRA 字节序，所以这里
    单独建一张透明底的图，直接读 alpha。
    """
    im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(0, 0, 0, 0))
    p = QPainter(im)
    grid = pipe.grid
    ts = grid.tile_size
    level = pipe._level_for(
        config.MIN_VISIBLE_PX / max(cam.scale, config.MIN_SCALE))
    tr = cam.qtransform(VW, VH)
    m11, m22, dxc, dyc = tr.m11(), tr.m22(), tr.dx(), tr.dy()
    for key in grid.visible_keys(cam.visible_rect(VW, VH)):
        tile = grid.tiles.get(key)
        if tile is None:
            continue
        x0 = key[0] * ts
        y1 = (key[1] + 1) * ts
        dx0 = int(round(m11 * x0 + dxc))
        dy0 = int(round(m22 * y1 + dyc))
        pw = int(round(m11 * (x0 + ts) + dxc)) - dx0
        ph = int(round(m22 * key[1] * ts + dyc)) - dy0
        if pw <= 0 or ph <= 0:
            continue
        if pw > limit or ph > limit:
            continue
        e = rasterize(tile, (dx0 - dxc) / m11, (dy0 - dyc) / m22,
                      abs(m11), pw, ph, level,
                      resolve_style=pipe._resolve_style_cached,
                      layer_visible=pipe._layer_visible, antialias=True)
        blit(p, e, dx0, dy0)
    p.end()
    return np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        VH, im.bytesPerLine() // 4, 4)[:VH, :VW, :].copy()


def raw_rgba(im):
    """取 QImage 的 (H, W, 4) uint8 副本。"""
    return np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        VH, im.bytesPerLine() // 4, 4)[:VH, :VW, :].copy()


def dilate(mask, r):
    """把二值掩码膨胀 r 像素（方形结构元）。"""
    out = mask.copy()
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx == 0 and dy == 0:
                continue
            sh = np.zeros_like(mask)
            ys = slice(max(dy, 0), VH + min(dy, 0))
            xs = slice(max(dx, 0), VW + min(dx, 0))
            ys0 = slice(max(-dy, 0), VH + min(-dy, 0))
            xs0 = slice(max(-dx, 0), VW + min(-dx, 0))
            sh[ys, xs] = mask[ys0, xs0]
            out |= sh
    return out


def main() -> int:
    if not BIG.exists():
        print(f"缺少 {BIG.name}")
        return 1

    print("=" * 76)
    print("准备：打开 200k 基准图并构建瓦片")
    print("=" * 76)
    doc = Document.open_fast(BIG)
    pipe = RenderPipeline()
    t0 = time.perf_counter()
    pipe.ensure_built(doc)
    print(f"  {len(doc.registry):,} 实体 / {len(pipe.grid)} 瓦片 / "
          f"tile_size={pipe.grid.tile_size:g}  "
          f"构建 {(time.perf_counter()-t0)*1000:.0f}ms")
    base = Camera()
    base.fit(*doc.bounds(), VW, VH)
    print(f"  fit scale {base.scale:.4f}")
    screen_px = VW * VH

    print()
    print("=" * 76)
    print("1. 单块光栅尺寸：不得超过视口量级")
    print("=" * 76)
    worst_ratio = 0.0
    worst_at = None
    for mult in (1, 5, 20, 50, 100, 500):
        cam = Camera()
        cam.cx, cam.cy = base.cx, base.cy
        cam.scale = min(base.scale * mult, config.MAX_SCALE)
        pipe.invalidate_rasters()
        for _ in range(10):
            new_frame(pipe, doc, cam)
        for entry in pipe.rasters._entries.values() if hasattr(
                pipe.rasters, "_entries") else []:
            a = entry.image.width() * entry.image.height()
            r = a / screen_px
            if r > worst_ratio:
                worst_ratio, worst_at = r, (mult, entry.image.width(),
                                            entry.image.height())
    check("单块图面积 ≤ 3× 屏幕面积", worst_ratio <= MAX_RATIO,
          f"最大 {worst_ratio:.2f}× 屏幕"
          + (f"（x{worst_at[0]} {worst_at[1]}×{worst_at[2]}）" if worst_at else ""))

    print()
    print("=" * 76)
    print("2. 稳态帧时间（判据 ≤ FRAME_BUDGET_MS）")
    print("=" * 76)
    print(f"  {'缩放':>6s} {'瓦片px':>8s} {'可见':>4s} {'命中':>4s} "
          f"{'冷':>3s} {'重栅':>4s} {'max':>8s} {'med':>8s} {'缓存':>9s}")
    budget_ok = True
    cache_ok = True
    for mult in (1, 10, 50, 100):
        cam = Camera()
        cam.cx, cam.cy = base.cx, base.cy
        cam.scale = min(base.scale * mult, config.MAX_SCALE)
        pipe.invalidate_rasters()
        for _ in range(8):
            new_frame(pipe, doc, cam)          # 预热（冷块 + 重栅收敛）
        ts = []
        for _ in range(12):
            ms, _a = new_frame(pipe, doc, cam)
            ts.append(ms)
        ts.sort()
        mx, med = ts[-1], ts[len(ts) // 2]
        nbytes = pipe.rasters.nbytes / 1e6
        print(f"  {mult:6d} {pipe.grid.tile_size*cam.scale:8.0f} "
              f"{pipe.last_keys:4d} {pipe.last_raster_hits:4d} "
              f"{pipe.last_cold:3d} {pipe.last_restale:4d} "
              f"{mx:8.1f} {med:8.1f} {nbytes:6.1f}MB/{pipe.rasters.count}块")
        if mx > config.FRAME_BUDGET_MS:
            budget_ok = False
        if nbytes > config.RASTER_CACHE_BYTES / 1e6:
            cache_ok = False
    check("各倍率稳态 max ≤ 帧预算", budget_ok,
          f"预算 {config.FRAME_BUDGET_MS}ms")
    check("缓存常驻不超上限", cache_ok,
          f"上限 {config.RASTER_CACHE_BYTES / 1e6:.0f}MB")

    print()
    print("=" * 76)
    print("3. 画面正确性：瓦片化不丢线、不重复描边")
    print("=" * 76)
    # 判据分两条，因为两条路径的「正确」含义不同：
    #
    #   3a 瓦片能被缓存（≤ _MAX_RASTER_PX）时，画面来自「整块光栅再贴」。
    #      与参照实现逐像素相同，直接要求 0 差异。
    #
    #   3b 瓦片大到装不下时改直绘（见 pipeline.render 的注释）。此时与
    #      「整块光栅再贴」**不可能**逐像素相同：Qt 把路径裁剪到**图像
    #      边界**时算出的 AA 覆盖率，与用设备 clipRect 裁剪时不同。
    #      实测单块瓦片接缝处最大差 127 级 / 39 像素，把图像各方向加大
    #      8px 或 64px 差异照旧 —— 是 Qt 光栅化的固有属性，不是我们的 bug。
    #
    #      但「正确」有一个可判定的等价形式：**墨迹覆盖不变、差异只出现在
    #      墨迹边缘**（AA 强度微差）。瓦片化一旦丢线或重复描边，就会出现
    #      远离墨迹的差异、或覆盖面积大幅变化 —— 都会被抓住。
    print("  3a 缓存路径（瓦片 ≤ 1024px）与整块光栅逐像素相同")
    print(f"  {'缩放':>6s} {'瓦片px':>8s} {'可见':>4s} {'MAE':>9s} "
          f"{'>16级':>7s} {'最大':>5s}")
    exact_ok = True
    for mult in (1, 2, 10):
        cam = Camera()
        cam.cx, cam.cy = base.cx, base.cy
        cam.scale = min(base.scale * mult, config.MAX_SCALE)
        pipe.invalidate_rasters()
        # 收敛后再取图（每帧新图：TT 混合不幂等）
        arr = None
        for _ in range(16):
            _ms, arr = new_frame(pipe, doc, cam)
            if pipe.last_cold == 0 and pipe.last_drawn:
                break
        ref = render_full_tile(pipe, doc, cam)
        diff = np.abs(arr - ref).astype(np.int16)
        mae = float(diff.mean())
        n16 = int((diff > 16).sum())
        print(f"  {mult:6d} {pipe.grid.tile_size * cam.scale:8.0f} "
              f"{pipe.last_keys:4d} {mae:9.5f} {n16:7d} {int(diff.max()):5d}")
        if n16 or mae > 0.0:
            exact_ok = False
    check("缓存路径与整块光栅逐像素一致", exact_ok)

    print()
    print("  3b 直绘路径（瓦片 > 1024px）与整块光栅：墨迹等价、差异仅在边缘")
    print(f"  {'缩放':>6s} {'瓦片px':>8s} {'直绘块':>6s} {'墨迹px':>8s} "
          f"{'覆盖差':>7s} {'>16级':>6s} {'远离墨迹':>8s}")
    cover_ok = True
    edge_ok = True
    for mult in (50,):
        cam = Camera()
        cam.cx, cam.cy = base.cx, base.cy
        cam.scale = min(base.scale * mult, config.MAX_SCALE)
        pipe.invalidate_rasters()
        im = None
        for _ in range(6):
            # 透明底：这样 alpha>0 就等于「落墨」，不必跟背景色比较
            # （ARGB32_Premultiplied 的内存字节序是 B,G,R,A，比颜色容易错）
            im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
            im.fill(QColor(0, 0, 0, 0))
            p = QPainter(im)
            pipe.render(p, doc, cam, VW, VH)
            p.end()
        cur = raw_rgba(im)
        ref = render_full_tile_rgba(pipe, doc, cam)
        ink_a = cur[:, :, 3] > 0
        ink_b = ref[:, :, 3] > 0
        n_ink = int((ink_a | ink_b).sum())
        # 覆盖差：一方有墨、另一方没有的像素占比
        ratio = int((ink_a ^ ink_b).sum()) / max(n_ink, 1)
        d = np.abs(cur[:, :, :3].astype(np.int16)
                   - ref[:, :, :3].astype(np.int16)).max(axis=2)
        big = d > 16
        # 差异是否全部落在墨迹 2px 邻域内
        away = int((big & ~dilate(ink_a | ink_b, 2)).sum())
        print(f"  {mult:6d} {pipe.grid.tile_size * cam.scale:8.0f} "
              f"{pipe.last_direct:6d} {n_ink:8d} {ratio * 100:6.2f}% "
              f"{int(big.sum()):6d} {away:8d}")
        if ratio > 0.03:
            cover_ok = False
        if away:
            edge_ok = False
    check("直绘不丢线（墨迹覆盖差 ≤ 3%）", cover_ok)
    check("直绘差异仅在墨迹 2px 边缘带内", edge_ok)

    print()
    print("=" * 76)
    print("4. 平移 1 像素的成本（覆盖判定不能让每次平移都重光栅）")
    print("=" * 76)
    pan_ok = True
    for mult in (1, 50, 100):
        cam = Camera()
        cam.cx, cam.cy = base.cx, base.cy
        cam.scale = min(base.scale * mult, config.MAX_SCALE)
        pipe.invalidate_rasters()
        for _ in range(8):
            new_frame(pipe, doc, cam)
        step = 1.0 / cam.scale
        ts = []
        for _ in range(12):
            cam.cx += step
            ms, _a = new_frame(pipe, doc, cam)
            ts.append(ms)
        warm = sorted(ts[2:])
        mx = warm[-1]
        print(f"  x{mult:<4d} max {mx:6.1f}ms med {warm[len(warm)//2]:6.1f}ms")
        if mx > config.FRAME_BUDGET_MS:
            pan_ok = False
    check("高倍放大下平移 1px 仍在帧预算内", pan_ok,
          f"预算 {config.FRAME_BUDGET_MS}ms")

    print()
    print("=" * 76)
    print("5. blit 不做重采样（尺寸相等才能纯拷贝）")
    print("=" * 76)
    cam = Camera()
    cam.cx, cam.cy = base.cx, base.cy
    cam.scale = min(base.scale * 100, config.MAX_SCALE)
    pipe.invalidate_rasters()
    for _ in range(10):
        new_frame(pipe, doc, cam)
    bad = []
    grid, ts_ = pipe.grid, pipe.grid.tile_size
    tr = cam.qtransform(VW, VH)
    m11, m22, dxc, dyc = tr.m11(), tr.m22(), tr.dx(), tr.dy()
    entries = getattr(pipe.rasters, "_entries", {})
    for key, e in entries.items():
        dx0 = int(round(m11 * key[0] * ts_ + dxc))
        dy0 = int(round(m22 * (key[1] + 1) * ts_ + dyc))
        dx1 = int(round(m11 * (key[0] + 1) * ts_ + dxc))
        dy1 = int(round(m22 * key[1] * ts_ + dyc))
        want_w = min(dx1, VW) - max(dx0, 0)
        want_h = min(dy1, VH) - max(dy0, 0)
        if e.image.width() != want_w or e.image.height() != want_h:
            bad.append((key, e.image.width(), want_w,
                        e.image.height(), want_h))
    check("每块图尺寸 == 贴图目标尺寸", not bad,
          f"{len(bad)} 块不符 {bad[:2]}" if bad else f"{len(entries)} 块")

    print()
    print("=" * 76)
    ok_n = sum(1 for _n, o, _d in results if o)
    total = len(results)
    print(f"结论：{ok_n}/{total} 通过")
    if ok_n != total:
        print("失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"  - {name}  {detail}")
    print("=" * 76)
    return 0 if ok_n == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
