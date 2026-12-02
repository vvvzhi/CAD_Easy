"""撤销用的增量记录（Delta）。

═══ 为什么是 Delta 而不是快照 ═══
快照法保存「操作前后的完整实体状态」。200k 图纸里移动一条线，
若按整图快照存 300 次就是 300×30MB——R6 风险（撤销栈爆内存）立即发生。

Delta 只记「哪个实体的哪个字段从 A 变成 B」。同一操作的 Delta 会被
打包成一个 `EditSet`，撤销时整体逆转。移动 1 个实体约 120 字节。

═══ 为什么字段用「列名 + 下标」而不是属性名 ═══
快速路径的真相是列式 numpy 数组（`FastEntities`），不是 ezdxf 对象。
Delta 直接指向列与下标，撤销就是 `col[idx] = old`——不做任何反算。
圆弧「角度减 90°」这类逆运算有浮点误差，而列级写回没有。

═══ 内存上限怎么算 ═══
不估算 numpy 的实际占用，而是记「本次编辑触及了多少个数值」
（`n_values`）并乘以 8 字节。多段线顶点池是扁平数组，一个实体可能
触及几千个值，估算必须来自真实计数而不是固定常数。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import numpy as np

#: 撤销栈上限来自 `config`（单一真相源）。早期这里重复定义 200/300MB，
#: 改 `config.py` 完全不起作用 —— 用户以为调大了上限，实际没变。
from .. import config

MAX_STEPS = config.UNDO_MAX_STEPS
MAX_BYTES = config.UNDO_MAX_BYTES


@dataclass(slots=True)
class Delta:
    """一处列级改动：``cols[name][idx]`` 从 ``old`` 变成 ``new``。

    ``idx`` 可以是 int，也可以是切片/np.ndarray（顶点池是连续区间时
    用切片最省事）。`old`/`new` 可以是标量或与 idx 同形的数组。
    """

    col: str
    idx: object
    old: object
    new: object

    @property
    def n_values(self) -> int:
        idx = self.idx
        if isinstance(idx, (int, np.integer)):
            return 1
        if isinstance(idx, slice):
            # 顶点池切片：长度由 old/new 数组给出
            return int(np.size(self.old))
        return int(np.size(idx))

    def apply(self, table: dict, forward: bool) -> None:
        """把改动写入（forward=True）或撤回（forward=False）表 `table`。"""
        arr = table[self.col]
        value = self.new if forward else self.old
        arr[self.idx] = value


@dataclass(slots=True)
class EditSet:
    """一次用户操作产生的全部改动（一个撤销单位）。"""

    name: str
    deltas: list[Delta] = field(default_factory=list)
    #: 受影响的实体行（渲染局部失效用）
    rows: set[int] = field(default_factory=set)
    #: 是否改变了实体数量/图层表（增量保存不再可行）
    structural: bool = False
    #: 几何以外的派生数据是否失效（AABB、空间索引）
    bounds_changed: bool = True
    #: 本操作登记进 `Document._pending_patch` 的 ``{行号: {组码: 值}}``。
    #: 撤销时必须按 `patch_prev` 还原，否则「移动 +10 → 撤销 → 保存」
    #: 会把被撤销的位置又写回磁盘（实测：内存 p0x 回到 0，磁盘仍是 10）。
    patch: dict = field(default_factory=dict)
    #: 登记前的原值：``{(行号, 组码): 旧值}``；``_MISSING`` 表示原本没有。
    patch_prev: dict = field(default_factory=dict)

    @property
    def n_bytes(self) -> int:
        # 8 字节/数值，再加每个 Delta 约 200 字节的对象开销。
        # 估算不必精确，只需保证「大操作」不会被严重低估。
        vals = sum(d.n_values for d in self.deltas)
        return vals * 8 + len(self.deltas) * 200

    def undo(self, table: dict) -> None:
        # 逆序撤回：同一列被多次写入时顺序很关键
        for d in reversed(self.deltas):
            if d.col == "":
                if d.idx == "append":
                    _truncate(table, int(d.old))
                elif d.idx == "undelete":
                    _undelete(table, d.old)
                elif _is_layer(d):
                    _apply_layer(table, d, forward=False)
                continue
            d.apply(table, forward=False)
        _restore_patch(table, self, forward=False)

    def redo(self, table: dict) -> None:
        _restore_patch(table, self, forward=True)
        for d in self.deltas:
            if d.col == "":
                if _is_layer(d):
                    _apply_layer(table, d, forward=True)
                elif d.idx == "undelete":
                    _redelete(table, d.old)
                elif d.idx == "append":
                    # `new` 存的是被追加实体的几何描述（见
                    # `Transaction.record_append`）。重放即再追加一次——
                    # 不存内容就只能「重做后什么也没发生」。
                    _reappend(table, d.new or [])
                continue
            d.apply(table, forward=True)


class _AppendSink:
    """`_append_row` 需要的最小事务接口（重做追加时用）。

    不引用 `base.Transaction`：重做发生在命令层之外，没有事务在跑；
    这里只提供 `_append_row` 真正用到的三样东西。
    """

    __slots__ = ("table", "rows", "patch", "structural", "doc")

    def __init__(self, table, doc) -> None:
        self.table = table
        self.rows = set()
        self.patch = {}
        self.structural = True
        #: ═══ 必须挂上文档 ═══
        #: `_register_dim_payloads` 是按 `t.doc` 找登记处的。早先这里不存
        #: doc（`__init__` 收了却丢掉），于是**重做**时走 `_append_rows`
        #: 却没人把标注/克隆字节重新登记到 `_dim_payloads` —— 撤销掉一条
        #: 追加的标注、再重做、然后保存，那条标注的 DIMENSION 字节就不是
        #: 现成的，被当成普通实体交给 `append_entities_text` 写成一个
        #: 缺 `*Dn` 块的空壳。文件能打开、audit 0 错，标注就是不显示。
        self.doc = doc

    def note_row(self, row, codes=None) -> None:
        self.rows.add(row)
        if codes:
            self.patch.setdefault(row, {}).update(codes)


def _reappend(table, geoms) -> None:
    """重做「追加实体」：按存下来的几何描述一次性重新追加。

    必须一次性追加：`_append_rows` 把「每列各拼一次」压成一次整列
    拷贝，而逐条 `_append_row` 在 200k 图上是每条 46ms（23 列 × 整列
    复制）。100 个实体的重做实测 4530ms → 60ms。
    """
    from .draw import _append_rows

    if not geoms:
        return
    tbl = getattr(table, "_table", None) or table
    doc = _doc_of(table)
    sink = _AppendSink(tbl, doc)
    _append_rows(sink, list(geoms))
    if doc is not None:
        pending = getattr(doc, "_pending_patch", None)
        if pending is not None:
            for r, vals in sink.patch.items():
                pending.setdefault(r, {}).update(vals)
        doc.modified = True


#: 表示「登记前压根没有这个组码」。与 `fast_write._MISSING` 同义，
#: 这里独立定义一份，避免 delta 模块反向依赖 io 层。
_MISSING = object()


def _restore_patch(table, edit, forward: bool) -> None:
    """撤销 / 重做时同步 `Document._pending_patch`。

    ═══ 为什么必须做 ═══
    `_pending_patch` 是「行号 → 组码 → **值**」的**绝对值**缓存，在
    `Transaction._finish()` 里一次性写入。撤销只回滚了 numpy 列，没人管
    这份缓存 —— 于是「移动 +10 → 撤销 → 保存」写出来的仍是 +10 的位置：
    内存里 p0x 是 0，磁盘上是 10。文件语法合法、audit 0 错，而且
    只有「编辑过又撤销过再保存」才复现。

    `forward=True`（重做）用 `edit.patch` 重新覆盖；
    `forward=False`（撤销）用 `edit.patch_prev` 还原到登记前的值，
    原本没有该组码的就删掉。
    """
    doc = _doc_of(table)
    if doc is None:
        return
    pending = getattr(doc, "_pending_patch", None)
    if pending is None:
        if not forward:
            return
        pending = {}
        doc._pending_patch = pending

    if forward:
        for r, vals in edit.patch.items():
            pending.setdefault(int(r), {}).update(vals)
            doc.dirty_rows.add(int(r))
        _install(doc)
        return

    for (r, code), old in edit.patch_prev.items():
        r = int(r)
        cur = pending.get(r)
        if cur is None:
            continue
        if old is _MISSING:
            cur.pop(code, None)
        else:
            cur[code] = old
        if not cur:
            pending.pop(r, None)
        else:
            # 撤销把 patch 还原成某个具体值（通常是「保存后撤销」把
            # 基准推进到已落盘值），必须重新标脏，否则下一次保存
            # 看不到改动，磁盘上留下的还是撤销前的值。
            doc.dirty_rows.add(r)
    _install(doc)


def _install(doc) -> None:
    """把 `_pending_patch` 重新接成 provider（模块内避免循环导入）。"""
    from .base import install_provider

    install_provider(doc)


def _doc_of(table):
    """从 dict 视图或表对象里取出 Document。"""
    doc = getattr(table, "doc", None)
    if doc is not None:
        return doc
    tbl = getattr(table, "_table", None)
    return getattr(tbl, "doc", None) if tbl is not None else None


def _is_layer(d: Delta) -> bool:
    """这条 Delta 是不是图层改动（见 `command/layers.py` 的 idx 约定）。"""
    idx = d.idx
    return (isinstance(idx, tuple) and bool(idx)
            and str(idx[0]).startswith("layer"))


def _apply_layer(table, d: Delta, *, forward: bool) -> None:
    """把图层 Delta 转交给 `command.layers`。

    ═══ 为什么要绕一道 ═══
    `delta.py` 不该 import `layers.py`（后者 import `base.py`，而
    `base.py` import `delta.py` —— 直接互相 import 会成环）。这里
    用惰性 import 打破环，代价只是第一次撤销多 1ms。
    """
    from .layers import apply_layer_delta

    doc = _doc_of(table)
    if doc is None:
        return
    apply_layer_delta(doc, d, forward=forward)


def _undelete(table, rows) -> None:
    """撤销删除：把行号恢复为存活（死行集与空间索引由 Document 统一维护）。"""
    doc = _doc_of(table)
    if doc is not None:
        doc.unmark_dead(rows)


def _redelete(table, rows) -> None:
    """重做删除：重新把行号标记为已删除。"""
    doc = _doc_of(table)
    if doc is not None:
        doc.mark_dead(rows)


def _truncate(table, n: int) -> None:
    """把列式数组**与注册表**一起截断到长度 n（撤销「追加实体」）。

    为什么必须同时截断注册表：`build()` 用 `len(registry)` 作为实体数
    `n`，却用 `fast.types` 派生的 `kind_l` 去索引。若两者不一致
    （fast 少一行、registry 多一行），`kind_l[r]` 直接 IndexError，
    渲染整体崩溃——实测「画 100 个图形后撤销全部，再重绘」必现。
    """
    fast = getattr(table, "F", None)
    doc = getattr(table, "doc", None)
    if fast is None:
        tbl = getattr(table, "_table", None)
        fast = getattr(tbl, "F", None) if tbl is not None else None
        doc = doc or getattr(tbl, "doc", None)
    if fast is None:
        return

    for name in ("handles", "types", "layers", "colors", "ltypes",
                 "lineweights", "aabb", "fallback", "p0x", "p0y", "p1x",
                 "p1y", "radius", "a0", "a1", "vert_x", "vert_y", "vert_b",
                 "vert_off", "vert_closed", "lwp_slot", "poly_slot", "text",
                 "t_height", "t_rot", "t_halign", "t_valign", "t_attach",
                 "t_width", "xlat_dx", "xlat_dy", "xform_a", "xform_k",
                 "baked_dx", "baked_dy", "baked_a", "baked_k"):
        arr = getattr(fast, name, None)
        if arr is None:
            continue
        if len(arr) > n:
            setattr(fast, name, arr[:n])

    # ── 子图元表也要截断 ──
    # `sub.off` 的长度契约是「行数 + 1」。追加的标注若不在撤销时一并
    # 摘掉，`off` 就比实体数长；渲染层用 `len(F)` 当行数去 `spans(r)`，
    # `r + 1` 越界 → IndexError；更隐蔽的是**重做**时 `extend_sub` 又接
    # 一次，子图元数量凭空翻倍（标注画两遍、线条叠得发黑）。
    sub = getattr(fast, "sub", None)
    if sub is not None:
        from ..render.fast_sub import truncate_sub

        fast.sub = truncate_sub(sub, n)

    _truncate_registry(doc, n)


def _truncate_registry(doc, n: int) -> None:
    """注册表收缩到 n 行（同时清掉被丢弃行的句柄映射）。"""
    reg = getattr(doc, "registry", None) if doc is not None else None
    if reg is None:
        return
    if len(reg) <= n:
        return
    keep = reg._handles[:n]
    dropped = reg._handles[n:]
    reg._handles = keep
    for h in dropped:
        reg._index.pop(h, None)
    for name in ("_aabb", "_layer_id", "_color", "_ltype_id",
                 "_lineweight", "_dxftype"):
        arr = getattr(reg, name, None)
        if arr is not None and len(arr) > n:
            setattr(reg, name, arr[:n])
    # 空间索引的覆盖层/死集里可能还留着被丢弃的行号
    sp = getattr(doc, "spatial", None)
    if sp is not None:
        for k in [k for k in getattr(sp, "_over_map", {}) if k >= n]:
            sp._dead.discard(k)
            sp._drop_override(k)
        dead_sp = getattr(sp, "_dead", None)
        if dead_sp:
            for k in [k for k in dead_sp if k >= n]:
                dead_sp.discard(k)
        # `_dead` 被就地增删，必须让 `dead_array()` 的缓存失效，
        # 否则查询会继续拿旧的 int64 数组（含已丢弃的行号）。
        sp._dead_arr = None


class UndoStack:
    """双限撤销栈（步数 200 / 内存 300MB）。

    超出任一限制时从**栈底**丢弃最老的操作并给出提示——丢最老的
    比丢最新的符合直觉：用户刚做的操作必须能撤销。
    """

    def __init__(self, max_steps: int = MAX_STEPS,
                 max_bytes: int = MAX_BYTES) -> None:
        self.max_steps = max_steps
        self.max_bytes = max_bytes
        self._undo: deque[EditSet] = deque()
        self._redo: list[EditSet] = []
        self._bytes = 0
        #: **累计**丢弃的步数（界面提示「更早的 N 步已无法撤销」）
        self.trimmed = 0
        #: 上一次 push 丢弃的步数（本次才丢的，用于即时提示）
        self.last_trimmed = 0
        self.dropped_redo = 0

    # ------------------------------------------------------------ 状态

    def __len__(self) -> int:
        return len(self._undo)

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def nbytes(self) -> int:
        return self._bytes

    def undo_name(self) -> str:
        return self._undo[-1].name if self._undo else ""

    def redo_name(self) -> str:
        return self._redo[-1].name if self._redo else ""

    # ------------------------------------------------------------ 入栈

    def push(self, edit: EditSet) -> None:
        """记录一次新操作。清空 redo（分叉即丢弃）。"""
        self.dropped_redo = len(self._redo)
        self._redo.clear()

        self._undo.append(edit)
        self._bytes += edit.n_bytes
        # 两个计数含义不同，不能混用：
        #   last_trimmed  本次 push 丢掉几步（即时提示）
        #   trimmed       累计丢掉几步（长期提示「更早的 N 步无法撤销」）
        # 早先只用一个每轮清零的变量，连丢 15 步最后只报 1 —— 等于没提示。
        self.last_trimmed = 0
        while self._undo and (
                len(self._undo) > self.max_steps
                or self._bytes > self.max_bytes):
            # 只有一步时不再丢：宁可临时超限，也不能让刚做的操作不可撤销
            if len(self._undo) == 1:
                break
            dropped = self._undo.popleft()
            self._bytes -= dropped.n_bytes
            self.last_trimmed += 1
        self.trimmed += self.last_trimmed

    # ------------------------------------------------------------ 出栈

    def pop_undo(self) -> EditSet | None:
        if not self._undo:
            return None
        edit = self._undo.pop()
        self._bytes -= edit.n_bytes
        self._redo.append(edit)
        return edit

    def pop_redo(self) -> EditSet | None:
        if not self._redo:
            return None
        edit = self._redo.pop()
        self._undo.append(edit)
        self._bytes += edit.n_bytes
        return edit

    def clear(self) -> None:
        self._undo.clear()
        self._redo.clear()
        self._bytes = 0
        self.trimmed = 0
        self.last_trimmed = 0
        self.dropped_redo = 0

    def describe(self) -> str:
        return (f"撤销 {len(self._undo)} 步 / 重做 {len(self._redo)} 步  "
                f"{self._bytes / 1e6:.1f}MB")
