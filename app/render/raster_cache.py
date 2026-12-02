"""瓦片光栅缓存：把「世界坐标几何」预光栅化为屏幕像素图，平移时只贴图。

═══════════════════════════════════════════════════════════════════════
为什么必须这么做（tools/probe_budget.py 实测，200k 实体）
═══════════════════════════════════════════════════════════════════════

QPainter 是纯软件光栅化器，成本 ≈ 元素数 × 116ns，且与可见面积无关：

    可见实体        直线        圆          圆弧        降级为点
     10k           3.4ms     15.4ms      9.0ms       1.1ms
     25k           7.3ms     38.9ms     21.4ms       1.5ms
     50k          13.2ms     74.6ms     40.0ms       2.4ms
    100k          24.7ms    146.3ms     79.0ms       6.0ms
    200k          46.4ms    302.8ms    154.9ms       7.3ms

18ms（55fps）预算对应的上限：
    直线 ~70k / 圆 ~12k / 圆弧 ~21k（开 AA）
只对小圆换成低多边形只有 1.2× 收益（probe_poly_curve.py），杯水车薪。

关键发现：**裁剪几乎无效**（probe_scroll.py）：只暴露 1% 屏幕面积时，
50k 圆仍需 36ms——成本来自逐元素遍历，不是像素填充。所以「只重绘脏矩形」
这条路走不通。

═══════════════════════════════════════════════════════════════════════
采用方案：瓦片光栅缓存（probe_rastercache.py 实测）
═══════════════════════════════════════════════════════════════════════

每个可见瓦片光栅化成一张 QImage，之后一帧只需 drawImage 贴回去。

    平移一帧（126 块贴图）        2.1 ~ 2.6 ms   ← 相比 74.6ms，约 27× 加速
    铺满 1600×900 的总内存        6.8 MB（瓦片 128px，1.18× 屏幕面积）
    单块光栅化（1600 实体）        1.2 ms

═══════════════════════════════════════════════════════════════════════
像素对齐是关键（本模块最脆弱的部分，务必理解）
═══════════════════════════════════════════════════════════════════════

朴素做法「按世界矩形光栅化 + 按世界矩形贴图」会失败，原因有两条，都实测过：

  ① 瓦片留边距会让接缝**重复混合**。相邻两幅图在 2px 边距带内各画了同一条
     线的一次半透明覆盖，贴图后该带变暗。实测 200k 图过墨 82 万级、
     IoU 只有 0.63。

  ② 图像尺寸用 ceil() 而世界矩形按原值映射，会让内容**超出图像边界被裁掉**。
     实测 500 世界边长 @0.2 缩放：真实跨度 100px，图只有 104px，但世界 x1
     映射到像素 110 → 每块右边缘 6px 的几何全丢，缺墨 19%。

正确做法：**瓦片图的像素与屏幕像素严格一一对应**。

    sx0f, sy0f = 相机把瓦片左上角映射到的设备坐标（小数）
    dx0, dy0   = round(sx0f), round(sy0f)        ← 本块在屏幕上占的整数像素起点
    dx1, dy1   = round(sx1f), round(sy1f)
    pw, ph     = dx1 - dx0, dy1 - dy0            ← 图像尺寸

  · 相邻瓦片共享边界世界坐标，因此 `round` 出同一个值 → **像素跨度严丝合缝**，
    既不重叠也不留缝。每个屏幕像素恰好属于一块瓦片、只被混合一次。
  · 光栅化时用 `left, top = camera.screen_to_world(dx0, dy0)` 作为图像像素
    (0,0) 的左上角，于是图像像素 k 就落在屏幕像素 dx0+k 上，贴图是纯拷贝。
  · 几何本身**不裁剪**，只有像素缓冲边界裁掉，所以跨界的线在两侧瓦片里
    各自的 AA 覆盖率都算对了 → 合成结果与整幅直绘逐像素一致。

缓存键要带**相位**：内容只取决于「瓦片相对像素网格的亚像素偏移」，即
phase = (sx0f - dx0, sy0f - dy0)。整数像素平移不改变 phase，因此平移帧
全部命中；带小数像素的平移/缩放改变 phase，需重光栅。

内存为什么会收敛到「屏幕面积」：可见瓦片互不重叠地铺满屏幕，
每块的光栅尺寸正好是它占用的屏幕像素，总和 ≈ 屏幕像素 × 4 字节。
放大时瓦片在屏幕上变大、可见块数变少，总量仍恒定。这就是它能同时
做到「高倍放大清晰」和「内存恒定」的原因。

本模块只负责缓存与光栅化；何时重建、贴到哪由 pipeline 决定。
"""

