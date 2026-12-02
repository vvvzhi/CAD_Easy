"""命令基类 + 事务：唯一的修改入口。

═══ 为什么所有修改都要过命令层 ═══
撤销、脏标记、增量保存的 patch 三者要同时成立。若允许某处代码绕过
命令直接改数组，就会出现「撤销回不去」「保存丢改动」这类只在特定
路径上复现的缺陷。因此约定：**只有 `Transaction` 能写数组**。

═══ 一次操作 = 一个 EditSet = 一个撤销单位 ═══
`Transaction` 在进入时记录「改动前的值」，退出时把记录打包成
`EditSet` 压栈。命令自身只负责"改成什么"，不必关心历史。

为什么要「先记录再修改」而不是「改完再算逆」：
    逆运算（如圆弧角度减 90°）有浮点误差，一次撤销就对不齐了。
    记录原值再写回，撤销是精确还原。

═══ 与 G2 增量保存的衔接 ═══
事务提交时会把改过的列值登记进 `Document._pending_patch`
（行号 → {组码: 值}）。保存时 `_patch_provider` 从这里取，
`fast_write.patch_tags` 只替换这些组码，其余字节零拷贝。
若某处改动无法用组码表达（增删实体），则置 `structural_change`，
保存自动退回完整路径——宁可慢，不能丢数据。
"""

from __future__ import annotations

import numpy as np

from .delta import Delta, EditSet


class CommandError(Exception):
    """命令无法执行（参数非法、实体不支持等）。"""


class Command:
    """所有命令的基类。

    生命周期由 `Transaction` 驱动：
        prepare(tx)  记录原值、写数组（必须通过 tx 写）
        commit()     收尾（返回给界面的消息等）
    """

    #: 显示在「撤销 xxx」里的名字
    name = "操作"

    #: 该命令是否**修改既有实体**（删除/移动/旋转/缩放/夹点/改文字）。
    #: 锁定图层上不允许这类操作，但允许「新建实体」——AutoCAD 的锁定语义
    #: 就是「可见、可捕捉、可作为绘制参照，但不可改」。见 `Editor.run`。
    edits_entities = False

    #: 该命令要改的实体句柄（供锁定图层检查与撤销提示使用）。
    #: 子类覆盖 `target_handles()` 比在 `__init__` 里存一份更灵活：
    #: 有些命令（如 COPY）的源句柄在别处。

    def __init__(self) -> None:
        self.tx: Transaction | None = None
        #: 由 `apply` 注入（子类通过它按行号读写列式数组）
        self.table = None

    def apply(self, tx: "Transaction") -> str:
        """执行命令。子类实现 `_run`，不要覆盖本方法。"""
        self.tx = tx
        self.table = tx.table        # 子类普遍要按行号读写列
        # 事务名取自命令，这样「撤销」能显示用户看得懂的操作名
        tx.name = getattr(self, "name", "操作")
        msg = self._run(tx)
        self.tx = None
        self.table = None
        return msg or self.name

    def _run(self, tx: "Transaction") -> str | None:
        raise NotImplementedError

    def target_handles(self) -> list[str]:
        """本命令将修改的实体句柄。锁定图层检查用它。"""
        return []


