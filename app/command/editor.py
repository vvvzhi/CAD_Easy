"""编辑器门面：命令执行、撤销/重做、渲染失效的唯一入口。

界面只和这个类打交道，不直接碰 `Command` / `Transaction` / 撤销栈。

═══ 一次编辑的完整链路 ═══
    editor.run(DeleteCommand([...]))
        → Transaction 记录原值
        → 命令写数组
        → commit：压撤销栈 + 登记 patch + 标脏
        → 局部失效渲染（只重填受影响的瓦片）
        → 返回给状态栏的消息

═══ 为什么渲染失效要精确到瓦片 ═══
全量 `ensure_built` 在 200k 上是 1305ms。若每次编辑都全量重建，
「画一条线要等 1.3 秒」——完全不可用。因此 `_refresh` 只重填
受影响的瓦片（实测单实体 <5ms）。
"""

from __future__ import annotations

import time

from .base import Command, CommandError, Transaction, install_provider
from .delta import UndoStack
from .draw import DeleteCommand, DrawCommand
from .grip import GripCommand
from .modify import CopyCommand, MoveCommand, RotateCommand, ScaleCommand
from .mirror import MirrorCommand
from .array import PolarArrayCommand, RectArrayCommand
from .offset import OffsetCommand
from .trim import TrimCommand
from .editable import EditError, EditTable
from .text import SetDimTextCommand, SetTextCommand
from .props import SetPropertiesCommand