from __future__ import annotations

import math
from collections import OrderedDict
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPainterPath, QTransform

from .. import config

#: 相位比较容差（像素）。整数像素平移后 phase 应完全不变，但浮点累积误差
#: 会带来 1e-10 级差异；留 1e-4 既容忍误差，又不会误判真正的亚像素移动。
PHASE_EPS = 1e-4


@dataclass(slots=True)
class RasterEntry:
    """一块瓦片的光栅结果。"""

    image: QImage
    #: 图像覆盖的世界矩形（由 dx0/dy0 与图像尺寸反推，仅供诊断）
    x0: float
    y0: float
    x1: float
    y1: float
    #: 光栅化时使用的 px/world 比
    scale: float
    #: 光栅化时使用的尺寸级别（低于它的桶已降级或剔除）
    level: int
    #: 该图占用的字节数
    nbytes: int
    #: 瓦片相对像素网格的亚像素相位（决定内容，缓存的真正键）
    phase: tuple[float, float] = (0.0, 0.0)
    #: 本图覆盖的**瓦片局部像素**矩形左上角（视口裁剪的结果）。
    #: 放大到一块瓦片远超屏幕时（如 7203px 宽的瓦片在 1600px 视口里），
    #: 只光栅化可见的那一部分，否则单张图就是 208MB、缓存永远装不下，
    #: 每帧都重新光栅化——实测放大 100 倍后一帧 149.8ms、缓存 0 块。
    ox: int = 0
    oy: int = 0

    def covers(self, x0: int, y0: int, x1: int, y1: int) -> bool:
        """本图的瓦片局部像素矩形是否覆盖 [x0,x1)×[y0,y1)。"""
        return (self.ox <= x0 and self.oy <= y0
                and self.ox + self.image.width() >= x1
                and self.oy + self.image.height() >= y1)

    def world_rect(self) -> QRectF:
        return QRectF(self.x0, self.y0, self.x1 - self.x0, self.y1 - self.y0)


class RasterCache:
    """瓦片光栅的 LRU 缓存。

    键是瓦片坐标 (tx, ty)。每块只保留一份光栅：缩放或相位不符时由调用方
    重光栅覆盖，而不是为每个状态各存一份——那会让内存随历史无限增长。
    """

    def __init__(self, max_bytes: int = config.RASTER_CACHE_BYTES) -> None:
        self.max_bytes = max_bytes
        self._entries: OrderedDict[tuple[int, int], RasterEntry] = OrderedDict()
        self._bytes = 0
        self.hits = 0
        self.misses = 0

    # ------------------------------------------------------------ 访问

    def get(self, key: tuple[int, int]) -> RasterEntry | None:
        e = self._entries.get(key)
        if e is None:
            self.misses += 1
            return None
        self._entries.move_to_end(key)
        self.hits += 1
        return e

    def peek(self, key: tuple[int, int]) -> RasterEntry | None:
        """查询但不计入命中率、不改变 LRU 顺序。"""
        return self._entries.get(key)

    def put(self, key: tuple[int, int], entry: RasterEntry) -> None:
        old = self._entries.pop(key, None)
        if old is not None:
            self._bytes -= old.nbytes
        self._entries[key] = entry
        self._bytes += entry.nbytes
        self._evict()

    def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0

    def drop_keys(self, keys) -> int:
        """只丢弃指定瓦片的光栅（编辑后的精确失效）。

        `clear()` 会把整屏都变成冷块：实测编辑一次后下一帧要重新光栅
        117 块、106ms。而一次编辑实际只改动 1–4 块瓦片，其余块的光栅
        完全没变，丢掉纯属浪费。
        """
        removed = 0
        for key in keys:
            e = self._entries.pop(key, None)
            if e is not None:
                self._bytes -= e.nbytes
                removed += 1
        return removed

    def drop_outside(self, keep: set[tuple[int, int]]) -> int:
        """丢弃不在 keep 集合内的块（缩放变化很大时回收内存）。"""
        removed = 0
        for key in list(self._entries):
            if key not in keep:
                self._bytes -= self._entries.pop(key).nbytes
                removed += 1
        return removed

    # ------------------------------------------------------------ 统计

    @property
    def nbytes(self) -> int:
        return self._bytes

    @property
    def count(self) -> int:
        return len(self._entries)

    def stats(self) -> str:
        total = self.hits + self.misses
        rate = self.hits / total * 100 if total else 0.0
        return (f"光栅 {self.count} 块 {self._bytes / 1e6:.1f}MB  "
                f"命中 {rate:.0f}%")

    def _evict(self) -> None:
        while self._bytes > self.max_bytes and self._entries:
            _, e = self._entries.popitem(last=False)
            self._bytes -= e.nbytes


