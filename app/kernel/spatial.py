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
        #
        # ═══ 槽号不是恒定的：删除只标墓碑，惰性压缩（P-5） ═══
        # 早先 `_drop_override` 每删一条就 `keep` 掩码重建整份数组，再重建
        # 整张 `_over_map`——O(k) per 删除，删 k 条就是 O(k²)。实测
        # （docs/REVIEW_2026-12.md P-5）：
        #
        #     删 100 条  1.5ms      删 1000 条  88.5ms
        #     删 500 条 22.6ms      删 2000 条 344.4ms
        #
        # 比值持续翻倍 = 典型 O(k²)，用户感知为「框选移动一片再删掉，卡一下」。
        # 现在删除只做两件事：`_over_alive[slot] = False`（O(1)）和从
        # `_over_map` 里摘掉；`_over_free.size > 4 × alive` 时才整体压缩一次，
        # 摊还到每次删除是 O(1)。查询用 `_over_alive` 掩码过滤。
        self._over_free: np.ndarray = np.zeros(0, dtype=np.int64)
        self._over_box: np.ndarray = np.zeros((0, 4), dtype=np.float64)
        self._over_map: dict[int, int] = {}
        #: 每个槽是否仍有效（False = 墓碑，等待惰性压缩）
        self._over_alive: np.ndarray = np.zeros(0, dtype=bool)
        #: 已分配的槽数（含墓碑），也是下一个新槽的下标
        self._over_used: int = 0
        #: 存活槽计数，压缩阈值判定用
        self._over_n_alive: int = 0
        #: 已删除的条目（逻辑删除，查询时排除）
        self._dead: set[int] = set()
        #: `_dead` 的 numpy 缓存（`dead_array` 的产物），set 一变就置 None。
        #: 每次查询都 `np.fromiter(dead)` 重建 100k 数组要 7ms——捕捉热路径
        #: 鼠标每动一次就付一次（P-5 实测 7.05ms → 1.75ms）。
        self._dead_arr: np.ndarray | None = None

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
            slot = self._over_used
            # 容量按倍数增长，避免每次 append 都整份复制（P-6：3000 次
            # add_override 用 `np.append` 实测 33ms，全是重新分配）。
            if slot >= self._over_free.size:
                self._reserve_overlay(slot + 1)
            self._over_used = slot + 1
            self._over_free[slot] = index
            self._over_box[slot] = box
            self._over_alive[slot] = True
            self._over_map[index] = slot
            self._over_n_alive += 1
        else:
            self._over_box[slot] = box
            if not self._over_alive[slot]:
                self._over_alive[slot] = True
                self._over_n_alive += 1
        self._dead.discard(index)
        self._dead_arr = None

    def _reserve_overlay(self, need: int) -> None:
        """把 overlay 容量扩到至少 `need`（按 2 倍增长，摊还 O(1)）。"""
        cap = self._over_free.size
        if cap >= need:
            return
        new = max(8, cap * 2, need)
        free = np.zeros(new, dtype=np.int64)
        box = np.zeros((new, 4), dtype=np.float64)
        alive = np.zeros(new, dtype=bool)
        if self._over_used:
            free[:self._over_used] = self._over_free[:self._over_used]
            box[:self._over_used] = self._over_box[:self._over_used]
            alive[:self._over_used] = self._over_alive[:self._over_used]
        self._over_free = free
        self._over_box = box
        self._over_alive = alive

    def remove_override(self, index: int) -> None:
        """撤销某条目的覆盖（删除实体时用）。"""
        self._dead.add(index)
        self._dead_arr = None
        self._drop_override(index)

    def _drop_override(self, index: int) -> None:
        """仅移除覆盖记录，不改 dead 状态。O(1)（墓碑 + 惰性压缩）。

        ═══ 为什么不立刻压缩 ═══
        立刻压缩要重建 `_over_free`/`_over_box` 并重排整张 `_over_map`，
        删 k 条就是 O(k²)（2000 条实测 344ms）。标墓碑只是两次写入；
        槽位浪费到「墓碑超过存活数 3 倍」时才整体压缩一次，摊还 O(1)。
        压缩后槽号全变，所以 `_over_map` 必须整表重建——但那时只做一次。
        """
        slot = self._over_map.pop(index, None)
        if slot is None:
            return
        if self._over_alive[slot]:
            self._over_alive[slot] = False
            self._over_n_alive -= 1
        # 惰性压缩：有效槽不足 1/4 时整体重排。阈值取 4 倍是为了让压缩
        # 成本（O(used)）摊到每次删除后仍是常数级——每次删除最多使
        # used 减 1，压缩一次至少要 3 次删除才不会立刻再触发。
        used = self._over_used
        if used >= 8 and self._over_n_alive * 4 <= used:
            self._compact_overlay()

    def _compact_overlay(self) -> None:
        """把存活槽压到前段，重建槽号映射。仅在墓碑过半时调用。"""
        alive = self._over_alive[:self._over_used]
        if self._over_n_alive == 0:
            self._over_free = np.zeros(0, dtype=np.int64)
            self._over_box = np.zeros((0, 4), dtype=np.float64)
            self._over_alive = np.zeros(0, dtype=bool)
            self._over_used = 0
            self._over_map.clear()
            return
        keep = np.flatnonzero(alive)
        self._over_free = self._over_free[keep].copy()
        self._over_box = self._over_box[keep].copy()
        self._over_alive = np.ones(keep.size, dtype=bool)
        self._over_used = keep.size
        self._over_map = {int(f): k
                          for k, f in enumerate(self._over_free.tolist())}
        self._over_n_alive = keep.size

    def dead_array(self) -> np.ndarray:
        """已删除行号的 int64 数组（按需构建，缓存到 `_dead` 变化为止）。

        调用方不要修改返回值——它是共享缓存。
        """
        arr = self._dead_arr
        if arr is None:
            if not self._dead:
                arr = np.zeros(0, dtype=np.int64)
            else:
                arr = np.fromiter(self._dead, dtype=np.int64,
                                  count=len(self._dead))
            self._dead_arr = arr
        return arr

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
                self._dead_arr = None
                self._drop_override(i)
                continue
            if i in dead:
                self._dead.add(i)
                self._dead_arr = None
                self._drop_override(i)
                continue
            self.add_override(i, aabbs[i])

    def _merge_overlay(self, base: np.ndarray, xmin: float, ymin: float,
                       xmax: float, ymax: float) -> np.ndarray:
        """把 overlay 命中的条目并入查询结果，并剔除已删除的条目。"""
        used = self._over_used
        if used:
            ob = self._over_box[:used]
            m = ((ob[:, 0] <= xmax) & (ob[:, 2] >= xmin)
                 & (ob[:, 1] <= ymax) & (ob[:, 3] >= ymin))
            if self._over_n_alive < used:
                # 有墓碑：把已删除的槽一并排除（墓碑的 box 是陈旧值，
                # 但可能仍与该矩形相交，必须显式筛掉）。
                m &= self._over_alive[:used]
            if m.any():
                extra = self._over_free[:used][m].astype(np.int64)
                if self._dead:
                    extra = extra[~np.isin(extra, self.dead_array())]
                if extra.size:
                    base = np.union1d(base.astype(np.int64), extra) \
                        if base.size else extra
        if self._dead and base.size:
            # `dead_array()` 有缓存：100k 删除集重建一次 2.9ms，
            # 每次查询都重建就是 7ms（捕捉热路径每帧一次）。
            base = base[~np.isin(base.astype(np.int64), self.dead_array())]
        return base.astype(np.int32, copy=False)

    def clear_overrides(self) -> None:
        """全量重建后调用（覆盖已经写进主索引）。"""
        self._over_free = np.zeros(0, dtype=np.int64)
        self._over_box = np.zeros((0, 4), dtype=np.float64)
        self._over_alive = np.zeros(0, dtype=bool)
        self._over_used = 0
        self._over_n_alive = 0
        self._over_map.clear()
        self._dead.clear()
        self._dead_arr = None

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