class Editor:
    """某个文档的编辑上下文。文档切换时重建。"""

    def __init__(self, doc, canvas=None) -> None:
        self.doc = doc
        # 保存后需要把撤销栈里的 patch 基准推进到「已落盘的值」，
        # 否则「编辑 → 保存 → 撤销 → 再保存」磁盘上还是编辑后的值。
        doc._editor = self
        self.canvas = canvas
        self.table = EditTable(doc)
        self.stack = UndoStack()
        #: 最近一次编辑的耗时（毫秒），供状态栏/基准使用
        self.last_edit_ms = 0.0
        self.last_undo_ms = 0.0
        self.last_refresh_ms = 0.0
        #: 编辑后需要局部失效的行（一次操作内累积）
        self._pending_rows: set[int] = set()

    # ------------------------------------------------------------ 执行

    def run(self, cmd: Command) -> str:
        """执行一条命令并落到渲染。返回给用户的提示文字。"""
        self._guard_locked(cmd)
        t0 = time.perf_counter()
        tx = Transaction(self.table, self.stack)
        with tx:
            msg = cmd.apply(tx)
        self._commit(tx)
        self.last_edit_ms = (time.perf_counter() - t0) * 1000
        return msg

    def _guard_locked(self, cmd: Command) -> None:
        """锁定图层上的实体不可修改。放行则返回，否则抛 `CommandError`。

        ═══ 为什么检查放在这里而不是每个命令里 ═══
        锁定是**横切**规则：删除、移动、旋转、缩放、夹点、改文字全都适用。
        写进每个命令，漏一个就是「锁定形同虚设」，而且以后新增命令还会
        再漏。放在 `run()` 里，等于「所有命令的唯一必经点」，不可能绕过。

        ═══ 为什么锁层只挡「改」不挡「画」 ═══
        AutoCAD 的锁定语义是「可见、可捕捉、可作为绘制参照，但不能编辑」。
        若连新建也禁，锁定图层就失去了作为参照图层的用途 —— 用户锁住
        底图就是为了在上面描图。所以只看 `edits_entities`。
        """
        if not getattr(cmd, "edits_entities", False):
            return
        doc = self.doc
        layers = getattr(doc, "layers", None)
        reg = getattr(doc, "registry", None)
        if layers is None or reg is None:
            return
        try:
            handles = cmd.target_handles()
        except Exception:
            return
        if not handles:
            return
        blocked: list[str] = []
        for h in handles:
            row = reg.row_of(h)
            if row < 0:
                continue
            name = reg.layer_name(int(reg.layer_ids[row]))
            st = layers.get(name) if hasattr(layers, "get") else None
            if st is not None and st.locked:
                blocked.append(name)
        if blocked:
            uniq = sorted(set(blocked))
            raise CommandError(
                f"图层 {', '.join(uniq)} 已锁定，不能修改该层上的实体")

    # ------------------------------------------------------------ 图层
    #
    # 图层命令与实体命令走同一条 `run()`，因此撤销/重做自动生效。
    # 唯一的差别是收尾：图层改动不产生行级 patch，但可能改变**哪些
    # 实体该画**（可见性），所以必须让光栅缓存整片失效。

    def set_layer(self, name: str, **fields) -> str:
        """改一个图层的若干字段（on/frozen/locked/color/linetype/…）。"""
        from .layers import LayerCommand

        label = self._layer_label(fields)
        return self.run(LayerCommand({name: fields}, label=label))

    def set_layers(self, changes: dict[str, dict], *, label: str = "") -> str:
        """批量改多个图层（界面的「应用到选中行」用）。"""
        from .layers import LayerCommand

        return self.run(LayerCommand(changes, label=label or "修改图层"))

    def new_layer(self, name: str, *, color: int = 7,
                  linetype: str = "Continuous",
                  lineweight: int = -3) -> str:
        from .layers import NewLayerCommand

        return self.run(NewLayerCommand(name, color=color,
                                        linetype=linetype,
                                        lineweight=lineweight))

    def delete_layer(self, name: str, *, force: bool = False) -> str:
        from .layers import DeleteLayerCommand

        return self.run(DeleteLayerCommand(name, force=force))

    def set_current_layer(self, name: str) -> str:
        from .layers import SetCurrentLayerCommand

        return self.run(SetCurrentLayerCommand(name))

    @staticmethod
    def _layer_label(fields: dict) -> str:
        """把 `{on: False}` 之类翻成「关闭图层」这种可读名字。

        撤销提示会显示这个名字，写「修改图层」等于什么都没说 ——
        用户按 Ctrl+Z 时看不到自己撤的是哪一步。
        """
        names = {
            "on": ("显示图层", "关闭图层"),
            "frozen": ("解冻图层", "冻结图层"),
            "locked": ("解锁图层", "锁定图层"),
            "color": ("修改图层颜色", "修改图层颜色"),
            "linetype": ("修改图层线型", "修改图层线型"),
            "lineweight": ("修改图层线宽", "修改图层线宽"),
            "true_color": ("修改图层颜色", "修改图层颜色"),
            "plot": ("设置图层可打印", "设置图层不打印"),
        }
        for f, v in fields.items():
            pair = names.get(f)
            if pair is None:
                continue
            if isinstance(v, bool):
                return pair[0] if v else pair[1]
            return pair[0]
        return "修改图层"

    def _commit(self, tx) -> None:
        install_provider(self.doc)
        canvas = self.canvas
        if canvas is not None and getattr(tx, "structural", False):
            # 实体数变了：类型码缓存与选中高亮缓存都失效
            try:
                canvas.invalidate_kinds()
            except Exception:
                pass
        self._sync_spatial(tx.rows if tx is not None else set())
        self._refresh(tx.rows if tx is not None else set())

    # ------------------------------------------------------------ 撤销 / 重做

    def _rebuild_patch_after_history(self, edit) -> None:
        """撤销/重做后，按**当前**列值重建受影响行的 patch。

        保存会把 `_pending_patch` 的绝对组码值写进磁盘，使这份缓存的
        基准前移。撤销若只按 `patch_prev` 还原，可能得到「缓存被清空、
        内存已回退、磁盘还是旧值」的不一致状态 —— 下一次保存丢失撤销。
        几何列才是真相，这里在每次撤销/重做后按当前列值重建坐标类 patch。
        """
        doc = self.doc
        F = getattr(doc, "fast", None)
        if F is None:
            return
        from ..kernel.document import _patch_from_columns

        pending = getattr(doc, "_pending_patch", None)
        if pending is None:
            pending = {}
            doc._pending_patch = pending
        for r in edit.rows:
            if r < 0 or r >= len(F):
                continue
            base = pending.get(r) or {}
            vals = _patch_from_columns(F, r, base)
            pending[r] = vals
            doc.dirty_rows.add(r)
        self._sync_spatial(edit.rows)
        from .base import install_provider

        install_provider(doc)

    def undo(self) -> str:
        edit = self.stack.pop_undo()
        if edit is None:
            return "没有可撤销的操作"
        t0 = time.perf_counter()
        edit.undo(self._cols())
        self._apply_reverse(edit)
        self._rebuild_patch_after_history(edit)
        self.last_undo_ms = (time.perf_counter() - t0) * 1000
        return f"撤销：{edit.name}"

    def redo(self) -> str:
        edit = self.stack.pop_redo()
        if edit is None:
            return "没有可重做的操作"
        edit.redo(self._cols())
        self._apply_forward(edit)
        self._rebuild_patch_after_history(edit)
        self._refresh(edit.rows)
        return f"重做：{edit.name}"

    def _cols(self) -> dict:
        """撤销栈用的「列名 → 数组」。每次现取，因为编辑可能替换数组
        （例如 set_vertices 用 concatenate 造了新数组）。"""
        return _LiveColumns(self.table)

    def _apply_reverse(self, edit) -> None:
        """撤销后的收尾：恢复结构性/删除标记、失效渲染。"""
        # 结构性改动（增删实体）需要重建索引：实体数变了，
        # 撤销必须把「多出来的行」重新排除在外。
        if edit.structural:
            _trim_rows(self.doc, self.table)
        self._refresh(edit.rows, full=bool(edit.structural))

    def _apply_forward(self, edit) -> None:
        if edit.structural:
            _trim_rows(self.doc, self.table)

    # ------------------------------------------------------------ 渲染

    def _sync_spatial(self, rows) -> None:
        """把编辑后的 AABB 同步到空间索引 overlay。

        快速路径编辑会改 `F.aabb`（与 `_item_aabb` 共享内存），但 STR
        叶节点包围盒是构建快照。select/snap 先按叶节点粗筛，若不同步，
        移动后的实体在新位置点选/框选/捕捉不到（P0）。删除行同步到
        spatial dead，避免 `_dead_rows` 与空间索引双真相源漂移。
        """
        doc = self.doc
        F = getattr(doc, "fast", None)
        sp = getattr(doc, "spatial", None)
        if F is None or sp is None or not rows:
            return
        try:
            sp.sync_rows(F.aabb, rows, doc.dead_rows)
        except Exception:
            # 空间索引是派生缓存：同步失败不应让已生效的编辑回滚。
            pass

    def _refresh(self, rows: set[int], full: bool = False) -> None:
        """让渲染看到最新几何。优先局部，必要时全量。

        ═══ 为什么这里绝不能自增 `doc._revision` ═══
        `RenderPipeline.ensure_built` 用它判断「瓦片网格是否过期」。编辑
        之后网格并没过期（只是几块瓦片要重填），一旦自增，下一帧就会把
        200k 图纸整张重建——实测一帧 16ms → 2781ms，G3 的 P6（单实体
        编辑 ≤30ms）直接失效。所以：

            编辑 → `geom_revision` 不动，只 `grid.rebuild_rows` 局部重填
            重建索引/换文档 → `geom_revision` 自增，才允许整张重建
        """
        doc = self.doc
        doc.modified = True
        doc._revision += 1          # 供「是否有未保存改动」判定，不影响瓦片
        canvas = self.canvas
        if canvas is None:
            return
        t0 = time.perf_counter()
        pipe = canvas.pipeline
        # ═══ 图层改动：只清光栅，不重建网格 ═══
        # 开关/冻结一个图层会改变「哪些实体该画」，但**几何没变** ——
        # 瓦片里的路径、分片、AABB 全都还对。整张重建（200k 约 2.4s）
        # 是纯浪费；只要把光栅缓存整片丢掉，下一帧按新的可见性重画就行
        # （实测 176 块冷启动 106ms，一帧就收敛）。
        #
        # 颜色/线型/线宽同理：`_resolve_style` 每次光栅都会重新解析样式，
        # 但 `_style_lut` 是缓存 —— 它按 (颜色, 线宽) 做键，键本身没变，
        # 所以必须显式清掉，否则改完颜色画面纹丝不动。
        #
        # 用 `_layer_paint`（一次性）而不是 `_layer_dirty`（留到保存为止）：
        # 后者为真时，之后每一次「空行刷新」都会重复清光栅 —— 包括只改
        # 当前图层这种与画面无关的操作。消费即清，语义才准确。
        if not rows and getattr(doc, "_layer_paint", False):
            doc._layer_paint = False
            pipe.rasters.clear()
            lut = getattr(pipe, "_style_lut", None)
            if isinstance(lut, dict):
                lut.clear()
            # 虚线图案与图层线型绑定，但它们按**线型名**做键，键本身
            # 不会因为改线型而变（新线型名是新键），所以无需清。
            canvas.update()
            self.last_refresh_ms = (time.perf_counter() - t0) * 1000
            return
        if not rows:
            pipe.invalidate()
            pipe.ensure_built(doc)
        elif full and not self._grid_covers(pipe, rows):
            # 结构性改动**通常也能增量**：`rebuild_rows` 会重算受影响瓦片
            # 的成员（按 AABB 全量筛选），增删都表达得了。只有新几何跑到
            # 网格编码范围之外（画到图纸外很远）时，才必须整张重建——
            # 否则越界的瓦片键会被静默丢掉。
            pipe.invalidate()
            pipe.ensure_built(doc)
        else:
            ok = False
            try:
                ok = pipe.grid.rebuild_rows(pipe, doc, sorted(rows))
            except Exception:
                ok = False
            if not ok:
                pipe.invalidate()
                pipe.ensure_built(doc)
            else:
                # 只丢弃**被重填的瓦片**的光栅。全清会让下一帧 117 块
                # 全部冷启动（实测 106ms/帧，要三帧才收敛）；而一次编辑
                # 实际只改动 1–4 块，其余块的图完全没变。
                dirty = getattr(pipe.grid, "last_rebuilt", None)
                if dirty:
                    pipe.rasters.drop_keys(dirty)
                else:
                    pipe.rasters.clear()
        canvas.update()
        self.last_refresh_ms = (time.perf_counter() - t0) * 1000

    def _grid_covers(self, pipe, rows) -> bool:
        """这些实体的包围盒是否都落在瓦片网格范围内。"""
        grid = pipe.grid
        reg = getattr(self.doc, "registry", None)
        if reg is None:
            return False
        aabb = reg.aabb
        n = aabb.shape[0]
        for r in rows:
            if 0 <= r < n:
                if not grid.covers(aabb[r]):
                    return False
        return True

    # ------------------------------------------------------------ 便捷命令

    def draw_line(self, p0, p1) -> str:
        return self.run(DrawCommand("LINE", {"start": p0, "end": p1}))

    def draw_circle(self, c, r) -> str:
        return self.run(DrawCommand("CIRCLE", {"center": c, "radius": r}))

    def draw_arc(self, c, r, a0, a1) -> str:
        return self.run(DrawCommand(
            "ARC", {"center": c, "radius": r,
                    "start_angle": a0, "end_angle": a1}))

    def draw_polyline(self, pts, closed=False) -> str:
        return self.run(DrawCommand(
            "LWPOLYLINE", {"points": pts, "closed": closed}))

    def draw_dimension(self, kind: str, params: dict) -> str:
        """画一条标注。`kind` 用 `DIMLINEAR` 等大写名（与 DXF 一致）。"""
        return self.run(DrawCommand(str(kind).upper(), dict(params)))

    def draw_insert(self, name: str, point, *, scale: float = 1.0,
                    rotation: float = 0.0) -> str:
        """插入一个已有的块引用。

        `name` 必须是图纸里**已有**的块名（见 `kernel.blocks.block_infos`）。
        块定义不会被复制或修改 —— 只写一条 INSERT。
        """
        return self.run(DrawCommand("INSERT",
                                    dict(name=name, insert=point,
                                         scale_x=scale, scale_y=scale,
                                         rotation=rotation)))

    def draw_hatch(self, points, *, solid: bool = True,
                   pattern: str = "", scale: float = 1.0,
                   angle: float = 0.0) -> str:
        """在给定闭合边界内创建 HATCH（实心或图案填充）。

        `points` 是 2D 顶点序列；首尾重复点会自动去掉。`solid=True`
        生成实心填充；否则 `pattern` 必须是内置图案名（见
        `kernel.hatch_patterns.names()`），`scale` 为比例，`angle` 为
        图案旋转角（度）。图案值在写入 DXF 前完成 52/41 预变换。
        """
        return self.run(DrawCommand(
            "HATCH", dict(points=[tuple(p) for p in points],
                          solid=bool(solid), pattern=str(pattern or ""),
                          scale=float(scale), angle=float(angle))))

    def set_text(self, handle: str, text: str | None = None, *,
                 height: float | None = None,
                 rotation: float | None = None) -> str:
        return self.run(SetTextCommand(handle, text=text, height=height,
                                       rotation=rotation))

    def set_dim_text(self, handle: str, text: str | None = None, *,
                     height: float | None = None) -> str:
        return self.run(SetDimTextCommand(handle, text=text, height=height))

    def set_properties(self, handles, *, layer: str | None = None,
                       color: int | None = None, ltype: str | None = None,
                       lineweight: int | None = None) -> str:
        """批量改实体公共属性（图层/颜色/线型/线宽）。"""
        return self.run(SetPropertiesCommand(
            handles, layer=layer, color=color, ltype=ltype,
            lineweight=lineweight))

    def delete(self, handles) -> str:
        return self.run(DeleteCommand(list(handles)))

    def move(self, handles, dx, dy) -> str:
        return self.run(MoveCommand(list(handles), dx, dy))

    def rotate(self, handles, cx, cy, deg) -> str:
        return self.run(RotateCommand(list(handles), cx, cy, deg))

    def scale(self, handles, cx, cy, factor) -> str:
        return self.run(ScaleCommand(list(handles), cx, cy, factor))

    def copy(self, handles, dx, dy) -> str:
        return self.run(CopyCommand(list(handles), dx, dy))

    def mirror(self, handles, ax, ay, dx, dy, *, copy: bool = False) -> str:
        """关于过 (ax,ay)、方向 (dx,dy) 的直线镜像。"""
        return self.run(MirrorCommand(list(handles), ax, ay, dx, dy,
                                      copy=copy))

    def array_rect(self, handles, *, rows: int, cols: int,
                   row_spacing: float, col_spacing: float) -> str:
        """矩形阵列（源实体保留，生成 rows*cols-1 个副本）。"""
        return self.run(RectArrayCommand(
            list(handles), rows=rows, cols=cols,
            row_spacing=row_spacing, col_spacing=col_spacing))

    def array_polar(self, handles, cx, cy, *, count: int,
                    angle: float = 360.0) -> str:
        """环形阵列（源实体保留，生成 count-1 个副本）。"""
        return self.run(PolarArrayCommand(list(handles), cx, cy,
                                          count=count, angle=angle))

    def offset(self, handles, distance: float) -> str:
        """按距离偏移（正数向实体方向左侧）。"""
        return self.run(OffsetCommand(list(handles), distance))

    def trim(self, targets, cutters, px: float, py: float) -> str:
        """修剪：以 cutters 为界，保留 targets 上包含 (px,py) 的那一段。"""
        return self.run(TrimCommand(list(targets), list(cutters), px, py))

    def set_grip(self, handle: str, grip: int, x: float, y: float) -> str:
        """拖动夹点：把第 grip 个夹点移到 (x, y)。"""
        return self.run(GripCommand(handle, grip, x, y))

    def status(self) -> str:
        return (f"{self.stack.describe()}  "
                f"编辑 {self.last_edit_ms:.0f}ms / "
                f"撤销 {self.last_undo_ms:.0f}ms / "
                f"刷新 {self.last_refresh_ms:.0f}ms")


