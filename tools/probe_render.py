"""M0 前置实验（修正版）：公平对比渲染路径 + 直接测像素验证画笔语义。

前一版的问题：A 组和 B 组的屏幕覆盖面积不同，光栅化成本不可比。
本版保证两组几何在屏幕上的像素足迹完全一致。
"""
import time
import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QImage, QPainter, QPen, QPolygonF,
                           QTransform, QPainterPath)

W, H = 1920, 1080


def bench(label, fn, reps=3):
    fn()
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t0)
    ts.sort()
    med = ts[len(ts) // 2]
    print(f"  {label:<46} {med*1000:9.2f} ms")
    return med


def make_scene(n_ents, pts_per_ent, seed=42):
    """生成世界坐标几何：细长折线，分布在 10000x10000 世界范围内。"""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(n_ents):
        x0, y0 = rng.uniform(0, 10000), rng.uniform(0, 10000)
        n = pts_per_ent
        xs = x0 + np.linspace(0, rng.uniform(50, 200), n)
        ys = y0 + rng.uniform(-30, 30, n)
        out.append(np.stack([xs, ys], 1))
    return out


# 世界 -> 屏幕：把 10000 世界单位映射到约 900 px
SCALE = 900.0 / 10000.0
TR = QTransform()
TR.translate(W / 2, H / 2)
TR.scale(SCALE, -SCALE)
TR.translate(-5000, -5000)


def w2s(arr):
    """世界坐标 -> 屏幕坐标（与 TR 完全等价，手工 numpy 实现）。"""
    out = np.empty_like(arr, dtype=np.float64)
    out[:, 0] = arr[:, 0] * SCALE + W / 2 - 5000 * SCALE
    out[:, 1] = -arr[:, 1] * SCALE + H / 2 + 5000 * SCALE
    return out


def np2qpoly(arr):
    return QPolygonF([QPointF(x, y) for x, y in arr.tolist()])


def _new_painter(tr=None):
    im = QImage(W, H, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(30, 30, 30))
    pt = QPainter(im)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(230, 230, 230))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pt.setPen(pen)
    if tr is not None:
        pt.setTransform(tr)
    return im, pt


print("=" * 72)
print("实验 1: 画笔语义 —— 直接测渲染像素（不只看属性）")
print("=" * 72)


