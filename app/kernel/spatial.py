"""packed R-tree 空间索引（批量装载，Sort-Tile-Recursive）。

为什么不用四叉树：
    CAD 图纸打开后几何基本静态，STR 批量装载一次成型，
    查询性能优于动态四叉树，且构建只需一次 O(n log n)。

数据结构：完全用 numpy 连续数组存储，避免 Python 对象开销。
"""

from __future__ import annotations

import numpy as np

from .. import config


class SpatialIndex:
    """静态 AABB 索引 + 小规模溢写列表。

    用法：
        idx = SpatialIndex()
        idx.build(aabbs)             # aabbs: (N, 4) float32/float64
        hits = idx.query(xmin, ymin, xmax, ymax)   # ndarray[int32] 下标
    """

    def __init__(self, leaf_size: int = config.RTREE_LEAF_SIZE) -> None:
        self.leaf_size = max(4, leaf_size)
        # 叶节点：每个节点的 AABB
        self._leaf_aabb = np.zeros((0, 4), dtype=np.float64)
        # 叶节点包含的条目下标，CSR 布局
        self._leaf_start = np.zeros(0, dtype=np.int32)
        self._leaf_end = np.zeros(0, dtype=np.int32)
        # 条目下标数组（按叶节点分组）
        self._items = np.zeros(0, dtype=np.int32)
        # 条目 AABB（按条目原下标排列，用于精确判定）
        self._item_aabb = np.zeros((0, 4), dtype=np.float64)

        self._built = False
        self._dirty = False

        # ---- 编辑溢出层（overlay）----
        # 单实体编辑若触发全量 STR 重建，200k 需 249–336ms，而 P6 要求
        # ≤30ms。这里把改动条目的 AABB 单独存一份，查询时合并结果。
        # 代价是查询多一点开销（实测 100 条 overlay 时 0.48→0.91ms，
        # 仍在 18ms 帧预算内），换来编辑 O(1)。
        self._over_free: np.ndarray = np.zeros(0, dtype=np.int64)
        self._over_box: np.ndarray = np.zeros((0, 4), dtype=np.float64)
        self._over_map: dict[int, int] = {}
        #: 已删除的条目（逻辑删除，查询时排除）
        self._dead: set[int] = set()

    # ------------------------------------------------------------ 构建

    def build(self, aabbs: np.ndarray) -> None:
        """STR 批量装载。aabbs: (N, 4) = (xmin, ymin, xmax, ymax)。"""
        aabbs = np.asarray(aabbs, dtype=np.float64).reshape(-1, 4)
        self._item_aabb = aabbs
        n = len(aabbs)
        if n == 0:
            self._leaf_aabb = np.zeros((0, 4))
            self._leaf_start = np.zeros(0, np.int32)
            self._leaf_end = np.zeros(0, np.int32)
            self._items = np.zeros(0, np.int32)
            self._built = True
            return

        n_leaves = max(1, int(np.ceil(n / self.leaf_size)))
        # Sort-Tile-Recursive
        cx = (aabbs[:, 0] + aabbs[:, 2]) * 0.5
        cy = (aabbs[:, 1] + aabbs[:, 3]) * 0.5
        n_slices = max(1, int(np.ceil(np.sqrt(n_leaves))))
        slice_size = int(np.ceil(n / n_slices))

        order = np.argsort(cx, kind="stable")
        leaf_groups: list[np.ndarray] = []
        for s in range(0, n, slice_size):
            sl = order[s:s + slice_size]
            sl = sl[np.argsort(cy[sl], kind="stable")]
            for g in range(0, len(sl), self.leaf_size):
                leaf_groups.append(sl[g:g + self.leaf_size])

        n_leaf = len(leaf_groups)
        leaf_aabb = np.zeros((n_leaf, 4), dtype=np.float64)
        starts = np.zeros(n_leaf, dtype=np.int32)
        ends = np.zeros(n_leaf, dtype=np.int32)
        items = np.zeros(n, dtype=np.int32)
        pos = 0
        for i, g in enumerate(leaf_groups):
            sub = aabbs[g]
            leaf_aabb[i] = (sub[:, 0].min(), sub[:, 1].min(),
                            sub[:, 2].max(), sub[:, 3].max())
            starts[i] = pos
            items[pos:pos + len(g)] = g
            pos += len(g)
            ends[i] = pos

        self._leaf_aabb = leaf_aabb
        self._leaf_start = starts
        self._leaf_end = ends
        self._items = items
        self._built = True

    # ------------------------------------------------------------ 查询

    def query(self, xmin: float, ymin: float, xmax: float, ymax: float) -> np.ndarray:
        """返回与矩形相交的条目下标（粗过滤，叶节点级别）。"""
        if not self._built or len(self._leaf_aabb) == 0:
            base = np.zeros(0, dtype=np.int32)
            return self._merge_overlay(base, xmin, ymin, xmax, ymax)
        la = self._leaf_aabb
        mask = (la[:, 0] <= xmax) & (la[:, 2] >= xmin) & \
               (la[:, 1] <= ymax) & (la[:, 3] >= ymin)
        hit_leaves = np.flatnonzero(mask)
        if len(hit_leaves) == 0:
            base = np.zeros(0, dtype=np.int32)
            return self._merge_overlay(base, xmin, ymin, xmax, ymax)

        parts = []
        items = self._items
        starts = self._leaf_start
        ends = self._leaf_end
        for li in hit_leaves:
            parts.append(items[starts[li]:ends[li]])
        cand = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int32)

        # 精确判定
        ia = self._item_aabb[cand]
        exact = (ia[:, 0] <= xmax) & (ia[:, 2] >= xmin) & \
                (ia[:, 1] <= ymax) & (ia[:, 3] >= ymin)
        out = cand[exact]
        return self._merge_overlay(out, xmin, ymin, xmax, ymax)

    # ------------------------------------------------------------ 编辑溢出层

    def add_override(self, index: int, aabb) -> None:
        """记录一个条目的新 AABB（编辑后调用）。O(1)。

        同一 index 重复修改只更新那一条，不会膨胀。
        """
        box = np.asarray(aabb, dtype=np.float64).reshape(4)
        slot = self._over_map.get(index)
        if slot is None:
            slot = self._over_free.size
            self._over_free = np.append(self._over_free, np.int64(index))
            self._over_box = (np.vstack([self._over_box, box[None, :]])
                              if self._over_box.size else box[None, :].copy())
            self._over_map[index] = slot
        else:
            self._over_box[slot] = box
        self._dead.discard(index)

    def remove_override(self, index: int) -> None:
        """撤销某条目的覆盖（删除实体时用）。"""
        self._dead.add(index)
        self._drop_override(index)

    def _drop_override(self, index: int) -> None:
        """仅移除覆盖记录，不改 dead 状态。"""
        slot = self._over_map.pop(index, None)
        if slot is None:
            return
        keep = np.ones(self._over_free.size, dtype=bool)
        keep[slot] = False
        self._over_free = self._over_free[keep]
        self._over_box = self._over_box[keep]
        # 重建下标映射（槽号变了）
        self._over_map = {int(f): k
                          for k, f in enumerate(self._over_free.tolist())}

    def sync_rows(self, aabbs: np.ndarray, rows, dead_rows=None) -> None:
        """把一批行的当前 AABB 同步到覆盖层。

        快速路径编辑会原地改 `F.aabb`（与 `_item_aabb` 共享内存），但不会
        更新 STR 叶节点包围盒。查询先按叶节点粗筛，叶节点陈旧会导致
        「移动后新位置选不中/捕捉不中」。这里把受影响行写入 overlay，
        让查询走当前 AABB；`_dead_rows` 同步到空间索引 dead 集。
        """
        dead = dead_rows if dead_rows is not None else set()
        for r in rows:
            i = int(r)
            if i < 0 or i >= len(aabbs):
                self._dead.discard(i)
                self._drop_override(i)
                continue
            if i in dead:
                self._dead.add(i)
                self._drop_override(i)
                continue
            self.add_override(i, aabbs[i])

    def _merge_overlay(self, base: np.ndarray, xmin: float, ymin: float,
                       xmax: float, ymax: float) -> np.ndarray:
        """把 overlay 命中的条目并入查询结果，并剔除已删除的条目。"""
        dead = self._dead
        if self._over_free.size:
            ob = self._over_box
            m = ((ob[:, 0] <= xmax) & (ob[:, 2] >= xmin)
                 & (ob[:, 1] <= ymax) & (ob[:, 3] >= ymin))
            if m.any():
                extra = self._over_free[m].astype(np.int64)
                if dead:
                    extra = extra[~np.isin(extra, np.fromiter(
                        dead, dtype=np.int64, count=len(dead)))]
                if extra.size:
                    base = np.union1d(base.astype(np.int64), extra) \
                        if base.size else extra
        if dead and base.size:
            base = base[~np.isin(base.astype(np.int64), np.fromiter(
                dead, dtype=np.int64, count=len(dead)))]
        return base.astype(np.int32 if base.size else np.int32)

    def clear_overrides(self) -> None:
        """全量重建后调用（覆盖已经写进主索引）。"""
        self._over_free = np.zeros(0, dtype=np.int64)
        self._over_box = np.zeros((0, 4), dtype=np.float64)
        self._over_map.clear()
        self._dead.clear()

    def query_bruteforce(self, xmin: float, ymin: float, xmax: float, ymax: float) -> np.ndarray:
        """线性扫描（测试用，验证 R-tree 正确性）。"""
        ia = self._item_aabb
        if len(ia) == 0:
            return np.zeros(0, dtype=np.int32)
        mask = (ia[:, 0] <= xmax) & (ia[:, 2] >= xmin) & \
               (ia[:, 1] <= ymax) & (ia[:, 3] >= ymin)
        return np.flatnonzero(mask).astype(np.int32)

    @property
    def size(self) -> int:
        return len(self._item_aabb)

    @property
    def leaf_count(self) -> int:
        return len(self._leaf_aabb)

    def stats(self) -> str:
        return (f"条目 {self.size}  叶节点 {self.leaf_count}  "
                f"叶容量 {self.leaf_size}")