# ---------------------------------------------------------------------------
# 光栅化
# ---------------------------------------------------------------------------

def usable(entry: RasterEntry | None, scale: float, level: int,
           phase: tuple[float, float],
           need: tuple[int, int, int, int] | None = None) -> bool:
    """缓存块能否直接贴（缩放、级别、亚像素相位都相符，且覆盖所需区域）。

    `need` 是本次需要的**瓦片局部像素**矩形。放大后一块瓦片可能远超屏幕，
    缓存里只存了上次可见的那一条，平移出界就必须重光栅——只比对
    scale/level/phase 会让画面出现「贴着旧图不更新」的错位。
    """
    if entry is None:
        return False
    if entry.level != level:
        return False
    if abs(entry.scale / max(scale, 1e-12) - 1.0) > config.RASTER_TOLERANCE:
        return False
    if (abs(entry.phase[0] - phase[0]) > PHASE_EPS
            or abs(entry.phase[1] - phase[1]) > PHASE_EPS):
        return False
    if need is not None and not entry.covers(*need):
        return False
    return True


#: 画笔缓存。光栅化时同一瓦片内样式重复率高，构造 QPen 相对昂贵。
_PEN_CACHE: dict[tuple, QPen] = {}


def _cached_pen(rgb, width: float, pattern: tuple[float, ...]) -> QPen:
    key = (rgb, round(width, 2), pattern)
    pen = _PEN_CACHE.get(key)
    if pen is None:
        pen = make_pen(rgb, width, pattern)
        if len(_PEN_CACHE) > 256:
            _PEN_CACHE.clear()
        _PEN_CACHE[key] = pen
    return pen


def paint_tile(painter: QPainter, tile, transform: QTransform, to_px,
               scale: float, level: int, resolve_style, layer_visible,
               antialias: bool = True) -> None:
    """把一块瓦片的全部内容画到 `painter` 上（逐世界坐标系）。

    与 `rasterize` 的区别只有「画在哪」：这个函数不建图、不管裁剪，
    由调用方提供变换与目标。抽出它有两个原因：

        ① 高倍放大时不建巨大的离屏图（见 `pipeline.render` 的直绘分支）
        ② 两条路径共用**同一份**绘制实现 —— 各写一份必然分叉，症状是
           「放大后线条变细/文字位置漂移」，而两条路径都各自「看起来对」

    Args:
        transform:    世界 → 目标设备像素的变换（含 y 轴翻转）
        to_px:        (wx, wy) -> (sx, sy)，给文字用；必须与 transform 一致
        scale:        px / world（文字像素字号由它换算）
        level:        尺寸级别（>= level 的桶画路径，< level 的画点）
    """
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, antialias)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
    painter.setTransform(transform)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    # ---- 填充（实心 HATCH）：先画，让描边压在它上面 ----
    # 顺序很关键：AutoCAD 里填充是底层、线是上层。若反过来，墙体里的
    # 图案线会被自己的填充盖掉一半，边缘还会出现「色块压线」的错位。
    #
    # 填充用 `NoPen + 纯色画刷`：HATCH 的边界本身不可见，给它描一圈边
    # 会让每个实心块多出一圈实线（实测与 ezdxf 渲染对不上）。
    fills = tile.fills_for(level) if hasattr(tile, "fills_for") else {}
    if fills:
        painter.setPen(Qt.PenStyle.NoPen)
        for style, path in fills.items():
            if not layer_visible(style) or path.isEmpty():
                continue
            rgb = resolve_style(style)[0]
            painter.setBrush(QColor(*rgb))
            painter.drawPath(path)
        painter.setBrush(Qt.BrushStyle.NoBrush)

    # ---- 尺寸够大的桶：画路径 ----
    for style, path in tile.merged_for(level).items():
        if not layer_visible(style):
            continue
        rgb, width, pattern = resolve_style(style)
        painter.setPen(_cached_pen(rgb, width, pattern))
        painter.drawPath(path)

    # ---- 亚像素桶：画点 ----
    for b in range(level):
        # 点集是**惰性**的：只有真要画点时才构造 QPolygonF
        # （构造 1722 个 QPointF 要 3.2ms，而放大视图下这些点根本不画）
        pts = tile.points_for(b) if hasattr(tile, "points_for") else tile.points[b]
        for style, poly in pts.items():
            if not layer_visible(style):
                continue
            rgb, _, _ = resolve_style(style)
            painter.setPen(_cached_pen(rgb, 1.0, ()))
            painter.drawPoints(poly)

    # ---- 文字：独立通道，drawText 直接画（不进 path） ----
    # 必须在 `resetTransform()` 之后画：`drawText` 的字号是**像素**单位，
    # 若留着世界变换，字形会被再缩放一次，而且 setPixelSize 的语义会变成
    # 「世界单位」——两处都错。所以先回到设备像素坐标系，自己算屏幕位置。
    texts = getattr(tile, "texts", None)
    if texts:
        painter.resetTransform()
        from . import text_layer

        def rgb_of(style):
            return resolve_style(style)[0]

        text_layer.draw_items(painter, texts, to_px, scale, rgb_of)

    painter.restore()