class Transaction:
    """一次可撤销的修改。用上下文管理器保证异常时不留半截状态。"""

    def __init__(self, table, stack, name: str = "") -> None:
        self.table = table
        self.stack = stack
        #: 空串表示「等命令自己报上名字」（`apply` 之后才有）
        self.name = name
        self.deltas: list[Delta] = []
        self.rows: set[int] = set()
        self.structural = False
        self.bounds_changed = True
        #: 行号 → {组码: 值}，供 `_patch_provider` 增量写出
        self.patch: dict[int, dict] = {}
        self._done = False

    # ------------------------------------------------------------ 生命周期

    def __enter__(self) -> "Transaction":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            # 出异常：把已经写进去的改动撤回，避免留下半截状态
            self._rollback()
            return False
        self._finish()
        return False

    def _rollback(self) -> None:
        for d in reversed(self.deltas):
            try:
                d.apply(self.table, forward=False)
            except Exception:
                pass
        self.deltas.clear()
        self.patch.clear()

    def _finish(self) -> None:
        if self._done or not self.deltas:
            return
        self._done = True
        edit = EditSet(name=self.name or "操作", deltas=self.deltas,
                       rows=set(self.rows), structural=self.structural,
                       bounds_changed=self.bounds_changed)
        # 登记增量保存用的组码替换
        doc = getattr(self.table, "doc", None)
        if doc is not None and self.patch:
            pending = getattr(doc, "_pending_patch", None)
            if pending is None:
                pending = {}
                doc._pending_patch = pending
            # ═══ 必须先记下「登记前的值」再覆盖 ═══
            # `_pending_patch` 是绝对值缓存，撤销时没人回滚它。没有这份
            # 原值，「移动 +10 → 撤销 → 保存」会把 +10 写回磁盘（内存里
            # p0x 已是 0）—— 文件合法、audit 0 错，只有「编辑过又撤销过
            # 再保存」才复现。
            from .delta import _MISSING

            for r, vals in self.patch.items():
                r = int(r)
                cur = pending.get(r)
                for code, _v in vals.items():
                    edit.patch_prev[(r, code)] = (cur or {}).get(code, _MISSING)
                edit.patch[r] = dict(vals)
            for r, vals in self.patch.items():
                pending.setdefault(int(r), {}).update(vals)
            doc.dirty_rows.update(int(r) for r in self.patch)
            install_provider(doc)
        self.stack.push(edit)
        if doc is not None and self.structural:
            doc.structural_change = True
        if doc is not None:
            doc.modified = True

    # ------------------------------------------------------------ 写入

    def write(self, col: str, idx, value, row: int | None = None,
              codes: dict | None = None) -> None:
        """写一列，并记录撤销信息。

        col    列名（`editable.EditTable._COLUMNS`）
        idx    下标（int / slice / ndarray）
        value  新值
        row    受影响的实体行（用于渲染失效与 patch）
        codes  这个改动对应哪些 DXF 组码，用于增量保存
        """
        arr = self.table.col(col)
        old = arr[idx]
        # int 下标取到的是**视图**（例如 `aabb[row]` 是 4 元素的行视图），
        # 底下 `arr[idx] = value` 会就地改掉它，撤销栈里存的「旧值」就变成了
        # 新值——撤销看起来执行了却毫无变化。必须拷贝。
        if isinstance(old, np.ndarray):
            old = old.copy()
        self.deltas.append(Delta(col=col, idx=idx, old=old, new=value))
        arr[idx] = value
        if row is not None:
            self.rows.add(row)
            if codes:
                self.patch.setdefault(row, {}).update(codes)

    def write_col(self, col: str, idx, value, rows,
                  codes_fn=None) -> None:
        """批量写（一次记录，避免每个元素一个 Delta）。"""
        arr = self.table.col(col)
        old = arr[idx]
        if isinstance(old, np.ndarray):
            old = old.copy()
        self.deltas.append(Delta(col=col, idx=idx, old=old, new=value))
        arr[idx] = value
        for r in rows:
            self.rows.add(r)
            if codes_fn is not None:
                c = codes_fn(r)
                if c:
                    self.patch.setdefault(r, {}).update(c)

    def mark_structural(self) -> None:
        self.structural = True

    def record_append(self, n_before: int, geoms=None) -> None:
        """记录「追加了若干行」的逆向操作，并保存可重放的内容。

        追加实体不写既有列，因此不会产生 Delta；但撤销必须能把这些
        行摘掉。做法是记一条特殊 Delta：``col=""``、``idx="append"``、
        ``old=追加前的行长``。撤销时把各列截断回原长度。

        为什么不用逐个 Delta 删列：追加同时改十几个列，逐个记会让撤销
        顺序变得敏感；截断到统一长度是原子的。

        ``geoms`` 是本次追加的几何描述列表。存它是为了让**重做**能真的
        把实体画回来——不存的后果是「重做后什么也没发生」，用户会以为
        软件坏了。几何描述是小字典（几个浮点数），代价可以忽略。
        """
        self.deltas.append(Delta(col="", idx="append",
                                old=int(n_before),
                                new=list(geoms or [])))
        self.structural = True

    def note_row(self, row: int, codes: dict | None = None) -> None:
        self.rows.add(row)
        if codes:
            self.patch.setdefault(row, {}).update(codes)

    # ------------------------------------------------------------ 回滚
    #
    # 回滚只靠 `_rollback()` 里的逐条 Delta。早先另有一份「按列整体快照」
    # （`_capture` 在首次触碰某列时 `arr.copy()`），本意是异常回滚的第二道
    # 保险，实际代价是每次移动一条 LINE 都要复制 5 列共 12MB：
    # 实测 p0x/p0y/p1x/p1y 各 0.87ms + aabb 3.0ms ≈ 6.5ms，占了 P6 预算
    # 的五分之一。而 `_rollback` 从没用过它，现在删掉。


# ══════════════════════════════════════════════════════════════════
# 增量保存：行号 → 组码替换
# ══════════════════════════════════════════════════════════════════

# 早先这里有一个 `_make_provider()`：它在 `Transaction._finish()` 里被
# 调用来填 `doc._patch_provider`，但**永远返回** `lambda row: None`。
# 后果很隐蔽：`_can_save_fast()` 的第三条否决只看「provider 是否为
# None」，看见一个永远返回 None 的 provider 就以为「改动可以被表达」，
# 于是走快速路径——而那个 provider 什么也没做，所有改动被静默丢弃。
# 现在只保留 `install_provider`（它真的会读 `_pending_patch`）。


def install_provider(doc) -> None:
    """把 `_pending_patch` 接成 `Document._patch_provider`。

    独立成函数是因为 `_pending_patch` 只在第一次编辑时才建；
    放在 `Document.__init__` 里会让「只读打开」也带上一个闭包。
    """
    pending = getattr(doc, "_pending_patch", None)
    if pending is None:
        return

    def provider(row: int):
        return pending.get(row)

    doc._patch_provider = provider


# ══════════════════════════════════════════════════════════════════
# 渲染失效：精确的局部重建
# ══════════════════════════════════════════════════════════════════

def invalidate_rows(render_pipeline, doc, rows: set[int]) -> None:
    """把改过的实体从瓦片里摘掉再重填，而不是重建整张网格。

    全量 `grid.build(200k)` 需要 1.3–2.4s，而 P6 要求单实体编辑
    ≤30ms。这里只处理「脏实体原本在哪些瓦片里」+「现在应该在哪
    些瓦片里」，其余瓦片原封不动。
    """
    if not rows:
        return
    grid = render_pipeline.grid
    try:
        grid.rebuild_rows(render_pipeline, doc, sorted(rows))
    except AttributeError:
        # 还没有增量接口：退回全量（正确性优先，慢但不崩）
        render_pipeline.invalidate()
        render_pipeline.ensure_built(doc)
        return
    render_pipeline.rasters.clear()