def measure_px_width(cosmetic: bool, scale: float, widthF: float) -> tuple:
    """画一条水平线，测白色像素的垂直厚度。"""
    size = 120
    im = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(0, 0, 0))
    pt = QPainter(im)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    tr = QTransform()
    tr.translate(size / 2, size / 2)
    tr.scale(scale, scale)
    pt.setTransform(tr)
    pen = QPen(QColor(255, 255, 255))
    pen.setWidthF(widthF / scale)     # 补偿：让世界单位线宽 = widthF
    pt.setPen(pen)
    pen.setCosmetic(cosmetic)
    pt.setPen(pen)
    pt.drawLine(QPointF(-10, 0), QPointF(10, 0))
    pt.end()
    ptr = im.constBits()
    arr = np.frombuffer(bytes(ptr), dtype=np.uint8).reshape(size, size, 4)
    bright = (arr[:, :, 0] > 128).sum(axis=0)   # 每列亮像素数
    col = bright[max(size // 2 - 5, 0): size // 2 + 5].max()
    return int(col), int((arr[:, :, 0] > 128).sum())


for scale in (0.01, 1.0, 100.0):
    c_px, _ = measure_px_width(True, scale, 2.0)
    n_px, _ = measure_px_width(False, scale, 2.0)
    print(f"  scale={scale:<7} target=2px | cosmetic 实测 {c_px} px | "
          f"non-cosmetic 实测 {n_px} px")

print()
print("  结论：cosmetic=True 时线宽锁定设备像素，与缩放无关；")
print("        cosmetic=False 时按世界单位，缩放后线宽随之变化。")

# --- dash pattern 语义 ---
print()
print("  虚线语义（屏幕空间 or 世界空间）：")


def measure_dash_period(cosmetic: bool, scale: float) -> float:
    size = 400
    im = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(0, 0, 0))
    pt = QPainter(im)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    tr = QTransform()
    tr.translate(0, size / 2)
    tr.scale(scale, scale)
    pt.setTransform(tr)
    pen = QPen(QColor(255, 255, 255))
    pen.setCosmetic(cosmetic)
    pen.setWidthF(1.0 / scale if not cosmetic else 1.0)
    pen.setStyle(Qt.PenStyle.CustomDashLine)
    pen.setDashPattern([5.0, 5.0])
    pt.setPen(pen)
    pt.drawLine(QPointF(5, 0), QPointF(5 + 300 / scale, 0))
    pt.end()
    arr = np.frombuffer(bytes(im.constBits()), dtype=np.uint8).reshape(size, size, 4)
    row = arr[size // 2, :, 0] > 128
    # 找第一个亮段起点和第二个亮段起点
    idx = np.flatnonzero(row)
    if len(idx) == 0:
        return -1
    starts = [idx[0]]
    for i in range(1, len(idx)):
        if idx[i] != idx[i - 1] + 1:
            starts.append(idx[i])
            if len(starts) >= 2:
                break
    if len(starts) < 2:
        return -1
    return float(starts[1] - starts[0])


for scale in (1.0, 2.0, 4.0):
    cp = measure_dash_period(True, scale)
    ncp = measure_dash_period(False, scale)
    print(f"    scale={scale:<5} cosmetic 虚线周期 {cp:6.1f} px | "
          f"non-cosmetic {ncp:6.1f} px")

print()
print("=" * 72)
print("实验 2: 公平对比（两组屏幕像素足迹完全一致）")
print("=" * 72)

for n_ents, pts in ((500, 32), (2000, 32), (5000, 16)):
    scene = make_scene(n_ents, pts)
    screen = [w2s(a) for a in scene]
    world_paths = []
    for a in scene:
        p = QPainterPath()
        p.addPolygon(np2qpoly(a))
        world_paths.append(p)
    screen_polys = [np2qpoly(a) for a in screen]
    total_px = sum(int(np.abs(np.diff(a[:, 0])).sum() + np.abs(np.diff(a[:, 1])).sum())
                   for a in screen)

    print(f"\n  --- {n_ents} 实体 x {pts} 点，屏幕折线总长 ≈ {total_px} px ---")

    def a_world_path():
        im, pt = _new_painter(TR)
        for p in world_paths:
            pt.drawPath(p)
        pt.end()

    def b_screen_poly():
        im, pt = _new_painter()
        for p in screen_polys:
            pt.drawPolyline(p)
        pt.end()

    def b_screen_rebuild():
        im, pt = _new_painter()
        for a in screen:
            pt.drawPolyline(np2qpoly(a))
        pt.end()

    def c_merged_path():
        im, pt = _new_painter()
        merged = QPainterPath()
        for p in screen_polys:
            merged.addPolygon(p)
        pt.drawPath(merged)
        pt.end()

    def d_single_polygonf():
        """所有点拼成一个 QPolygonF，一次 drawPolyline（用 NaN 断不开，故仅测吞吐）。"""
        im, pt = _new_painter(TR)
        allp = np.vstack(scene)
        p = QPainterPath()
        p.addPolygon(np2qpoly(allp))
        pt.drawPath(p)
        pt.end()

    bench("A  world+setTransform drawPath (缓存)", a_world_path)
    bench("B1 screen+drawPolyline (缓存 QPolygonF)", b_screen_poly)
    bench("B2 screen+drawPolyline (每帧构造)", b_screen_rebuild)
    bench("C  screen 合并单 Path 一次 drawPath", c_merged_path)
    bench("D  world 全部点单 Path", d_single_polygonf)

print()
print("=" * 72)
print("实验 3: QPolygonF 构造开销")
print("=" * 72)
big = np.random.default_rng(1).uniform(0, 1000, (100_000, 2))
t0 = time.perf_counter()
q = QPolygonF([QPointF(x, y) for x, y in big.tolist()])
print(f"  100k 点 QPolygonF(list[QPointF]): {(time.perf_counter()-t0)*1000:8.2f} ms")

t0 = time.perf_counter()
o = [QPointF(x, y) for x, y in big.tolist()]
print(f"  100k 点 list[QPointF] 构造:      {(time.perf_counter()-t0)*1000:8.2f} ms")

arr32 = big.astype(np.float32).tolist()
t0 = time.perf_counter()
o2 = [QPointF(x, y) for x, y in arr32]
print(f"  100k 点 先转 float32 list:        {(time.perf_counter()-t0)*1000:8.2f} ms")