def rasterize(tile, left: float, top: float, scale: float, pw: int, ph: int,
              level: int, resolve_style, layer_visible,
              antialias: bool = True) -> RasterEntry:
    """把一块瓦片光栅化成透明底 QImage。

    Args:
        tile:          Tile（提供 buckets / points）
        left, top:     图像像素 (0,0) 左上角对应的世界坐标
                       （= camera.screen_to_world(dx0, dy0)）
        scale:         当前 px/world
        pw, ph:        图像像素尺寸（由「瓦片在屏幕上的整数像素跨度」决定）
        level:         尺寸级别（>= level 的桶画路径，< level 的画点）
        resolve_style: (style) -> (rgb, width_px, pattern_px)
        layer_visible: (style) -> bool
        antialias:     是否抗锯齿（光栅是一次性成本，通常保持开启）

    几何不做裁剪，越界的部分由像素缓冲自然丢弃。因此跨界线的 AA 覆盖率
    在相邻两块里都算得正确，贴图后严丝合缝又不重复混合。
    """
    pw = max(int(pw), 1)
    ph = max(int(ph), 1)

    im = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
    im.fill(QColor(0, 0, 0, 0))

    p = QPainter(im)
    # 图像像素 = 屏幕像素：device = ((wx - left) * scale, (top - wy) * scale)
    tr = QTransform()
    tr.scale(scale, -scale)
    tr.translate(-left, -top)

    def to_px(wx, wy, _l=left, _t=top, _s=scale):
        return (wx - _l) * _s, (_t - wy) * _s

    paint_tile(p, tile, tr, to_px, scale, level,
               resolve_style=resolve_style,
               layer_visible=layer_visible, antialias=antialias)
    p.end()

    return RasterEntry(
        image=im,
        x0=left, y0=top - ph / scale,
        x1=left + pw / scale, y1=top,
        scale=scale, level=level,
        nbytes=im.sizeInBytes(),
        phase=(0.0, 0.0),
    )


def make_pen(rgb, width: float, pattern: tuple[float, ...] = ()) -> QPen:
    """按样式构造 cosmetic 画笔（线宽与虚线都是屏幕空间）。"""
    pen = QPen(QColor(*rgb))
    pen.setCosmetic(True)
    pen.setWidthF(max(width, 0.5))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    if pattern:
        pen.setStyle(Qt.PenStyle.CustomDashLine)
        # dashPattern 的单位是「画笔宽度的倍数」
        w = max(width, 1.0)
        pen.setDashPattern([max(v / w, 0.1) for v in pattern])
    return pen


def make_point_pen(rgb) -> QPen:
    """亚像素点的专用画笔。

    宽度必须恰好 1.0：更宽会因 RoundCap 退化为填充圆，
    200k 点从 12ms 暴涨到 2400ms（tools/probe_penwidth.py 实测）。
    """
    pen = QPen(QColor(*rgb))
    pen.setCosmetic(True)
    pen.setWidthF(1.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    return pen


def blit(painter: QPainter, entry: RasterEntry, dx: int, dy: int) -> None:
    """把光栅块贴到屏幕整数像素 (dx, dy)。

    目标与图像尺寸严格相等，因此这是无重采样的纯拷贝：整数平移下
    合成结果与整幅直绘逐像素相同（tests/_probe_rasterfidelity.py 验证）。
    """
    painter.drawImage(QPointF(dx, dy), entry.image)
