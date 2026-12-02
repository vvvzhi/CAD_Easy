"""决定性实验 2：空间瓦片（tile）预合并方案。

方案：打开图纸时把几何按空间网格分 tile，每 tile 内按样式合并成 super-path。
每帧只需 drawPath 可见 tile 的 path，无需遍历实体、无需重建几何。

预期优势：
  - 平移：可见 tile 不变 → 零重建，只有 QPainter 光栅化
  - 缩放：tile 不变 → 零重建（只是变换不同）
  - 只有编辑才重建受影响 tile

对比当前每帧装配方案（2.6us/实体 × 可见实体数）。
"""
import math
import time
import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QImage, QPainter, QPen, QPolygonF,
                           QTransform, QPainterPath)

W, H = 1600, 900


def bench(label, fn, reps=5):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t0)
    ts.sort()
    print(f"  {label:<46} {ts[len(ts)//2]*1000:8.2f} ms")
    return ts[len(ts)//2]


def make_scene(n_ents, world_size, seed=11):
    """生成实体（每个是 4 点矩形 + 两条对角线）。"""
    rng = np.random.default_rng(seed)
    ents = []
    for _ in range(n_ents):
        x = rng.uniform(0, world_size)
        y = rng.uniform(0, world_size)
        sz = rng.uniform(10, 80)
        ents.append((x, y, sz, int(rng.integers(0, 5))))   # 第5个是颜色分组
    return ents


def build_tiled(ents, tile_size, n_styles=5):
    """分 tile + 按样式合并。返回 {(tile_x, tile_y, style): QPainterPath}。"""
    tiles: dict[tuple, QPainterPath] = {}
    for x, y, sz, style in ents:
        tx = int(x // tile_size)
        ty = int(y // tile_size)
        key = (tx, ty, style)
        p = tiles.get(key)
        if p is None:
            p = QPainterPath()
            tiles[key] = p
        p.addPolygon(QPolygonF([
            QPointF(x, y), QPointF(x + sz, y),
            QPointF(x + sz, y + sz), QPointF(x, y + sz),
            QPointF(x, y),
        ]))
    return tiles


def build_flat(ents):
    """不分 tile，全部合成一条。"""
    p = QPainterPath()
    for x, y, sz, style in ents:
        p.addPolygon(QPolygonF([
            QPointF(x, y), QPointF(x + sz, y),
            QPointF(x + sz, y + sz), QPointF(x, y + sz), QPointF(x, y)]))
    return p


def visible_tile_keys(tiles, cam_rect, tile_size):
    xmin, ymin, xmax, ymax = cam_rect
    tx0 = int(math.floor(xmin / tile_size))
    tx1 = int(math.floor(xmax / tile_size))
    ty0 = int(math.floor(ymin / tile_size))
    ty1 = int(math.floor(ymax / tile_size))
    out = []
    for k in tiles:
        if tx0 <= k[0] <= tx1 and ty0 <= k[1] <= ty1:
            out.append(k)
    return out


def render(tiles, keys, tr, aa=True, style_colors=None):
    im = QImage(W, H, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    pt = QPainter(im)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
    pt.setTransform(tr)
    pt.setBrush(Qt.BrushStyle.NoBrush)
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pt.setPen(pen)
    for k in keys:
        pt.drawPath(tiles[k])
    pt.end()


def make_tr(cx, cy, scale, w=W, h=H):
    tr = QTransform()
    tr.translate(w / 2, h / 2)
    tr.scale(scale, -scale)
    tr.translate(-cx, -cy)
    return tr


print("=" * 76)
print("场景：20 万实体散布在 100000x100000 图纸中")
print("=" * 76)
N = 200_000
WORLD = 100_000.0
ents = make_scene(N, WORLD, seed=11)

TILE_SIZES = (2000.0, 10000.0, 50000.0)
for ts in TILE_SIZES:
    t0 = time.perf_counter()
    tiles = build_tiled(ents, ts)
    build_ms = (time.perf_counter() - t0) * 1000
    # 统计
    counts = {}
    for x, y, sz, s in ents:
        k = (int(x // ts), int(y // ts))
        counts[k] = counts.get(k, 0) + 1
    print(f"\n  tile={ts:>8.0f}  构建 {build_ms:7.1f}ms  "
          f"path 数 {len(tiles)}  tile 数 {len(counts)}  "
          f"平均 {sum(counts.values())/len(counts):.0f} 实体/tile")

print()
print("=" * 76)
print("每帧绘制成本（缩放 0.015 px/u，视野约 106000 x 60000 世界单位）")
print("=" * 76)

SCALE = 0.015
for ts in TILE_SIZES:
    tiles = build_tiled(ents, ts)
    tr = make_tr(WORLD / 2, WORLD / 2, SCALE)
    cam_rect = (WORLD / 2 - W / 2 / SCALE, WORLD / 2 - H / 2 / SCALE,
                WORLD / 2 + W / 2 / SCALE, WORLD / 2 + H / 2 / SCALE)
    keys = visible_tile_keys(tiles, cam_rect, ts)
    n_vis_ents = sum(1 for x, y, sz, s in ents
                     if cam_rect[0] <= x <= cam_rect[2] and cam_rect[1] <= y <= cam_rect[3])
    t = bench(f"tile={ts:>8.0f} 可见 {len(keys):>3} path / {n_vis_ents:>6} 实体",
              lambda: render(tiles, keys, tr))
    print(f"         └ {t*1000/n_vis_ents:.2f} us/可见实体")

# 放大到只看到一小块
print()
print("=" * 76)
print("放大后（缩放 1.0 px/u，视野约 1600x900 世界单位）")
print("=" * 76)
SCALE2 = 1.0
cam_rect2 = (WORLD / 2 - W / 2, WORLD / 2 - H / 2, WORLD / 2 + W / 2, WORLD / 2 + H / 2)
for ts in TILE_SIZES:
    tiles = build_tiled(ents, ts)
    tr = make_tr(WORLD / 2, WORLD / 2, SCALE2)
    keys = visible_tile_keys(tiles, cam_rect2, ts)
    n_vis = sum(1 for x, y, sz, s in ents
                if cam_rect2[0] <= x <= cam_rect2[2] and cam_rect2[1] <= y <= cam_rect2[3])
    bench(f"tile={ts:>8.0f} 可见 {len(keys):>3} path / {n_vis:>4} 实体",
          lambda: render(tiles, keys, tr))

# 对照：单条 super-path
print()
print("=" * 76)
print("对照：全图单条 super-path（无 tile 过滤）")
print("=" * 76)
flat = build_flat(ents)
for label, sc in (("缩小", SCALE), ("放大", SCALE2)):
    tr = make_tr(WORLD / 2, WORLD / 2, sc)
    bench(f"单条 {N} 子路径 ({label})", lambda: render({0: flat}, [0], tr))
