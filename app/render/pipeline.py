"""渲染管线：瓦片预合并 + 亚像素点降级 + 尺寸分桶 LOD。

═══════════════════════════════════════════════════════════════════════
架构演进依据（tools/probe_*.py 实测）
═══════════════════════════════════════════════════════════════════════

旧方案「每帧逐实体装配」：2.6µs/实体 → 200k 需 520ms。已废弃。

M0 基准首次实测（tests/bench_m0.py，200k 实体）暴露出真正的瓶颈：
    装配 3.7ms  /  光栅化 116ms     ← 瓶颈在光栅化，不在装配
原因是缩小时所有实体都只有约 0.7px，却仍逐条描边整条路径。

关键实测（tools/probe_points.py、probe_lod2.py）：
    drawPoints  200k 点    12~17ms      ← 亚像素实体的成本下限
    drawPath    200k 实体  82~158ms
    drawPoints 宽度 2.0    2400ms       ← 圆帽退化成填充圆，必须锁死宽度 1.0
    QPolygonF(numpy)       不支持       ← 必须逐点 QPointF 构造，2.7µs/点

因此新架构：**尺寸分桶 → 小的画点，大的画路径**

    打开/编辑后  按 AABB 重叠分瓦片；瓦片内按样式合并 super-path，
                 同时把每个实体的包围盒中心收进「点集」
    每帧        选可见瓦片 → 按缩放选尺寸级别 L
                → 尺寸 ≥ L 的桶画路径（形状够大，需要真实几何）
                → 尺寸 < L 的桶画点  （亚像素，退化为中心像素，视觉无损）
    平移        可见瓦片集不变                    → 零重建
    缩放        瓦片不变，只是 L 变               → 零重建

为什么用**尺寸分桶**而不是累积 LOD 副本：
    累积级别要为每实体生成 4 份 path（4× 构建、2.2× 内存）。
    分桶每实体只生成 1 份 path + 1 个点，绘制时按级别取用。

尺寸梯子为什么取**实体尺寸的百分位**而不是瓦片边长的分数：
    旧实现 ladder = (0, ts/64, ts/16, ts/4) 时，200k 实体的尺寸集中在
    30~60 单位，而 ts=2000 → 阈值 (31.25, 125, 500)，几乎全落在同一桶，
    分桶完全失效（实测 level=1 只剔掉 34%）。按分布取 p50/p90/p99
    才能保证每个级别都切出有意义的一档。
═══════════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QPainterPath, QPolygonF, QTransform

from .. import config
from .backend import BatchKind, DrawBatch, FrameStats
from .builder import GeometryBuilder
from .camera import Camera
from .raster_cache import (RasterCache, blit, paint_tile, rasterize,
                           usable)
from .fast_geom import emit_entity

#: 尺寸桶数量（0 = 最小实体，3 = 最大实体）
LOD_BUCKETS = config.LOD_BUCKETS
#: 单个实体最多被复制到多少个瓦片（超出则归入「超大实体」，每帧必画）
_MAX_TILE_SPAN = config.TILE_MAX_SPAN


# ═══════════════════════════════════════════════════════════════════
# 瓦片
# ═══════════════════════════════════════════════════════════════════

def _dead_mask(doc, n: int) -> np.ndarray:
    """逻辑删除掩码：True 表示该行已删除（渲染/查询时应排除）。

    G3 的删除是逻辑删除（`Document._dead_rows`）：行还在列式数组里，
    但不再画、不再命中、保存时也不写出。物理删除会打乱所有行号，
    而撤销要能精确还原行号——逻辑删除让「撤销删除」只是清一个集合。

    真正的实现在 `Document.dead_mask()`：它带缓存，删除集不变时直接返回
    上一份数组。这里只保留一行转调，避免 `build()` 与 `rebuild_rows()`
    各建一份（早先 100k 删除时每次 2.9ms）。
    """
    fn = getattr(doc, "dead_mask", None)
    if fn is not None:
        return fn(n)
    # 兜底：不接受 `dead_mask` 的旧式文档对象（测试里的假 doc）。
    dead = doc.dead_rows
    if not dead:
        return np.zeros(n, dtype=bool)
    m = np.zeros(n, dtype=bool)
    idx = np.fromiter((r for r in dead if 0 <= r < n),
                      dtype=np.int64, count=len(dead))
    if idx.size:
        m[idx] = True
    return m


def _build_chunk(emit_into, rows: np.ndarray, b_arr: np.ndarray,
                 c_arr: np.ndarray, ld_arr: np.ndarray,
                 cx: np.ndarray, cy: np.ndarray,
                 emit_fill=None
                 ) -> tuple[dict[tuple, QPainterPath], dict[tuple, np.ndarray],
                            dict[tuple, QPainterPath]]:
    """把一批实体按 (档, 样式) 合成 path，并同时归集退化点坐标。

    返回 `({(档, 样式): path}, {(档, 样式): (N,2) 数组}, {(档,样式): 填充})`。

    两件事共用**一次** `lexsort`：分组键完全相同，分开做等于把同样的排序
    白算一遍（3386 个分片 × 一次 ≈ 68ms，全在一个 build 里）。

    `emit_into` 返回 False（空几何/未知类型）的实体不进点集——否则缩小时
    会看到一堆没有实际图形的杂点。

    `emit_fill` 是**填充通道**：实心 HATCH 只有填充没有描边，混进 `out`
    会被当描边画（一圈轮廓、中间空着），而让整条 path 带画刷又会把所有
    闭合多段线填实。所以填充独占一份 path，光栅时先用画刷画它。
    填充写入也算「有几何」，否则缩小视图里实心填充会整体消失。
    """
    out: dict[tuple, QPainterPath] = {}
    pts: dict[tuple, np.ndarray] = {}
    fills: dict[tuple, QPainterPath] = {}
    n = int(rows.size)
    if n == 0:
        return out, pts, fills

    order = np.lexsort((ld_arr, c_arr, b_arr))
    bs, cs, ls = b_arr[order], c_arr[order], ld_arr[order]
    if n > 1:
        cut = np.flatnonzero((bs[1:] != bs[:-1])
                             | (cs[1:] != cs[:-1])
                             | (ls[1:] != ls[:-1])) + 1
    else:
        cut = np.empty(0, dtype=np.int64)
    starts = np.concatenate(([0], cut)).tolist()
    ends = np.concatenate((cut, [n])).tolist()

    srt_rows = rows[order]
    xs, ys = cx[order], cy[order]
    for i0, i1 in zip(starts, ends):
        key = (int(bs[i0]), (int(cs[i0]), int(ls[i0])))
        bp = QPainterPath()
        fp = QPainterPath() if emit_fill is not None else None
        keep: list[int] = []
        for pos in range(i0, i1):
            r = int(srt_rows[pos])
            wrote = emit_into(bp, r)
            if fp is not None and emit_fill(fp, r):
                wrote = True
            if wrote:
                keep.append(pos)
        if not bp.isEmpty():
            out[key] = bp
        if fp is not None and not fp.isEmpty():
            fills[key] = fp
        if keep:
            k = np.asarray(keep, dtype=np.int64)
            pts[key] = np.stack([xs[k], ys[k]], axis=1)
    return out, pts, fills


def _collect_texts(text_item_of, rows: np.ndarray,
                   kinds: np.ndarray | None) -> list:
    """从一批行里挑出文字行，返回 `[(行号, TextItem), ...]`。

    必须连行号一起返回：分片号是 `row % cn`，调用方要靠行号定位条目
    属于哪一片；而 `text_item_of` 对空文本会返回 None，不能按下标配对。

    先用 numpy 掩码筛出 `kind == 5` 的行，再对这批行做 Python 循环：
    200k 图纸里文字通常只占几个百分点，逐行调用 `text_item_of` 会让
    全量构建多付 200k 次函数调用（实测 ~35ms）。掩码筛选是 0.2ms。
    """
    if rows.size == 0:
        return []
    if kinds is None:
        # 慢路径：没有类型码数组，直接扫这批行（瓦片成员通常几百个）
        sel = rows
    else:
        # 5 = TEXT/MTEXT/ATTRIB；KIND_SUB 里也可能藏文字（标注的尺寸
        # 数字、块内文字）。早先只筛 5，于是每条标注的尺寸数字都被
        # 静默丢掉——画面上只剩尺寸线，没有数字。
        k = np.asarray(kinds[rows])
        sel = rows[(k == 5) | (k == KIND_SUB)]
    if sel.size == 0:
        return []
    out = []
    for r in sel.tolist():
        got = text_item_of(r)
        if not got:
            continue
        # 一行可能有多条文字（标注 = 尺寸数字 + 编号；块内含多条文字）。
        # 统一按 list 处理，调用方不必关心「是一条还是多条」。
        if isinstance(got, list):
            for it in got:
                out.append((r, it))
        else:
            out.append((r, got))
    return out


def _merge_chunks(tile) -> None:
    """把 `tile.chunks` / `chunk_pts` 合并成 `buckets` / `pts_flat`。

    合并比重算便宜两个数量级（26 次 addPath 0.027ms vs 重算 1722 条
    几何 11.5ms），所以每次增量重填都整体重合并，不做「局部替换」——
    后者要维护「哪一段属于哪个分片」的偏移，一旦错位就是错画。
    """
    merged: list[dict[tuple, QPainterPath]] = [dict()
                                               for _ in range(LOD_BUCKETS)]
    flat: dict[tuple, np.ndarray] = {}
    for pths, pts in zip(tile.chunks or (), tile.chunk_pts or ()):
        for (b, style), pth in pths.items():
            cur = merged[b].get(style)
            if cur is None:
                merged[b][style] = QPainterPath(pth)
            else:
                cur.addPath(pth)
        for key, arr in pts.items():
            acc = flat.get(key)
            flat[key] = arr if acc is None else np.concatenate((acc, arr))

    for b in range(LOD_BUCKETS):
        tile.buckets[b].clear()
        tile.buckets[b].update(merged[b])
        tile.points[b].clear()
    tile.pts_flat = flat

    # 填充分片同样合并。填充是**覆盖**而不是描边，所以合并时必须保留
    # 每条子路径的绕向与闭合标记（addPath 原样搬运，不能化简）。
    if tile.fill_chunks is not None:
        accf: dict[tuple, QPainterPath] = {}
        for d in tile.fill_chunks:
            if not d:
                continue
            for key, pth in d.items():
                cur = accf.get(key)
                if cur is None:
                    accf[key] = QPainterPath(pth)
                else:
                    cur.addPath(pth)
        tile.fills = accf
        for fb in tile.fill_buckets:
            fb.clear()
        for (b, style), pth in accf.items():
            if 0 <= b < LOD_BUCKETS:
                tile.fill_buckets[b][style] = pth

    # 文字分片同样合并。顺序无要求（各条独立绘制），但仍按片序拼，
    # 便于调试时「第几片出问题」能对上。
    if tile.text_chunks is not None:
        acc: list = []
        for lst in tile.text_chunks:
            if lst:
                acc.extend(lst)
        tile.texts = acc
    tile.pts_built.clear()      # 点集惰性重建（缩小时才需要）
    tile.invalidate()           # merged_for 缓存已过期


#: 单块瓦片光栅的屏幕边长上限（像素）。超过就改成**直绘**，不建离屏图。
#: 1024px → 单块最多 1Mpx = 4MB，与 RASTER_CACHE_BYTES=192MB 相比有
#: 足够余量让整屏（约 6 块）常驻；再大就会出现「单张图撑爆缓存 →
#: 每帧重光栅」的塌陷（实测 100 倍时一帧 123.8ms、常驻 0 块）。
_MAX_RASTER_PX = 1024


def _chunk_count(n: int) -> int:
    """一块瓦片切成几片：目标 64 个成员/片，最多 32 片。

    片数太少 → 单片要重算的实体多（64→0.43ms 是实测拐点）；
    片数太多 → 合并时 addPath 次数与 dict 数量线性增长。
    """
    if n < 128:
        return 1
    return max(4, min(32, n // 64))


@dataclass(slots=True)
class Tile:
    """一个空间瓦片的预合并几何。

    buckets[i] : {样式键: QPainterPath}  装世界尺寸落在第 i 档的实体
    points[i]  : {样式键: QPolygonF}     同一批实体的包围盒中心（缩小时用）
    primary_counts : {样式键: 实体数}     主归属本瓦片的实体计数（用于统计）
    rows       : 引用本瓦片的实体行号（跨瓦片实体会有重复）
    """

    tx: int
    ty: int
    buckets: list[dict[tuple, QPainterPath]] = field(
        default_factory=lambda: [dict() for _ in range(LOD_BUCKETS)])
    points: list[dict[tuple, QPolygonF]] = field(
        default_factory=lambda: [dict() for _ in range(LOD_BUCKETS)])
    primary_counts: dict[tuple, int] = field(default_factory=dict)
    rows: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int64))
    #: 构建期临时收集点坐标，最后统一转 QPolygonF（构造很贵）
    pt_tmp: dict[tuple, list] = field(default_factory=dict)
    merged_level: int = -1
    merged: dict[tuple, QPainterPath] = field(default_factory=dict)
    #: 几何分片：`chunks[i]` 是第 i 片的 {(档, 样式): path}。
    #: 存在的唯一理由是**增量重填**：一块瓦片有 1700 个成员时，为了换掉
    #: 其中 1 条线就重算全部 1700 条几何要 11.5ms（P6 预算的三分之一）。
    #: 分片后只需重算脏行所在的那一片（约 64 条，0.4ms），再把 27 片
    #: 合并回 `buckets`——合并 27 次 addPath 实测 0.027ms，几乎免费。
    #:
    #: 片号取 `row % chunk_n`（不是「第 i 个成员 belong 到第 i//64 片」）：
    #: 后者一旦成员数组增删一个元素，后面所有片的内容都会错位，等于全废。
    #: 取模只让脏行自己那一片失效。
    chunks: list[dict[tuple, QPainterPath]] | None = None
    #: 与 `chunks` 同构的点集坐标（每片每样式一个 (N,2) float64）。
    #: 存裸数组而不是 QPolygonF：合并时 `np.concatenate` 是 0.05ms，
    #: 而 QPolygonF 走 `a + b` 拼接 600 点就要 2.2ms。
    chunk_pts: list[dict[tuple, np.ndarray]] | None = None
    #: 分片数（0 表示未分片，只能用全量重填）
    chunk_n: int = 0
    #: 退化点集的平面存储：{(档, 样式): (N,2) float64}。
    #: 存裸数组而不是 QPolygonF —— 增量重填时合并只要 0.05ms 的
    #: `np.concatenate`，而拼接两个 QPolygonF（600 点）要 2.2ms。
    pts_flat: dict[tuple, np.ndarray] = field(default_factory=dict)
    #: 已物化成 QPolygonF 的档号（见 `points_for`）
    pts_built: set[int] = field(default_factory=set)
    #: 文字项（`text_layer.TextItem`）。**不入 path**：字形轮廓会让
    #: 瓦片构建与光栅都慢 4 倍（见 text_layer 文档串），改为光栅期
    #: 用 drawText 画。同样分片，理由与几何分片相同（增量重填）。
    texts: list = field(default_factory=list)
    #: 分片后的文字项：`text_chunks[i]` 是第 i 片的 TextItem 列表
    text_chunks: list | None = None
    #: 填充（实心 HATCH）。键与 `buckets` 相同：(档, 样式) → 可填充 path。
    #: 必须与描边分开：见 `_build_chunk` 文档串。
    #:
    #: 这里是**按档分桶**的扁平列表，与 `buckets` 同构；`fills_for()` 才是
    #: 实际取用的入口。分成两层的理由和描边一样：档位随缩放变化，只有
    #: 「尺寸够大」的桶才配实心，否则缩小后被几十个色块糊死。
    fill_buckets: list[dict[tuple, QPainterPath]] = field(
        default_factory=lambda: [dict() for _ in range(LOD_BUCKETS)])
    merged_fill: dict[tuple, QPainterPath] = field(default_factory=dict)
    merged_fill_level: int = -1
    #: `_merge_chunks` 的产物（分片合并后）。每档的填充最终搬进
    #: `fill_buckets`，这个属性只作中转，避免重复分配。
    fills: dict[tuple, QPainterPath] = field(default_factory=dict)
    #: 分片后的填充：`fill_chunks[i]` 是第 i 片的 {(档, 样式): path}
    fill_chunks: list | None = None

    @property
    def n_entities(self) -> int:
        return int(sum(self.primary_counts.values()))

    def merged_for(self, level: int) -> dict[tuple, QPainterPath]:
        """合并 level..LOD_BUCKETS-1 各桶的路径，返回 {样式: path}（惰性）。"""
        if self.merged_level == level:
            return self.merged

        # 只有一个桶有内容时直接复用原 path，避免无谓的 addPath 拷贝
        present = [i for i in range(level, LOD_BUCKETS) if self.buckets[i]]
        if len(present) <= 1:
            out = dict(self.buckets[present[0]]) if present else {}
            self.merged = out
            self.merged_level = level
            return out

        out: dict[tuple, QPainterPath] = {}
        for i in present:
            for style, path in self.buckets[i].items():
                cur = out.get(style)
                if cur is None:
                    out[style] = path
                else:
                    acc = QPainterPath(cur)
                    acc.addPath(path)
                    out[style] = acc
        self.merged = out
        self.merged_level = level
        return out

    def finalize(self) -> None:
        """把构建期收集的点坐标转成 QPolygonF。"""
        for (b, style), pts in self.pt_tmp.items():
            self.points[b][style] = QPolygonF(
                [QPointF(x, y) for x, y in pts])
        self.pt_tmp.clear()

    def fills_for(self, level: int) -> dict[tuple, QPainterPath]:
        """按 level 合并填充（与 `merged_for` 同语义）。

        填充只在档位够大时画：缩小时一坨几十像素的实心色块比画轮廓
        更糊。这里与描边的降级阈值一致（`level > b` 视为亚像素）。
        """
        if self.merged_fill_level == level:
            return self.merged_fill
        out: dict[tuple, QPainterPath] = {}
        for b in range(level, LOD_BUCKETS):
            d = self.fill_buckets
            if not d or b >= len(d):
                continue
            for style, pth in d[b].items():
                cur = out.get(style)
                if cur is None:
                    out[style] = pth
                else:
                    acc = QPainterPath(cur)
                    acc.addPath(pth)
                    out[style] = acc
        self.merged_fill = out
        self.merged_fill_level = level
        return out

    def invalidate(self) -> None:
        self.merged_level = -1
        self.merged.clear()
        self.merged_fill_level = -1
        self.merged_fill.clear()

    def drop_chunks(self) -> None:
        """分片失效（成员变了 / 换文档）：退回全量重填。"""
        self.chunks = None
        self.chunk_pts = None
        self.text_chunks = None
        self.fill_chunks = None
        self.fills.clear()
        self.chunk_n = 0

    def points_for(self, b: int) -> dict[tuple, QPolygonF]:
        """取第 b 档的退化点集（惰性构造）。

        点集只在**缩小时**才被画到（`level > b`）。构造 1722 个 QPointF
        要 3.2ms，而单实体编辑的预算只有 30ms——没有理由在每次编辑后
        都付这笔钱，等真要画点的时候再付。
        """
        if b in self.pts_built:
            return self.points[b]
        if not self.pts_flat:
            # 全量 build() 走的是 `_fill_points`，已经把 QPolygonF 直接填进
            # `points` 了，只是没登记 `pts_built`。这里直接认账，别清空它
            # ——否则「打开文件后缩小视图」会一点都画不出来。
            self.pts_built.add(b)
            return self.points[b]
        d = self.points[b]
        d.clear()
        for (bb, style), arr in self.pts_flat.items():
            if bb != b or arr.size == 0:
                continue
            d[style] = QPolygonF(
                [QPointF(float(x), float(y)) for x, y in arr.tolist()])
        self.pts_built.add(b)
        return d


def _fill_points(tiles, has_geom: np.ndarray, bucket_idx: np.ndarray,
                 style_id: np.ndarray, cxs: np.ndarray, cys: np.ndarray,
                 ny_enc: int) -> None:
    """按 (档, 样式) 分组，一次性构造各瓦片的退化点集。

    构建期逐实体 `pt_tmp.setdefault((b, style), []).append((x, y))` 会为
    每个实体分配一个元组并做一次嵌套 dict 查找（200k 实测 ~450ms）。
    这里改为每条瓦片做一次 `np.argsort` 分组：降采样退化点只在缩小时
    才会被画到，组内顺序无关紧要，因此排序代价换来的是零元组分配 ——
    每组只做一次切片 + `QPolygonF` 构造。

    与旧实现语义一致：实体对本瓦片有几何（`has_geom`）就贡献一个点，
    跨瓦片的实体会在每个重叠瓦片里各贡献一次。
    """
    for tile in tiles:
        rows = tile.rows
        if rows.size == 0:
            continue
        ok = has_geom[rows]
        if not ok.any():
            continue
        rows = rows[ok]
        bs = bucket_idx[rows].astype(np.int64)
        st = style_id[rows]
        # (档, 样式) 打包成一个整数键，排序后相同键必然相邻
        pk = (bs << 32) | (st & 0xFFFFFFFF)
        o = np.argsort(pk, kind="stable")
        rows, bs, pk = rows[o], bs[o], pk[o]
        st = st[o]
        splits = np.flatnonzero(np.diff(pk)) + 1
        starts = np.r_[0, splits].tolist()
        ends = np.r_[splits, pk.size].tolist()
        for a, e in zip(starts, ends):
            r = rows[a:e].tolist()
            b = int(bs[a])
            style = (int(st[a] >> 32), int(st[a] & 0xFFFFFFFF))
            tile.points[b][style] = QPolygonF(
                [QPointF(cxs[i], cys[i]) for i in r])


class TileGrid:
    """空间瓦片网格。"""

    def __init__(self) -> None:
        self.tile_size = 1.0
        self.nx = 1
        self.ny = 1
        self.tiles: dict[tuple[int, int], Tile] = {}
        #: 跨度过大无法分摊的实体（每帧必画，数量应极少）
        self.oversized: Tile = Tile(tx=-1, ty=-1)
        self.entity_to_tile: dict[int, tuple[int, int]] = {}
        #: 尺寸桶下界（第 i 桶的起始世界尺寸）
        self.ladder: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0)
        #: 反向索引：(行号, 瓦片平铺码) 按行号排序的 CSR。
        #: `_pair_off[r] .. _pair_off[r+1]` 是行 r 所在的所有瓦片。
        #: 没有它就只能「扫遍所有瓦片的 rows」去找一个实体的旧位置，
        #: 200k/176 瓦片实测 90ms/次编辑——画 100 个图形要 9 秒。
        self._pair_off = np.zeros(1, dtype=np.int64)
        self._pair_flat = np.zeros(0, dtype=np.int64)
        self._ny_enc = 1
        #: 最近一次 `rebuild_rows` 重填过的瓦片键（供精确失效光栅）
        self.last_rebuilt: set[tuple[int, int]] = set()
        self.build_ms = 0.0
        self.points_ms = 0.0
        self._tx0 = 0
        self._ty0 = 0
        #: 尺寸桶号（每实体一档）。`build()` 时整体赋值，追加后由
        #: `sync_buckets()` 只补尾部——全量重算要走 searchsorted 200k。
        self._bucket_of: np.ndarray | None = None
        #: 类型码数组（每实体一码），同样支持 `sync_kinds()` 增量补齐。
        self._kind_arr: np.ndarray | None = None
        #: `build()` 安装的发射器闭包（供 `_refill_tiles` 复用）
        self._emit_into = None
        self._doc_ref = None

    # ------------------------------------------------------------ 配置

    def configure(self, bounds: tuple[float, float, float, float],
                  n_entities: int, target_per_tile: int = 400) -> None:
        """按图纸尺寸与实体数选瓦片边长。

        实测依据（tools/probe_tile.py）：
            tile 太小 → 每帧 path 数量爆炸，反而更慢
            tile 太大 → 放大后单瓦片内几何过多，无法裁剪（24.8ms vs 2.2ms）
        因此按「单瓦片平均实体数」推算：side = sqrt(面积 / 瓦片数)。
        """
        xmin, ymin, xmax, ymax = bounds
        w = max(xmax - xmin, 1e-9)
        h = max(ymax - ymin, 1e-9)
        n = max(int(n_entities), 1)

        # 轴退化（所有实体共线，如一张只有水平线的小图）会让 min(w,h)=0，
        # 此时 `min(w,h)/8` 与 `sqrt(w*h/n)` 都退化为 0 → 瓦片边长 0.001，
        # 相机视口里一块瓦片都命中不到，画面全空。
        # 用长边作为退化方向的替代尺度，保证瓦片仍是「可见图纸的一块」。
        span = max(w, h)
        if min(w, h) < span * 1e-6:
            w = h = span

        n_tiles = max(4, n // max(int(target_per_tile), 1))
        side = math.sqrt(w * h / n_tiles)
        side = max(side, min(w, h) / 8.0)
        side = min(side, max(w, h))

        self.tile_size = _nice_step(side)
        if self.tile_size <= 0:
            self.tile_size = max(span / 4.0, 1e-9)
        self._tx0 = int(math.floor(xmin / self.tile_size))
        self._ty0 = int(math.floor(ymin / self.tile_size))
        self.nx = max(1, int(math.ceil(w / self.tile_size)))
        self.ny = max(1, int(math.ceil(h / self.tile_size)))
        # 允许实体"溢出"到图纸外侧一圈瓦片：落在图纸边界上的线，
        # 其描边有半像素在边界外，这半像素必须由外圈瓦片承担，
        # 否则会被瓦片裁剪框切掉（线条显示成半条）。
        self._pad = 1
        #: 瓦片键范围（含外圈）
        self.tx_min = self._tx0 - self._pad
        self.ty_min = self._ty0 - self._pad
        self.tx_max = self._tx0 + self.nx + self._pad
        self.ty_max = self._ty0 + self.ny + self._pad

    def visible_keys(self, cam_rect: tuple[float, float, float, float],
                     prefetch: float = 0.0) -> list[tuple[int, int]]:
        """与相机矩形相交的瓦片键，可按比例外扩预取。"""
        xmin, ymin, xmax, ymax = cam_rect
        if prefetch > 0:
            mx = (xmax - xmin) * prefetch
            my = (ymax - ymin) * prefetch
            xmin -= mx; xmax += mx; ymin -= my; ymax += my
        ts = self.tile_size
        tx0 = int(math.floor(xmin / ts))
        tx1 = int(math.floor(xmax / ts))
        ty0 = int(math.floor(ymin / ts))
        ty1 = int(math.floor(ymax / ts))
        return self._keys_in_range(tx0, tx1, ty0, ty1)

    def _keys_in_range(self, tx0: int, tx1: int, ty0: int, ty1: int) -> list[tuple[int, int]]:
        """范围内的瓦片（按范围与瓦片总数择小者遍历）。"""
        nx = max(0, tx1 - tx0 + 1)
        ny = max(0, ty1 - ty0 + 1)
        if nx * ny <= len(self.tiles):
            out = []
            tiles = self.tiles
            for tx in range(tx0, tx1 + 1):
                for ty in range(ty0, ty1 + 1):
                    if (tx, ty) in tiles:
                        out.append((tx, ty))
            return out
        return [(tx, ty) for (tx, ty) in self.tiles
                if tx0 <= tx <= tx1 and ty0 <= ty <= ty1]

    # ------------------------------------------------------------ 构建

    def build(self, doc, builder: GeometryBuilder, progress=None) -> None:
        """重建全部瓦片。每个实体的路径只生成一次，另收一份中心点。"""
        t0 = time.perf_counter()
        self.tiles.clear()
        self.entity_to_tile.clear()
        self.oversized = Tile(tx=-1, ty=-1)

        reg = doc.registry
        n = len(reg)
        if n == 0:
            self.build_ms = self.points_ms = 0.0
            return

        self.configure(doc.bounds(), n)
        ts = self.tile_size
        # 编码原点外扩 pad 圈：实体可以溢出到图纸外侧（见 configure 的 _pad）。
        # 局部坐标必须是**非负**的，否则 flat = tx*ny + ty 的除法/取模在负值上
        # 会绕回到错误的瓦片（实测出现 (-2,3)、(1,3) 这类不存在的键）。
        pad = self._pad
        tx0g = self._tx0 - pad
        ty0g = self._ty0 - pad
        nx_enc = self.nx + 2 * pad + 1
        ny_enc = self.ny + 2 * pad + 1

        aabb = reg.aabb
        # 已逻辑删除的实体：把 AABB 置空（不参与任何瓦片），避免它们
        # 继续被画出来。置成 (inf,inf,-inf,-inf) 而不是过滤掉数组，
        # 是为了保持行号与 registry 一一对应（撤销时按行号恢复）。
        dead = _dead_mask(doc, n)
        if dead.any():
            aabb = aabb.copy()
            aabb[dead] = (np.inf, np.inf, -np.inf, -np.inf)
        ext = np.hypot(aabb[:, 2] - aabb[:, 0], aabb[:, 3] - aabb[:, 1])
        ext = np.where(np.isfinite(ext), ext, 0.0)
        self.ladder = _make_ladder(ext)
        bucket_idx = np.searchsorted(np.array(self.ladder[1:]), ext, side="right")

        # ---------- 实体 → 瓦片（按 AABB 重叠，向量化） ----------
        # AABB 外扩 tile/64：笔宽的一半可能越出实体包围盒（一条恰好在图纸
        # 边界上的线，其描边有 0.5px 落在边界外）。若不外扩，这半个笔宽
        # 落在"没有瓦片"的空白里，会被瓦片裁剪框切掉，线条显示成半条。
        # 外扩量取瓦片边长的 1/64：瓦片在屏幕上约 500px 时相当于 8px，
        # 足够覆盖任何常用线宽；过度包含只是轻微重复，裁剪框保证不出错。
        bleed = ts / 64.0
        i_tx0 = np.floor((aabb[:, 0] - bleed) / ts).astype(np.int64)
        i_tx1 = np.floor((aabb[:, 2] + bleed) / ts).astype(np.int64)
        i_ty0 = np.floor((aabb[:, 1] - bleed) / ts).astype(np.int64)
        i_ty1 = np.floor((aabb[:, 3] + bleed) / ts).astype(np.int64)

        span_x = i_tx1 - i_tx0 + 1
        span_y = i_ty1 - i_ty0 + 1
        counts = span_x * span_y
        # 超出编码范围（远在图纸外）的实体也走 oversized，避免越界索引
        outside = ((i_tx0 < tx0g) | (i_tx1 >= tx0g + nx_enc)
                   | (i_ty0 < ty0g) | (i_ty1 >= ty0g + ny_enc))
        big = (counts > _MAX_TILE_SPAN) | outside
        counts = np.where(big, 0, counts)

        # 中心瓦片：实体的"主归属"，用于统计与增量失效
        cx_idx = np.floor((aabb[:, 0] + aabb[:, 2]) * 0.5 / ts).astype(np.int64)
        cy_idx = np.floor((aabb[:, 1] + aabb[:, 3]) * 0.5 / ts).astype(np.int64)
        cx_idx = np.clip(cx_idx, tx0g, tx0g + nx_enc - 1)
        cy_idx = np.clip(cy_idx, ty0g, ty0g + ny_enc - 1)
        own_flat = (cx_idx - tx0g) * ny_enc + (cy_idx - ty0g)
        own_flat = np.where(big, -1, own_flat)

        # 复制到所有相交瓦片，但**每个实体在每档桶里只出现一次**：
        # 用 "首个相交瓦片" 存几何、其余瓦片存引用会造成重复绘制；
        # 这里选择"按 AABB 相交复制"，因为平移时只要瓦片可见就必须有几何。
        # 重复绘制被瓦片裁剪框消除，但统计必须用 own_flat。
        rows_rep = np.repeat(np.arange(n, dtype=np.int64), counts)
        # 瓦片号 → Tile 的映射，供下面的主归属计数复用（`rows_rep` 为空时
        # 也要存在，否则 `.get()` 会 NameError）。
        flat_to_tile: dict[int, Tile] = {}
        if rows_rep.size:
            starts = np.cumsum(counts) - counts
            local = (np.arange(rows_rep.size, dtype=np.int64)
                     - np.repeat(starts, counts))
            lx = local % span_x[rows_rep]
            ly = local // span_x[rows_rep]
            flat = ((i_tx0[rows_rep] + lx - tx0g) * ny_enc +
                    (i_ty0[rows_rep] + ly - ty0g))
            order = np.argsort(flat, kind="stable")
            flat = flat[order]
            rows_rep = rows_rep[order]

            uniq, first = np.unique(flat, return_index=True)
            cuts = np.append(first, flat.size)
            keys_list = []
            for gi, k in enumerate(uniq.tolist()):
                s, e = int(cuts[gi]), int(cuts[gi + 1])
                key = (int(k // ny_enc + tx0g), int(k % ny_enc + ty0g))
                tile = Tile(tx=key[0], ty=key[1])
                tile.rows = rows_rep[s:e]
                self.tiles[key] = tile
                flat_to_tile[int(k)] = tile
                keys_list.append(key)
            # ═══ 实体 → 主瓦片映射：批量填，不逐行 dict 写 ═══
            # 原先 `for r in tile.rows.tolist(): entity_to_tile[r] = key`
            # 是 200k 次 Python 循环（实测 38ms），而 dict 插入本身
            # 只占其中约 1/3，剩下全是循环与元组重复构造。这里把
            # 「每行属于哪个瓦片」算成一个 numpy 索引（C 层），再用
            # 一次 `dict(zip(...))` 建表。
            if uniq.size:
                per_row = np.repeat(np.arange(uniq.size, dtype=np.int64),
                                    np.diff(cuts))
                key_arr = np.empty(uniq.size, dtype=object)
                key_arr[:] = keys_list
                self.entity_to_tile = dict(
                    zip(rows_rep.tolist(), key_arr[per_row].tolist()))

        # ---------- 主归属计数（实体可能被复制到多个瓦片，统计不能重复） ----------
        big_rows = np.nonzero(big)[0]
        style_of = (reg.colors.astype(np.int64) << 32) | reg.layer_ids.astype(np.int64)
        # ═══ 一次分组算完所有瓦片的计数，不逐瓦片跑 200k 比较 ═══
        # 原先 `for tile: sel = own_keys == k` 是 176 次 × 200k 元素布尔
        # 与（实测 39ms）。这里把 (主瓦片号, 样式) 打成一个整数键，
        # 一次 `np.unique(return_counts)` 就得出全部 (tile, style, count)。
        #
        # 打包位宽：style_of = (color << 32) | layer_id，color ≤ 256
        # （最大 2^8），所以 style_of < 2^41；主瓦片号 < 2^23（编码网格
        # 只有几百格）。`(own << 41) | style` 在 int64 里不会溢出。
        valid = own_flat >= 0
        if valid.any():
            ow = own_flat[valid].astype(np.int64)
            packed = (ow << 41) | style_of[valid]
            comb, cnts = np.unique(packed, return_counts=True)
            for cc, cn_ in zip(comb.tolist(), cnts.tolist()):
                k = int(cc >> 41)
                st = int(cc & ((1 << 41) - 1))
                tile = flat_to_tile.get(k)
                if tile is None:
                    continue
                tile.primary_counts[(int(st >> 32),
                                     int(st & 0xFFFFFFFF))] = int(cn_)

        # ---------- 生成几何（每实体一次） ----------
        builder.set_scale(1.0)      # 世界坐标几何，与缩放无关
        layer_ids = reg.layer_ids
        colors = reg.colors
        handle_of = reg.handle_of
        # 快速路径：直接从列式数组建几何（省掉 ezdxf 属性访问，实测 3.4×）
        F = getattr(doc, "fast", None)
        fast_kind = None
        if F is not None:
            # P-2b：凸度控制点与视口无关，整张图只算一次。放在 build()
            # 而不是解析期，是为了让编辑后的全量重建能自然重算（增量
            # 重填由 `TileGrid.rebuild_rows` 把缓存置 None 回退解析式）。
            from ..render.fast_geom import (build_bulge_cache,
                                            build_sub_bulge_cache)
            build_bulge_cache(F)
            if getattr(F, "sub", None) is not None:
                build_sub_bulge_cache(F.sub)
            # 复用 `sync_kinds` 的增量缓存：它会在追加实体后只补尾部，
            # 而不是每帧全量重算 47ms。
            self.sync_kinds(doc)
            fast_kind = self._kind_arr
        get_entity = doc.get_entity if fast_kind is None else None
        geom_to_path = doc.geom_to_path if fast_kind is None else None

        # 直接写进目标 path，而不是「新建 path + addPath」：
        # 200k 实体实测省掉 200k 次 `QPainterPath()` 构造与 200k 次
        # `addPath` 深拷贝（约 400ms）。`emit_entity` 本身也是按这个
        # 前提设计的（见 fast_geom 文档串）。
        from ..render.fast_geom import text_path
        from ..render.fast_sub import emit_sub_row
        from ..render.fast_sub import SUB_FILL as _SUB_FILL
        from ..render.text_layer import plain_text

        def emit_into(dest: QPainterPath, r: int) -> bool:
            """把实体 r 的几何追加到 dest。返回是否写入了内容。"""
            if kind_l is not None:
                # `kind_l` 是 build() 当时的快照。增量重填会遇到构建之后
                # 才追加的行，必须回退到（已被 `sync_kinds` 补齐的）数组。
                # 注意 `kind_l` 在本函数定义**之后**才赋值：闭包按调用时
                # 取值（emit_into 全部在赋值之后才被调用），所以安全。
                if r < len(kind_l):
                    k = kind_l[r]
                else:
                    ka = self._kind_arr
                    k = int(ka[r]) if ka is not None and r < ka.size else -1
                if k < 0:
                    return False
                if k == 5:
                    # 文字走独立通道（光栅期 drawText），不再往 path 里
                    # 放占位矩形——否则字形和方框会同时出现。
                    # 返回 False 让 `_build_chunk` 不把它算进点集：
                    # 缩小时该瓦片的文字会退化成灰点，但文字项本身
                    # 仍在 `tile.texts` 里，只要字号过阈值就会画出来。
                    return False
                if k == KIND_SUB:                # 复合实体：读子图元表
                    S = F.sub
                    if S is None:
                        return False
                    a, b = S.spans(r)
                    if b <= a:
                        return False
                    return emit_sub_row(dest, S, a, b)
                return emit_entity(dest, F, r, k)
            ent = get_entity(handle_of(r))
            if ent is None:
                return False
            try:
                # 慢路径的文字同样不进 path：`geom_to_path` 对 TEXT
                # 返回的是包围盒占位矩形，画出来就与快路径的字形叠加，
                # 变成「方框里套字」。文字统一由 `tile.texts` + drawText 画。
                if ent.dxftype() in ("TEXT", "MTEXT", "ATTRIB"):
                    return False
                p = geom_to_path(ent, builder)
            except Exception:
                return False
            if p is None or p.isEmpty():
                return False
            dest.addPath(p)
            return True

        def emit_fill_into(dest: QPainterPath, r: int) -> bool:
            """第 r 行若是**实心填充**，把可填充路径写进 dest。返回是否写入。

            与 `emit_into` 分开的理由见 `_build_chunk`：填充必须落在独立
            的 path 上，否则「一画刷就把所有闭合多段线填实」。

            快慢两条路径都要实现同样的事，否则 G1 的逐像素审计会因为
            「快速路径有实心块、慢路径只有轮廓」而失败。
            """
            if kind_l is not None:
                if r < len(kind_l):
                    k = kind_l[r]
                else:
                    ka = self._kind_arr
                    k = int(ka[r]) if ka is not None and r < ka.size else -1
                if k != KIND_SUB:
                    return False
                S = F.sub
                if S is None:
                    return False
                a, b = S.spans(r)
                if b <= a:
                    return False
                from ..render.fast_sub import emit_sub_fill
                return emit_sub_fill(dest, S, a, b)

            ent = get_entity(handle_of(r))
            if ent is None:
                return False
            try:
                if ent.dxftype() != "HATCH" or not ent.dxf.solid_fill:
                    return False
                # 与 `_hatch_to_path` 的边界解析完全一致，只是这里单独
                # 返回给填充通道（慢路径的描边仍然不画边界，见那边注释）。
                from ezdxf.path import from_hatch_boundary_path

                ocs = ent.ocs()
                elev = (ent.dxf.elevation.z
                        if ent.dxf.hasattr("elevation") else 0.0)
                wrote = False
                for bp in ent.paths:
                    p = from_hatch_boundary_path(bp, ocs=ocs, elevation=elev)
                    pts = [(v.x, v.y) for v in p.flattening(0.05)]
                    if len(pts) < 3:
                        continue
                    dest.moveTo(*pts[0])
                    for x, y in pts[1:]:
                        dest.lineTo(x, y)
                    dest.closeSubpath()
                    wrote = True
                return wrote
            except Exception:
                return False

        def text_item_of(r: int):
            """第 r 行若是文字，返回 TextItem；否则 None。

            文字**不进 path**（理由见 text_layer 文档串）。这里只做
            「列式数组 → TextItem」的转换，真正的绘制在光栅期。

            必须挂成闭包而不是独立函数：`_refill_tiles` 复用同一份实现，
            否则全量构建与增量重填会分叉（症状是「编辑后某条文字变了样」）。
            """
            from ..render.text_layer import (item_for_mtext, item_for_text,
                                             item_from_entity,
                                             items_from_tree)
            from ..render.font_resolve import family_for_doc

            def family_of(r: int) -> str:
                h = handle_of(r) if handle_of else ""
                try:
                    h = str(h).strip("\0 ")
                except Exception:
                    h = ""
                return family_for_doc(doc, h)

            if kind_l is None or F is None:
                # 慢路径（Document.open）：直接从 ezdxf 实体取文字属性。
                # 两条路径必须给出相同的 TextItem，否则 G1 的逐像素审计
                # 会出现「快慢路径文字错位」，而那正是它要抓的东西。
                ent = doc.get_entity(handle_of(r)) if handle_of else None
                if ent is None:
                    return None
                style = (color_l[r], layer_l[r])
                fam = family_of(r)
                t = ent.dxftype()
                if t in ("DIMENSION", "INSERT"):
                    # 标注的尺寸数字、块内文字都在子实体里。与快路径
                    # （展开期写成 SUB_TXT）必须给出同一批文字，否则
                    # G1 逐像素审计会出现「快路径有数字、慢路径只有框」。
                    got = items_from_tree(ent, style)
                    for it in got:
                        it.family = fam
                    return got
                it = item_from_entity(ent, style)
                if it is not None:
                    it.family = fam
                return it

            k = kind_l[r] if r < len(kind_l) else -1
            if k == KIND_SUB:
                # 复合实体里的真实文字（标注的尺寸数字、块内文字）。
                # 它们由 `fast_expand._text` 写成 SUB_TXT 子图元。
                S = F.sub if F is not None else None
                if S is None or S.txt is None:
                    return None
                a, b = S.spans(r)
                if b <= a:
                    return None
                from ..render.fast_sub import emit_sub_texts

                got: list = []
                emit_sub_texts(got, S, a, b, (color_l[r], layer_l[r]))
                return got or None
            if k != 5:                       # 只处理 TEXT/MTEXT/ATTRIB
                return None

            try:
                raw = F.text[r] if F.text is not None else ""
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                if not raw:
                    return None
                typ = bytes(F.types[r]).decode("ascii", "replace").strip("\0 ")
                h = float(F.t_height[r]) if F.t_height is not None else 2.5
                rot = float(F.t_rot[r]) if F.t_rot is not None else 0.0
                ins = (float(F.p0x[r]), float(F.p0y[r]))
                style = (color_l[r], layer_l[r])
                if typ == "MTEXT":
                    att = int(F.t_attach[r]) if F.t_attach is not None else 1
                    # 组码 41 = 参考矩形宽度。它决定折行，不传的话
                    # 渲染按「不折行」画、包围盒（`fast_dxf._text_bbox`
                    # 已传入）按折行算，两边的行数就不一致了。
                    wl = (float(F.t_width[r])
                          if getattr(F, "t_width", None) is not None else 0.0)
                    plain = plain_text(raw, True)
                    return item_for_mtext(style, plain, ins, h, rot,
                                          att if 1 <= att <= 9 else 1,
                                          wl if wl > 0 else 0.0,
                                          family=family_of(r))
                ha = int(F.t_halign[r]) if F.t_halign is not None else 0
                va = int(F.t_valign[r]) if F.t_valign is not None else 0
                return item_for_text(style, plain_text(raw, False), ins, h,
                                     rot, ha, va, family=family_of(r))
            except (IndexError, TypeError, ValueError):
                return None

        self._text_item_of = text_item_of

        has_geom = np.zeros(n, dtype=bool)
        # numpy 标量下标每次约 150ns（要造 Python 对象），200k 实体 × 4 次
        # 就是 120ms。一次性转成 Python list 后是普通列表索引（~25ns）。
        bucket_l = bucket_idx.tolist()
        color_l = colors.tolist()
        layer_l = layer_ids.tolist()
        kind_l = fast_kind.tolist() if fast_kind is not None else None
        # `_collect_texts` 要的是**数组**（做掩码），不是 list
        kind_l_arr = fast_kind

        # ═══ 填充通道按需启用（P-2a） ═══
        # `_build_chunk` 对每个成员**同时**调 `emit_into` 与 `emit_fill`，
        # 于是 200k 实体被走两遍（实测两者各 221,271 次）。而 `emit_fill`
        # 对绝大多数行第一句就 `return False`，白白付了一次函数调用、
        # 一次 `kind_l[r]` 取下标，以及每分片一个 `QPainterPath()`。
        #
        # 判据：`SUB_FILL` 只能由 `fast_expand` 展开实心 HATCH 产生
        # （`builder.fill()` 全项目只有 `app/io/fast_expand.py` 一处调用）。
        # 所以：
        #   没有 `sub`                → 一定没有填充
        #   `sub.kind` 里无 SUB_FILL  → 没有填充（INSERT/DIMENSION/SPLINE
        #                               也会建 `sub`，但它们不产生填充）
        # 一次向量比较约 0.5ms，远低于它省下的开销。
        #
        # 慢路径（`Document.open`，kind_l is None）无法提前判定——真实
        # HATCH 的边界要经 `ezdxf.path.from_hatch_boundary_path` 才算得
        # 出来，所以那边恒传真值。
        # 增量重填走 `self._emit_fill`，与本值同源（见下方赋值）。
        fill_emit = emit_fill_into
        if kind_l is not None:
            S_all = F.sub if F is not None else None
            if S_all is None or S_all.kind.size == 0:
                fill_emit = None
            elif not bool((S_all.kind == _SUB_FILL).any()):
                fill_emit = None

        def fill_tile(tile: Tile) -> None:
            """按**分片**构建一块瓦片的几何。

            为什么不直接按 (档, 样式) 合并成一个 path：那样一块 1722 成员的
            瓦片是一个不可分割的整体，为改 1 条线必须重算全部 1722 条几何
            （11.5ms，P6 预算的三分之一）。分片后只需重算脏行那一片
            （约 64 条，0.43ms），其余片原样保留，最后合并 26 片
            （addPath 共 0.027ms）。

            分片号取 `row % cn` 而不是「成员数组的第 i//64 段」：后者一旦
            增删一个成员，后面所有片的内容都会错位，等于每块瓦片都从头重算。
            """
            rows = tile.rows
            n = int(rows.size)
            if n == 0:
                return
            cn = _chunk_count(n)
            rem = rows % cn
            order = np.argsort(rem, kind="stable")
            bounds = np.searchsorted(rem[order], np.arange(cn + 1))

            b_all = bucket_idx[rows]
            c_all = colors[rows]
            ld_all = layer_ids[rows]
            aabbs = aabb[rows]
            cx = (aabbs[:, 0] + aabbs[:, 2]) * 0.5
            cy = (aabbs[:, 1] + aabbs[:, 3]) * 0.5

            tile.chunks = []
            tile.chunk_pts = []
            tile.fill_chunks = []
            tile.text_chunks = [None] * cn
            tile.chunk_n = cn
            # 文字只在这里挑一次（不是在每个分片里各调一次），
            # 掩码筛选作用在整块瓦片的成员上，成本与成员数成正比。
            by_row: dict[int, list] = {}
            for r, it in _collect_texts(text_item_of, rows,
                                        kind_l_arr):
                # 分片号取 `row % cn`，与几何分片规则**必须一致**：
                # 增量重填按「脏行 % cn」定位要重算的分片，规则不一致
                # 就会把某条文字留在旧分片里，改了却画不出新内容。
                by_row.setdefault(r % cn, []).append(it)
            for c in range(cn):
                idx = order[bounds[c]:bounds[c + 1]]
                has_geom[rows[idx]] = True      # 保守：全部算作有几何
                pths, pts, fls = _build_chunk(
                    emit_into, rows[idx], b_all[idx],
                    c_all[idx], ld_all[idx], cx[idx], cy[idx],
                    emit_fill=fill_emit)
                tile.chunks.append(pths)
                tile.chunk_pts.append(pts)
                tile.fill_chunks.append(fls)
                tile.text_chunks[c] = by_row.get(c) or []
            _merge_chunks(tile)

        # 供增量重建复用：把「按本瓦片成员填几何」这件事收成一个方法，
        # 免得 build() 与 rebuild_rows() 长出两份会逐渐分叉的实现。
        self._emit_into = emit_into
        # 增量重填**不用** P-2a 的裁剪结果，恒传 `emit_fill_into`：
        # 那一侧只处理 ≤INCREMENTAL_MAX_ROWS 个脏行（几十个），
        # 逐行调 `emit_fill` 的成本可忽略；而裁错了会让「新画一个实心
        # HATCH」在下一帧消失（它的 `sub` 要等重新展开才有 SUB_FILL）。
        # 全量 build 才是 200k×2 次调用的地方，收益在那里。
        self._emit_fill = emit_fill_into
        self._bucket_of = bucket_idx
        self._doc_ref = doc

        total = max(len(self.tiles), 1)
        done = 0
        for tile in self.tiles.values():
            fill_tile(tile)
            done += 1
            if progress is not None and (done & 0x1F) == 0:
                progress(done / total)

        buckets = self.oversized.buckets
        buckets_fill = self.oversized.fills
        for r in big_rows.tolist():
            b = bucket_l[r]
            style = (color_l[r], layer_l[r])
            d = buckets[b]
            cur = d.get(style)
            fresh = cur is None
            if fresh:
                cur = QPainterPath()
            n0 = cur.elementCount()
            wrote = emit_into(cur, r)
            if cur.elementCount() != n0 or wrote:
                wrote = True
            # 超大实心填充（跨越十几个瓦片的整层地面）也必须能画出来，
            # 否则它在缩小视图里彻底消失——那是最容易被当成「丢数据」的症状。
            # 与 `_build_chunk` 同一条判据：`fill_emit is None` 表示
            # 全图根本没有实心填充，这里也不必逐行调。
            if fill_emit is not None:
                fd = buckets_fill[b]
                fcur = fd.get(style)
                if fcur is None:
                    fcur = QPainterPath()
                if fill_emit(fcur, r):
                    wrote = True
                    fd[style] = fcur
            if not wrote:
                continue
            if fresh and not cur.isEmpty():
                d[style] = cur
            has_geom[r] = True
        if big_rows.size:
            self.oversized.rows = big_rows
            keys, cnts = np.unique(style_of[big_rows], return_counts=True)
            self.oversized.primary_counts = {
                (int(kk >> 32), int(kk & 0xFFFFFFFF)): int(c)
                for kk, c in zip(keys.tolist(), cnts.tolist())
            }

        self.build_ms = (time.perf_counter() - t0) * 1000

        # ---------- 点集转换（QPointF 构造约 2.7µs/点，必须集中做） ----------
        # 逐实体 `pt_tmp.setdefault(...).append(tuple)` 在 200k 上要 ~450ms：
        # 每个实体一次 dict 查找 + 元组分配。改为先用 numpy 排序分组，
        # 再按组一次性构造 QPolygonF，省掉全部中间元组。
        t1 = time.perf_counter()
        # 普通瓦片的点集已由 `fill_tile` 按分片摊进 `pts_flat`（裸坐标，
        # 不构造 QPolygonF），缩小时才物化。只有 oversized 这单个伪瓦片
        # 仍走整批构造。
        if big_rows.size:
            cxs = (aabb[:, 0] + aabb[:, 2]) * 0.5
            cys = (aabb[:, 1] + aabb[:, 3]) * 0.5
            style_id = ((reg.colors.astype(np.int64) << 32)
                        | reg.layer_ids.astype(np.int64))
            _fill_points((self.oversized,), has_geom, bucket_idx,
                         style_id, cxs, cys, ny_enc)
        self.points_ms = (time.perf_counter() - t1) * 1000

        # ---------- 反向索引（行 → 所在瓦片） ----------
        self._build_pair_index(ny_enc)

        if progress is not None:
            progress(1.0)

    def _build_pair_index(self, ny_enc: int) -> None:
        """建「行号 → 所在瓦片键」的 CSR 反向索引。

        为什么要索引而不是扫瓦片：`rebuild_rows` 必须知道一个实体
        **原来在哪些瓦片里**（它可能跨多块，而且 AABB 已经被命令改过，
        反推不出旧位置）。扫遍所有瓦片的 `rows` 是 Python 循环，
        200k/176 瓦片实测 90ms——每画一笔都付一次，直接毁掉 P6。
        这里一次性排序成 CSR，之后单行查询是两次二分（≈1µs）。
        """
        self._ny_enc = max(int(ny_enc), 1)
        pad = self._pad
        tx0g = self._tx0 - pad
        ty0g = self._ty0 - pad
        parts_row: list[np.ndarray] = []
        parts_flat: list[np.ndarray] = []
        for (tx, ty), tile in self.tiles.items():
            rows = tile.rows
            if rows.size == 0:
                continue
            parts_row.append(rows)
            parts_flat.append(np.full(rows.size,
                                      (tx - tx0g) * self._ny_enc + (ty - ty0g),
                                      dtype=np.int64))
        if not parts_row:
            self._pair_off = np.zeros(1, dtype=np.int64)
            self._pair_flat = np.zeros(0, dtype=np.int64)
            return
        row = np.concatenate(parts_row)
        flat = np.concatenate(parts_flat)
        o = np.argsort(row, kind="stable")
        row, flat = row[o], flat[o]
        n = int(row[-1]) + 1 if row.size else 0
        # 行号可能有空洞（逻辑删除的行不在任何瓦片）→ bincount 天然支持
        counts = np.bincount(row, minlength=n) if row.size else np.zeros(1, np.int64)
        self._pair_off = np.zeros(counts.size + 1, dtype=np.int64)
        np.cumsum(counts, out=self._pair_off[1:])
        self._pair_flat = flat

    def tiles_of(self, row: int) -> list[tuple[int, int]]:
        """行号 → 它出现在哪些瓦片里（含跨瓦片的重复）。"""
        off = self._pair_off
        if row < 0 or row + 1 >= off.size:
            return []
        a, b = int(off[row]), int(off[row + 1])
        if b <= a:
            return []
        ny = self._ny_enc
        pad = self._pad
        tx0g = self._tx0 - pad
        ty0g = self._ty0 - pad
        return [(int(f // ny) + tx0g, int(f % ny) + ty0g)
                for f in self._pair_flat[a:b].tolist()]

    # ------------------------------------------------------------ 增量同步

    def sync_kinds(self, doc) -> None:
        """让类型码数组覆盖当前实体数（只补新增的尾部）。

        为什么不能复用 `build()` 里的局部 `kind_l`：那是构建当时的快照，
        画一条线之后数组就短了一行，`kind_l[r]` 直接 IndexError——
        而异常被 `_refill_tiles` 的调用方吞掉时，表现是
        「新画的图看不见，但实体数确实变了」，极难定位。

        只对新增尾部重算 `_fast_kinds`：全量是 47ms/次（每种类型一次
        200k 元素比较），每画一个图形都付一次等于把绘制变成 20fps。
        """
        F = getattr(doc, "fast", None)
        if F is None:
            self._kind_arr = None
            return
        kinds = self._kind_arr
        m = F.types.size
        if kinds is not None and kinds.size == m:
            return
        if kinds is not None and kinds.size < m:
            tail = _fast_kinds(F.types[kinds.size:])
            self._kind_arr = np.concatenate([kinds, tail])
        else:
            self._kind_arr = _fast_kinds(F.types)

    def sync_buckets(self, doc) -> None:
        """让尺寸桶号数组覆盖当前实体数（新行按世界尺寸现算一档）。

        新追加的实体在 `build()` 时还不存在，没有桶号。不补的话
        `bucket_l[r]` IndexError，`_refill_tiles` 整块瓦片填不出几何。
        """
        reg = getattr(doc, "registry", None)
        if reg is None:
            return
        n = len(reg)
        arr = self._bucket_of
        if arr is not None and arr.size >= n:
            return
        if not self.tiles or self.tile_size <= 0:
            return
        old = 0 if arr is None else int(arr.size)
        if old >= n:
            return
        aabb = reg.aabb[old:n]
        ext = np.hypot(aabb[:, 2] - aabb[:, 0], aabb[:, 3] - aabb[:, 1])
        ext = np.where(np.isfinite(ext), ext, 0.0)
        tail = np.searchsorted(np.array(self.ladder[1:]), ext,
                               side="right").astype(np.int64)
        if arr is None:
            self._bucket_of = tail
        else:
            self._bucket_of = np.concatenate([arr, tail])

    def covers(self, box) -> bool:
        """世界矩形是否落在网格的编码范围内（含外圈 pad）。

        增量重填只能落在已编码的瓦片键区间里（`rebuild_rows` 用
        `tx0g..tx0g+nx_enc` 过滤）。若新实体画在图纸外很远，它的瓦片键
        越界会被丢掉——症状是「画在远处的东西不显示，直到下次全量重建」。
        此时调用方必须退回全量重建（配置会随新 bounds 重新铺网格）。
        """
        if not self.tiles or self.tile_size <= 0:
            return False
        ts = self.tile_size
        pad = self._pad
        x0 = (self._tx0 - pad) * ts
        y0 = (self._ty0 - pad) * ts
        x1 = x0 + (self.nx + 2 * pad + 1) * ts
        y1 = y0 + (self.ny + 2 * pad + 1) * ts
        return (float(box[0]) >= x0 and float(box[1]) >= y0
                and float(box[2]) <= x1 and float(box[3]) <= y1)

    def invalidate_entity(self, row: int) -> set[tuple[int, int]]:
        key = self.entity_to_tile.get(row)
        return {key} if key else set()

    #: 瓦片局部重建允许的实体数上限。超过就退回全量：
    #: 逐瓦片清空+重填是 Python 循环，规模大时反而不如一次向量化重建。
    INCREMENTAL_MAX_ROWS = 2000

    def rebuild_rows(self, pipeline, doc, rows: list[int]) -> bool:
        """只重建**受影响的瓦片**，用于单实体/少量实体编辑。

        为什么需要它：`build()` 会对整张图做一次向量化重建，200k 实测
        1305ms，而 P6 要求单实体编辑 ≤30ms。这里只做：

            ① 算出脏实体「原来在哪些瓦片」+「现在应该在哪些瓦片」
            ② 把这些瓦片整个清空
            ③ 用这些瓦片**现有成员**（rows 字段）重新填充

        为什么整块清空而不是从 path 里摘掉一条线：
            QPainterPath 不支持删除元素。而瓦片的几何是「按样式合并
            成一条 path」，无法反解出哪段来自哪个实体。整块重填是
            唯一正确的做法——代价与「瓦片内实体数」成正比，与全图
            规模无关。

        返回 True 表示增量完成，False 表示需要调用方退回全量。
        """
        if not rows:
            return True
        if len(rows) > self.INCREMENTAL_MAX_ROWS:
            return False
        if not self.tiles or self.tile_size <= 0:
            return False

        # P-2b：凸度控制点是顶点列的纯函数。走到这里说明有几何被改过
        # （增删/移动/夹点/撤销），缓存可能过期；置 None 让下面的重填
        # 回退到 `_bulge_to`。下次全量 `build()` 会重新生成。
        F = getattr(doc, "fast", None)
        if F is not None:
            F.bseg_off = None
            F.bseg_cp = None
            S = getattr(F, "sub", None)
            if S is not None:
                S.bseg_off = None
                S.bseg_cp = None

        # 追加实体后，桶号/类型码数组可能短于实体数。必须先补齐：
        # 否则下面 `bucket_l[r]` 直接越界，而越界会被上层当成
        # 「没有几何」静默跳过——症状是新画的图看不见。
        self.sync_buckets(doc)
        self.sync_kinds(doc)

        reg = doc.registry
        n = len(reg)
        aabbs = reg.aabb
        ts = self.tile_size
        pad = self._pad
        tx0g = self._tx0 - pad
        ty0g = self._ty0 - pad
        nx_enc = self.nx + 2 * pad + 1
        ny_enc = self.ny + 2 * pad + 1

        # 脏实体现在覆盖的瓦片集合（用新 AABB）
        dirty_keys: set[tuple[int, int]] = set()
        rowset = set(int(r) for r in rows if 0 <= int(r) < n)
        bleed = ts / 64.0
        for r in rows:
            if r < 0 or r >= n:
                continue
            # ① 旧位置：查询 CSR 反向索引（O(log n)）。跨瓦片实体在每个
            #    重叠瓦片里都有几何，索引里也确实记着全部——早先「扫所有
            #    瓦片的 rows」能得出同样结果，但单次编辑要 90ms。
            dirty_keys.update(self.tiles_of(r))
            # ② 新位置：命令改了 AABB，现在该落在哪些瓦片里
            box = aabbs[r]
            a = np.floor((box[0] - bleed) / ts).astype(np.int64)
            b = np.floor((box[2] + bleed) / ts).astype(np.int64)
            c = np.floor((box[1] - bleed) / ts).astype(np.int64)
            d = np.floor((box[3] + bleed) / ts).astype(np.int64)
            for tx in range(int(a), int(b) + 1):
                for ty in range(int(c), int(d) + 1):
                    if (tx0g <= tx < tx0g + nx_enc
                            and ty0g <= ty < ty0g + ny_enc):
                        dirty_keys.add((tx, ty))

        # 新实体可能落在原本不存在的瓦片上
        for key in list(dirty_keys):
            if key not in self.tiles:
                self.tiles[key] = Tile(tx=key[0], ty=key[1])

        # 实体 → 中心瓦片键（与 build() 的 own_flat 语义一致）
        ts_own = ts
        cx = np.floor((aabbs[:, 0] + aabbs[:, 2]) * 0.5 / ts_own).astype(np.int64)
        cy = np.floor((aabbs[:, 1] + aabbs[:, 3]) * 0.5 / ts_own).astype(np.int64)
        aabb_own = np.stack([cx, cy], axis=1)

        # ② 重算每个脏瓦片的成员
        #
        # ═══ 只处理「原成员 + 脏行」，不做全量筛选 ═══
        # 朴素做法是对每个脏瓦片跑一遍 200k 元素的布尔与（4 个瓦片
        # ≈33ms），而瓦片平均只有几百个成员。正确且便宜的算法是：
        #
        #     新成员 = {原成员中仍相交且未删除的} ∪ {本次脏行中相交的}
        #
        # 成立的前提：**只有脏行的 AABB 变了**，其它行的相交性不可能
        # 改变。编辑命令恰好满足这一点（它只改自己碰过的行）。
        dead_set = doc.dead_rows
        dirty_rows = np.array(sorted(r for r in rowset if 0 <= r < n),
                              dtype=np.int64)
        members_changed = False
        dead_mask = None
        for key in dirty_keys:
            tx, ty = key
            x0 = tx * ts
            y0 = ty * ts
            x1 = x0 + ts
            y1 = y0 + ts
            tile = self.tiles[key]

            def keep(rs: np.ndarray) -> np.ndarray:
                if rs.size == 0:
                    return rs
                b = aabbs[rs]
                ok = ((b[:, 0] - bleed) <= x1) & ((b[:, 2] + bleed) >= x0) \
                    & ((b[:, 1] - bleed) <= y1) & ((b[:, 3] + bleed) >= y0)
                return rs[ok]

            old_members = keep(np.asarray(tile.rows, dtype=np.int64))
            new_members = keep(dirty_rows)
            if new_members.size:
                merged = np.union1d(old_members, new_members)
            else:
                merged = old_members
            if dead_set:
                # 向量化过滤：逐元素 `not in set` 在 1722 成员上要 0.5ms，
                # 两块瓦片就是 1ms，而这条路径拖动夹点时每帧都走。
                dm = dead_mask
                if dm is None:
                    dm = dead_mask = _dead_mask(doc, aabbs.shape[0])
                merged = merged[~dm[merged]]
            members = merged
            prev = tile.rows
            if (prev.size != members.size
                    or (prev.size and not np.array_equal(prev, members))):
                members_changed = True
            tile.rows = members
            # 主归属映射也要跟着更新：`invalidate_entity(row)` 靠它反查，
            # 不更新的话「追加的实体」永远查不到自己的瓦片。
            if members.size:
                own = aabb_own[members]
                take = members[(own[:, 0] == key[0]) & (own[:, 1] == key[1])]
                if take.size:
                    self._own_map_update(take, key)

        # ③' 清空并重填这些瓦片
        if getattr(self, "_emit_into", None) is None:
            # 还没做过全量 build（没有发射器）：增量无从谈起，
            # 必须如实返回 False，让调用方退回全量重建。
            return False
        pipeline._refill_tiles(doc, [self.tiles[k] for k in dirty_keys],
                                  rowset, members_changed)
        # 记录，供上层只失效这几块的光栅（清全部会让下一帧全冷启动）
        self.last_rebuilt = set(dirty_keys)
        # 成员变了 → 反向索引过期。整表排序随实体数增长（200k 约 11ms），
        # 而绝大多数编辑**不改变成员关系**（移动一条线，它还在同样两块
        # 瓦片里）。只在成员集合真的变了时才重建。
        if members_changed:
            self._build_pair_index(ny_enc)
        return True

    def _own_map_update(self, rows: np.ndarray, key: tuple[int, int]) -> None:
        """批量写 entity_to_tile（增量重填用）。"""
        m = self.entity_to_tile
        for r in rows.tolist():
            m[r] = key

    def __len__(self) -> int:
        return len(self.tiles)


# ═══════════════════════════════════════════════════════════════════
# 渲染管线
# ═══════════════════════════════════════════════════════════════════

class RenderPipeline:
    """把文档构建成绘制批次。"""

    def __init__(self) -> None:
        self.grid = TileGrid()
        self.builder = GeometryBuilder()
        self._built_revision = -1
        #: 上次构建瓦片时绑定的文档（防止两个文档恰好几何世代相同而误判）
        self._built_doc = None
        self._style_lut: dict[tuple[int, int], tuple] = {}
        self._dash_lut: dict[str, tuple[float, ...]] = {}
        self.rasters = RasterCache()
        #: 白底导出时把近白实体色改成黑色（见 `_resolve_style`）。
        #: 屏幕管线恒为 False；导出管线在 `app/io/export.py` 里按需置位。
        self._force_white_to_black = False
        #: 禁用瓦片光栅，全部直绘（SVG 导出必须置位）。
        #: 光栅缓存存的是位图，贴到 QSvgGenerator 上会变成 base64 的
        #: `<image>`，导出即失去矢量意义（文件大十倍、放大模糊）。
        self._force_direct = False
        self.doc_ref = None
        self.last_keys = 0
        self.last_level = 0
        self.last_points = 0
        self.last_paths = 0
        self.last_raster_hits = 0
        self.last_drawn = 0
        self.last_cold = 0
        self.last_restale = 0

    # ------------------------------------------------------------ 生命周期

    def _refill_tiles(self, doc, tiles, dirty_rows=(), members_changed=False) -> None:
        """重填给定瓦片的几何（供 `TileGrid.rebuild_rows` 用）。

        复用 `build()` 期间安装的 `_emit_into` 闭包，使增量路径与全量
        路径共享同一份「怎么把实体 r 画进 path」的实现。两份实现会逐渐
        分叉，而分叉后的症状是「编辑后某个实体画法变了」——极难发现。

        ═══ 为什么分片 ═══
        一块瓦片 1722 个成员、几何按 (档,样式) 合并成 2 个 path。合并后的
        path 反解不出「哪一段来自哪个实体」，所以「换掉 1 条线」看起来只能
        整块重算（11.5ms，占了 P6 预算的三分之一）。而 P6 判的是 20 次
        编辑的**最大值**，这 20 次落在 20 块不同瓦片上，每次都得付。

        分片（`row % cn`，cn≈26）把瓦片切成 26 个独立小块：只需重算脏行
        所在那一块（约 64 条，0.43ms），其余 25 块原样保留，最后合并
        （26 次 addPath，0.027ms）。整体 15.8ms → 1.2ms。
        """
        # ═══ emit_into 挂在 **TileGrid** 上，不是 RenderPipeline ═══
        # `build()` 里写的是 `self._emit_into = ...`，而 build 是
        # TileGrid 的方法。早先这里 `getattr(self, ...)` 读的是
        # RenderPipeline，永远 None → 直接 return → 瓦片一个字节都没重填，
        # 但 `rebuild_rows` 仍返回 True（「增量成功」）。症状是「编辑后
        # 画面不变，直到下一次全量重建才突然正确」，同时掩盖了全量重建
        # 200k 要 2.4s 的性能问题。
        grid = self.grid
        emit_into = getattr(grid, "_emit_into", None)
        if emit_into is None:
            return
        reg = doc.registry
        # 追加实体后桶号/类型码需要先补齐，否则第一行越界
        grid.sync_kinds(doc)
        grid.sync_buckets(doc)
        bucket_of = grid._bucket_of
        colors = reg.colors
        layer_ids = reg.layer_ids
        aabb = reg.aabb
        # ═══ 绝不 tolist() 整列 ═══
        # 早先这里对 bucket/color/layer 三个 200k 数组整体 tolist()，
        # 每次编辑白花 30–40ms（单实体编辑被拖到 70ms，P6 直接超限）。
        # 每块瓦片只有几百个成员，按成员切片再转换即可。

        dirty_set = {int(r) for r in (dirty_rows or ())}

        for tile in tiles:
            rows = np.asarray(tile.rows, dtype=np.int64)
            n = int(rows.size)
            if n == 0:
                for d in tile.buckets:
                    d.clear()
                for d in tile.points:
                    d.clear()
                tile.pts_flat.clear()
                tile.pts_built.clear()
                tile.drop_chunks()
                continue

            cn = tile.chunk_n
            if members_changed or cn == 0 or len(tile.chunks or ()) != cn:
                # 成员集合变了（增删实体、跨瓦片移动）：分片的内容与成员
                # 数组的对应关系整体失效，只能全量重建。这种情况每次编辑
                # 至多一次（移动一条线不改成员集合）。
                cn = _chunk_count(n)
                tile.chunk_n = cn
                tile.chunks = [{} for _ in range(cn)]
                tile.chunk_pts = [{} for _ in range(cn)]
                tile.fill_chunks = [{} for _ in range(cn)]
                tile.text_chunks = [[] for _ in range(cn)]
                todo = list(range(cn))
            elif not dirty_set:
                todo = list(range(cn))
            else:
                todo = sorted({r % cn for r in dirty_set})

            rem = rows % cn
            order = np.argsort(rem, kind="stable")
            bounds = np.searchsorted(rem[order], np.arange(cn + 1))
            b_all = bucket_of[rows]
            c_all = colors[rows]
            ld_all = layer_ids[rows]
            aabbs = aabb[rows]
            cx = (aabbs[:, 0] + aabbs[:, 2]) * 0.5
            cy = (aabbs[:, 1] + aabbs[:, 3]) * 0.5

            # 文字分片与几何分片**同步重算**，且用同一个 `todo`：
            # 脏行 r 的几何落在 `r % cn` 片，文字也必须在同一片。
            # 若只重算几何，改一条文字后画面不会变（旧 TextItem 还在），
            # 而实体数、AABB 都是对的——最难查的那种不一致。
            text_item_of = getattr(grid, "_text_item_of", None)
            for c in todo:
                idx = order[bounds[c]:bounds[c + 1]]
                if idx.size == 0:
                    tile.chunks[c] = {}
                    tile.chunk_pts[c] = {}
                    if tile.fill_chunks is not None and c < len(tile.fill_chunks):
                        tile.fill_chunks[c] = {}
                    if tile.text_chunks is not None and c < len(tile.text_chunks):
                        tile.text_chunks[c] = []
                    continue
                emit_fill = getattr(grid, "_emit_fill", None)
                tile.chunks[c], tile.chunk_pts[c], fl = _build_chunk(
                    emit_into, rows[idx], b_all[idx], c_all[idx],
                    ld_all[idx], cx[idx], cy[idx], emit_fill=emit_fill)
                if tile.fill_chunks is not None and c < len(tile.fill_chunks):
                    tile.fill_chunks[c] = fl
                if text_item_of is not None:
                    if tile.text_chunks is None or c >= len(tile.text_chunks):
                        continue
                    kinds = getattr(grid, "_kind_arr", None)
                    tile.text_chunks[c] = [
                        it for _r, it in _collect_texts(text_item_of,
                                                        rows[idx], kinds)]

            _merge_chunks(tile)

    def ensure_built(self, doc, progress=None) -> None:
        """确保瓦片几何就绪。**只看 `geom_revision`**。

        `doc.revision` 在每次编辑时都自增，用它做判定会让「画一条线」
        在下一帧触发整张重建（200k 实测 2.4s，一帧 2781ms）。
        编辑走 `grid.rebuild_rows` 局部重填，网格世代不变；
        只有重建索引/换文档时 `geom_revision` 才变。
        """
        if doc is None:
            return
        prev = self.doc_ref
        self.doc_ref = doc
        if (prev is doc and self._built_revision == doc.geom_revision
                and self._built_doc is doc):
            return
        self._style_lut.clear()
        self._dash_lut.clear()
        self.grid.build(doc, self.builder, progress)
        self._built_revision = doc.geom_revision
        self._built_doc = doc

    def invalidate(self) -> None:
        """文档几何或图层开关变化后调用：瓦片与光栅全部失效。"""
        self._built_revision = -1
        self.rasters.clear()

    def invalidate_rasters(self) -> None:
        """仅光栅失效（图层可见性变化、缩放跨档等）。"""
        self.rasters.clear()

    # ------------------------------------------------------------ 渲染入口（光栅缓存）

    def render(self, painter, doc, camera: Camera, vw: int, vh: int) -> FrameStats:
        """把当前视图绘制到 painter 上（以屏幕坐标，不改变变换）。

        这是画布应当调用的入口。流程：

            ① 确保瓦片几何就绪（打开文件后只做一次）
            ② 求可见瓦片 + 尺寸级别
            ③ 对每块：缓存命中且缩放合适 → 直接贴图（≈20µs）
                      否则按预算重光栅（≈1.2ms），并立即贴上
            ④ 超预算的块先贴「缩放后的旧图」过渡

        平移时全部命中 → 一帧约 2ms；缩放时每帧只重光栅几块，
        其余用旧图顶着，几百毫秒内全部收敛。
        """
        st = FrameStats()
        if doc is None or doc.registry is None or len(doc.registry) == 0:
            return st

        reg = doc.registry
        st.total_entities = len(reg)

        t0 = time.perf_counter()
        self.ensure_built(doc)
        st.build_ms = (time.perf_counter() - t0) * 1000

        t1 = time.perf_counter()
        cam_rect = camera.visible_rect(vw, vh)
        keys = self.grid.visible_keys(cam_rect, config.VIEWPORT_PREFETCH)
        st.query_ms = (time.perf_counter() - t1) * 1000
        self.last_keys = len(keys)
        min_world = config.MIN_VISIBLE_PX / max(camera.scale, config.MIN_SCALE)
        level = self._level_for(min_world)
        self.last_level = level
        scale = camera.scale

        t2 = time.perf_counter()
        rasters = self.rasters
        ts = self.grid.tile_size
        # 预算只约束「已有旧图、但相位/级别不符需要重光栅」的块，
        # 因为这类块可以先贴旧图顶上，晚几帧变清晰看不出来。
        # 冷启动（完全没有图）必须立刻光栅化，否则画面是空的；
        # 其总耗时由 FRAME_BUDGET_MS 兜底（200k/125 块 ≈ 150ms）。
        budget = config.RASTER_BUDGET_TILES
        cold_budget_ms = config.FRAME_BUDGET_MS
        # 重光栅的时间预算（见 config.RASTER_BUDGET_MS 的说明）。
        # `t_raster` 在**第一次真正重光栅之前**取，所以测量的是纯粹的光栅
        # 成本，不含可见集遍历与 blit。
        raster_budget_ms = config.RASTER_BUDGET_MS
        t_raster = 0.0
        raster_used_ms = 0.0
        n_visible = 0
        n_hit = 0
        n_drawn = 0
        n_cold = 0
        n_restale = 0
        n_direct = 0

        visible = self._layer_visible
        cam_tr = camera.qtransform(vw, vh)
        half_w = vw * 0.5
        half_h = vh * 0.5
        # 世界 → 屏幕的仿射系数（cam_tr 只有缩放+平移，M12/M22 为缩放）
        m11 = cam_tr.m11()
        m22 = cam_tr.m22()
        dx_c = cam_tr.dx()
        dy_c = cam_tr.dy()

        def tile_span(key):
            """瓦片的屏幕整数像素跨度 + 亚像素相位 + 像素(0,0)的世界原点。"""
            x0 = key[0] * ts
            y1 = (key[1] + 1) * ts
            x1 = x0 + ts
            y0 = key[1] * ts
            # 屏幕坐标：y 轴翻转，所以世界 y1 是屏幕上的"上"边
            fx0 = m11 * x0 + dx_c
            fy0 = m22 * y1 + dy_c
            fx1 = m11 * x1 + dx_c
            fy1 = m22 * y0 + dy_c
            dx0 = int(round(fx0))
            dy0 = int(round(fy0))
            dx1 = int(round(fx1))
            dy1 = int(round(fy1))
            # 相位：瓦片左上角相对它所在屏幕像素的小数偏移。
            # 内容只取决于相位（整数平移不变），所以它是缓存的真正键。
            phase = (round(fx0 - dx0, 6), round(fy0 - dy0, 6))
            # 图像像素 (0,0) 左上角的世界坐标：必须取自**整数像素**位置，
            # 不能用瓦片角点，否则内容会整体偏移一个相位，贴图时错位半像素。
            left = (dx0 - dx_c) / m11
            top = (dy0 - dy_c) / m22
            return dx0, dy0, dx1, dy1, phase, left, top

        for key in keys:
            tile = self.grid.tiles.get(key)
            if tile is None:
                continue
            for style, c in tile.primary_counts.items():
                if visible(style):
                    n_visible += c

            dx0, dy0, dx1, dy1, phase, left, top = tile_span(key)
            pw = dx1 - dx0
            ph = dy1 - dy0
            if pw <= 0 or ph <= 0:
                continue

            # ═══ 瓦片过大时直绘，不建离屏图 ═══
            # 瓦片在屏幕上的跨度随放大线性增长：fit 时 72px 的瓦片，
            # 放大 100 倍后是 7203px（52 Mpx ≈ 208MB）。若仍按整块瓦片
            # 建图，单张图就超过整个缓存上限（192MB），缓存把刚放进去的
            # 块立刻挤出去 → **每帧都重新光栅化**：实测一帧 123.8ms、
            # 常驻缓存 0 块。而文字恰恰在放大到能看清时才被查看。
            #
            # 也试过「裁剪后光栅」（只建可见那一块）：快是快了（1.2ms），
            # 但**与整块光栅逐像素不一致**——Qt 的 AA 覆盖率在图像边界
            # 处与内部不同（同一条线画进 721px 与 412px 高的图，接地处
            # 差异达 160 级 / 483 像素）。补 2px 边距能消掉简单情形，但
            # 放大 50 倍时仍差 375 像素。画面本身不算错，可接缝会闪，
            # 而且这种「差不多一致」守不住逐像素测试。
            #
            # 所以这里既不分块也不裁剪：瓦片大到装不下时**直接画到屏幕**。
            # 用同一份 `paint_tile`、同一个设备裁剪框，内容与「整块光栅
            # 再贴图」构造等价。实测放大 50 倍 10.7ms、100 倍 5.4ms。
            # 小于阈值的瓦片仍走光栅缓存，所以平移依然便宜。
            if self._force_direct or pw > _MAX_RASTER_PX or ph > _MAX_RASTER_PX:
                painter.save()
                painter.setClipRect(QRectF(dx0, dy0, pw, ph),
                                    Qt.ClipOperation.IntersectClip)
                paint_tile(
                    painter, tile, cam_tr,
                    lambda wx, wy, _a=m11, _d=m22, _x=dx_c, _y=dy_c:
                    (_a * wx + _x, _d * wy + _y),
                    scale, level,
                    resolve_style=self._resolve_style_cached,
                    layer_visible=self._layer_visible, antialias=True)
                painter.restore()
                n_direct += 1
                n_drawn += 1
                continue

            entry = rasters.get(key)
            if usable(entry, scale, level, phase):
                n_hit += 1
            elif entry is None:
                # 冷块：没有可贴的旧图，必须现在光栅化（总量由 FRAME_BUDGET 兜底）
                if (time.perf_counter() - t2) * 1000 >= cold_budget_ms:
                    continue
                entry = self._rasterize(doc, tile, left, top, scale, pw, ph,
                                        level)
                entry.phase = phase
                rasters.put(key, entry)
                n_cold += 1
            elif budget > 0 and raster_used_ms < raster_budget_ms:
                # 旧图级别/相位不符：预算内重光橡（其余块先贴旧图顶上）。
                # 两道闸门都要过：时间（别超这一帧的光栅预算）+ 块数上限。
                if t_raster == 0.0:
                    t_raster = time.perf_counter()
                entry = self._rasterize(doc, tile, left, top, scale, pw, ph,
                                        level)
                entry.phase = phase
                rasters.put(key, entry)
                budget -= 1
                n_restale += 1
                raster_used_ms = (time.perf_counter() - t_raster) * 1000.0

            if entry is None:
                continue
            blit(painter, entry, dx0, dy0)
            n_drawn += 1

        # 缩放后残留的旧光栅（不在可见集内）在空闲时回收
        if rasters.count > len(keys) * 3 + 64:
            rasters.drop_outside(set(keys))

        st.visible_entities = n_visible
        st.batches = n_drawn
        st.build_ms += (time.perf_counter() - t2) * 1000
        st.antialias = True
        self.last_raster_hits = n_hit
        self.last_drawn = n_drawn
        self.last_cold = n_cold
        self.last_restale = n_restale
        self.last_direct = n_direct
        return st

    def _rasterize(self, doc, tile, left: float, top: float,
                   scale: float, pw: int, ph: int, level: int):
        return rasterize(
            tile, left, top, scale, pw, ph, level,
            resolve_style=self._resolve_style_cached,
            layer_visible=self._layer_visible,
            antialias=True,
        )

    # ------------------------------------------------------------ 批次入口（无光栅，用于测试）

    def build(self, doc, camera: Camera, vw: int, vh: int) -> tuple[list[DrawBatch], FrameStats]:
        """构建一帧的绘制批次（每帧直接光栅化，不缓存）。

        保留给无 widget 的场合（基准测试、图像导出）。交互式画布应使用
        `render()`，它走光栅缓存，平移成本低两个数量级。
        """
        st = FrameStats()
        if doc is None or doc.registry is None or len(doc.registry) == 0:
            return [], st

        reg = doc.registry
        st.total_entities = len(reg)

        t0 = time.perf_counter()
        self.ensure_built(doc)
        st.build_ms = (time.perf_counter() - t0) * 1000

        # ---------- 可见瓦片 ----------
        t1 = time.perf_counter()
        cam_rect = camera.visible_rect(vw, vh)
        keys = self.grid.visible_keys(cam_rect, config.VIEWPORT_PREFETCH)
        st.query_ms = (time.perf_counter() - t1) * 1000
        self.last_keys = len(keys)
        if len(keys) > 8192:
            st.degraded = "瓦片过多"

        # ---------- 选尺寸级别 ----------
        # 1 像素对应的世界长度；小于它的实体在当前缩放下不可分辨
        min_world = config.MIN_VISIBLE_PX / max(camera.scale, config.MIN_SCALE)
        level = self._level_for(min_world)
        self.last_level = level

        # ---------- 装配批次 ----------
        t2 = time.perf_counter()
        batches: list[DrawBatch] = []
        resolve = self._resolve_style
        visible = self._layer_visible
        n_visible = 0
        n_points = 0
        n_paths = 0

        def emit(tile: Tile, count: int, clip) -> None:
            nonlocal n_points, n_paths
            for style, path in tile.merged_for(level).items():
                if not visible(style):
                    continue
                rgb, width, pattern = resolve(doc, style)
                batches.append(DrawBatch(
                    kind=BatchKind.POLYLINE, path=path, color=rgb,
                    width_px=width, pattern_px=pattern,
                    count=tile.primary_counts.get(style, 0),
                    clip_px=clip))
                n_paths += 1
            for b in range(level):
                for style, poly in tile.points_for(b).items():
                    if not visible(style):
                        continue
                    rgb, width, pattern = resolve(doc, style)
                    batches.append(DrawBatch(
                        kind=BatchKind.MARKER, points=poly, color=rgb,
                        width_px=1.0, count=tile.primary_counts.get(style, 0),
                        clip_px=clip))
                    n_points += 1

        # 每个瓦片批次的设备裁剪矩形：整数像素，相邻瓦片严格不相交，
        # 因此重复出现在多块瓦片里的跨界实体只会在每块里画自己那部分。
        ts = self.grid.tile_size
        cam_tr = camera.qtransform(vw, vh)
        m11, m22 = cam_tr.m11(), cam_tr.m22()
        dx_c, dy_c = cam_tr.dx(), cam_tr.dy()

        def clip_of(key) -> tuple[int, int, int, int]:
            fx0 = m11 * (key[0] * ts) + dx_c
            fx1 = m11 * ((key[0] + 1) * ts) + dx_c
            fy0 = m22 * ((key[1] + 1) * ts) + dy_c     # 屏幕上方 = 世界 y 大
            fy1 = m22 * (key[1] * ts) + dy_c
            return (int(round(fx0)), int(round(fy0)),
                    int(round(fx1)), int(round(fy1)))

        for key in keys:
            tile = self.grid.tiles.get(key)
            if tile is None:
                continue
            for style, c in tile.primary_counts.items():
                if visible(style):
                    n_visible += c
            emit(tile, tile.n_entities, clip_of(key))

        # oversize（跨度过大的实体）无法按瓦片分摊，用整个视口做裁剪
        over = self.grid.oversized
        if over.rows.size:
            for style, c in over.primary_counts.items():
                if visible(style):
                    n_visible += c
            emit(over, over.n_entities, (0, 0, vw, vh))

        st.visible_entities = n_visible
        st.batches = len(batches)
        st.build_ms += (time.perf_counter() - t2) * 1000
        st.antialias = n_visible <= config.AA_OFF_THRESHOLD
        self.last_points = n_points
        self.last_paths = n_paths
        return batches, st

    # ------------------------------------------------------------ 级别

    def _level_for(self, min_world: float) -> int:
        """返回应当**以路径绘制**的最小桶号（更小的桶降级为点）。

        语义：桶 b 内的实体世界尺寸都在 [ladder[b], ladder[b+1])。
        只有当整桶上界都不足 1 像素时才可以安全降级为点，因此

            level = 「整桶上限 ≤ min_world 的前导桶数量」

        例：ladder=(0, 42.4, 57.6, 78.2)，1 像素 = 61.7 单位
            桶 0 上限 42.4 ≤ 61.7  ✓ 降级
            桶 1 上限 57.6 ≤ 61.7  ✓ 降级
            桶 2 上限 78.2 > 61.7  ✗ 仍描边（其中 61.7~78.2 的部分已 >1px）
            → level=2

        实现：`searchsorted(ladder, min_world, 'right')` 数出 ladder 中
        ≤ min_world 的元素个数（含首元素 0），减去首元素即得前导桶数。
        必须减 1，否则会把最小桶也当亚像素——2 实体的小图纸里
        566px 的圆会被画成一个点。
        """
        ladder = self.grid.ladder
        n = int(np.searchsorted(np.array(ladder), min_world, side="right")) - 1
        return min(max(n, 0), LOD_BUCKETS)

    # ------------------------------------------------------------ 样式

    def _layer_visible_style(self, style: tuple[int, int]) -> bool:
        return self.doc_ref.layers.is_visible(
            self.doc_ref.registry.layer_name(style[1]))

    def _resolve_style_cached(self, style: tuple[int, int]) -> tuple:
        """供光栅化回调使用（已绑定当前文档）。"""
        return self._resolve_style(self.doc_ref, style)

    def bind(self, doc) -> None:
        """绑定当前文档，供样式/图层回调使用。"""
        self.doc_ref = doc

    def _layer_visible(self, style: tuple[int, int]) -> bool:
        """样式所属图层是否可见。

        不缓存：图层开关可随时被 UI 改动，而样式种类很少（通常几十个），
        每次两次字典查找的开销可忽略，换取「永不失效」的正确性。
        """
        d = getattr(self, "doc_ref", None)
        if d is None:
            return True
        return d.layers.is_visible(d.registry.layer_name(style[1]))

    def _resolve_style(self, doc, style: tuple[int, int]) -> tuple:
        """(ACI 颜色, 图层 id) → (RGB, 线宽像素, 虚线图案)。带 LUT。"""
        hit = self._style_lut.get(style)
        if hit is not None:
            return hit
        aci, lid = style
        layer = doc.registry.layer_name(lid)
        rgb = doc.layers.resolve_color(layer, aci)
        lw_mm = doc.layers.resolve_lineweight(layer, -1)
        ltype = doc.layers.resolve_linetype(layer, "BYLAYER")
        from ..io.lineweight import lw_to_px
        # ═══ 白底导出：近白实体翻成黑色 ═══
        # 屏幕用深色底，ACI 7 被解析成近白 (230,230,230)。直接画在白纸上
        # 就是一片空白 —— 导出 PNG/PDF 时最常见的「导出来什么都没有」。
        # 只翻**近白**（三通道都 ≥ 200），彩色图层原样保留：导出不能把
        # 用户精心设的红色标注图层也变成黑的。
        # 标志由 `app/io/export.py` 在**新建的**导出管线上设置，因此不会
        # 影响屏幕缓存（屏幕用的是画布自己那条管线）。
        if getattr(self, "_force_white_to_black", False):
            r, g, b = rgb
            if r >= 200 and g >= 200 and b >= 200:
                rgb = (0, 0, 0)
        out = (rgb, lw_to_px(lw_mm, config.PX_PER_MM), self._dash_for(doc, ltype))
        self._style_lut[style] = out
        return out

    def _dash_for(self, doc, ltype: str) -> tuple[float, ...]:
        hit = self._dash_lut.get(ltype)
        if hit is not None:
            return hit
        pat = _dash_pattern(doc, ltype)
        self._dash_lut[ltype] = pat
        return pat


# ---------------------------------------------------------------- 辅助

#: 快速路径的类型码（-1 表示需回退到 ezdxf）
#: 0-8 是「几何在行内」的普通图元；10 是「几何在 F.sub 子图元表里」
#: 的复合实体（INSERT/DIMENSION/HATCH/SPLINE/POLYLINE/SOLID）。
_FAST_KIND = {
    b"LINE": 0, b"CIRCLE": 1, b"ARC": 2, b"POINT": 3,
    b"LWPOLYLINE": 4, b"TEXT": 5, b"MTEXT": 5, b"ATTRIB": 5,
    b"POLYLINE": 6, b"SOLID": 7, b"TRACE": 7,
    b"ELLIPSE": 8,
    b"INSERT": 10, b"DIMENSION": 10, b"HATCH": 10, b"SPLINE": 10,
}

#: 走子图元表的类型码
KIND_SUB = 10


def _fast_kinds(types: np.ndarray) -> np.ndarray:
    """类型名数组 → 类型码数组（未知类型为 -1，由调用方回退）。"""
    out = np.full(types.size, -1, dtype=np.int8)
    for name, code in _FAST_KIND.items():
        out[types == name] = code
    return out


def _make_ladder(ext: np.ndarray) -> tuple[float, ...]:
    """按实体世界尺寸的**实际范围**取几何分级的桶下界。

    为什么不用百分位（p50/p90/p99）：
        实测中实体尺寸高度集中（30k 图：42.4~57.1 单位），p50/p90/p99 退化成
        (45.72, 56.57, 57.13)，三档几乎重合，缩放时无法逐档降级。

    为什么不用瓦片边长的分数（旧实现 ts/64, ts/16, ts/4）：
        ts=2000 时阈值是 (31, 125, 500)，而实体多为 42~57 单位，
        几乎全部落在同一桶，分桶完全失效（190k/200k 在 level=1 后仍都要描边）。

    改用尺寸范围 [p1, p99.5] 的等比分级，并保证相邻档至少 2.5 倍：
        尺寸相近的图纸上整批一起降级（正确行为，本来就没有可分级的粒度）；
        尺寸差异大的真实图纸上则能把小件逐档转成点，保住帧率。
    """
    valid = ext[np.isfinite(ext) & (ext > 0.0)]
    if valid.size < 8:
        s = float(np.median(valid)) if valid.size else 1.0
        s = max(s, 1e-6)
        return (0.0, s, s * 2.5, s * 6.25)

    lo = float(np.percentile(valid, 1.0))
    hi = float(np.percentile(valid, 99.5))
    lo = max(lo, 1e-6)
    hi = max(hi, lo * 1.0001)

    # 相邻档至少 2.5 倍，避免尺寸集中时三档重合
    ratio = max(hi / lo, 2.5)
    r = ratio ** (1.0 / (LOD_BUCKETS - 1))
    return (0.0, lo, lo * r, lo * r * r)


#: 屏幕空间虚线图案（像素）
_DASH_PRESETS = {
    "CONTINUOUS": (),
    "DASHED": (6.0, 3.0),
    "DASHED2": (4.0, 2.0),
    "DASHEDX2": (12.0, 6.0),
    "HIDDEN": (4.0, 2.0),
    "HIDDEN2": (2.5, 1.5),
    "HIDDENX2": (8.0, 4.0),
    "CENTER": (12.0, 3.0, 2.0, 3.0),
    "CENTER2": (8.0, 2.0, 1.0, 2.0),
    "CENTERX2": (24.0, 6.0, 4.0, 6.0),
    "DASHDOT": (8.0, 3.0, 0.5, 3.0),
    "DASHDOT2": (5.0, 2.0, 0.5, 2.0),
    "DASHDOTX2": (16.0, 6.0, 1.0, 6.0),
    "DOT": (0.5, 3.0),
    "DOT2": (0.5, 2.0),
    "DOTX2": (1.0, 4.0),
    "PHANTOM": (14.0, 3.0, 3.0, 3.0, 3.0, 3.0),
    "DIVIDE": (10.0, 3.0, 3.0, 3.0),
    "BORDER": (8.0, 3.0, 2.0, 3.0, 2.0, 3.0),
}


def _dash_pattern(doc, ltype: str) -> tuple[float, ...]:
    """线型名 → 屏幕空间虚线图案（像素）。"""
    if not ltype:
        return ()
    up = ltype.upper()
    if up in _DASH_PRESETS:
        return _DASH_PRESETS[up]
    try:
        # 快速打开时 ezdxf 未加载，不能查线型表；预置图案已覆盖常用线型。
        ez = getattr(doc, "doc", None)
        if ez is None:
            return ()
        lt = ez.linetypes.get(ltype)
        pat = lt.simplified_line_pattern()
        return tuple(max(abs(v) * 3.0, 0.5) for v in pat) if pat else ()
    except Exception:
        return ()


def _nice_step(raw: float) -> float:
    if raw <= 0 or raw != raw or math.isinf(raw):
        return 1.0
    exp = math.floor(math.log10(raw))
    base = 10.0 ** exp
    for m in (1, 2, 5, 10):
        if raw <= m * base:
            return m * base
    return 10.0 * base