class _LiveColumns(dict):
    """把 `EditTable` 的列按名字暴露成 dict（撤销栈的 apply 接口）。

    撤销栈调 `table["vert_x"]`，而 `set_vertices` 这类操作会用
    `np.concatenate` **替换**整个数组对象。因此不能缓存数组引用，
    必须每次现取——缓存会让撤销写到已经没人引用的旧数组上，
    表现为「撤销了但画面没变」。
    """

    def __init__(self, table) -> None:
        super().__init__()
        self._table = table

    def __missing__(self, key):
        arr = self._table.col(key)
        return arr

    def __getitem__(self, key):
        return self._table.col(key)


def _trim_rows(doc, table) -> None:
    """结构性编辑撤销后，剔除超出实体数的残留行号。"""
    n = table.n
    dead = doc.dead_rows
    if dead:
        for r in list(dead):
            if r >= n:
                dead.discard(r)
    pending = getattr(doc, "_pending_patch", None)
    if pending:
        for r in list(pending):
            if r >= n:
                pending.pop(r, None)
    # 标注的保存载荷按行号登记。撤销掉一条追加的标注后，它的字节仍在
    # `_dim_payloads` 里；不清理的话下一次保存会把它**重新写进文件**
    # ——症状是「撤销掉标注、保存成功、重开后又出现了」。
    dims = getattr(doc, "_dim_payloads", None)
    if dims:
        for r in list(dims):
            if r >= n:
                dims.pop(r, None)
    # 复制的 INSERT/HATCH/SPLINE 走 `_clone_payloads`（整段克隆字节）。
    # 与上面同一类问题：撤销后残留在字典里，下次保存会把它**重新写进
    # 文件** —— 症状是「撤销掉的副本，保存后又出现了」。
    clones = getattr(doc, "_clone_payloads", None)
    if clones:
        for r in list(clones):
            if r >= n:
                clones.pop(r, None)
    doc.dirty_rows = {r for r in doc.dirty_rows if r < n}
