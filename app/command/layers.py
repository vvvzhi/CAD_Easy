"""图层命令：开关 / 冻结 / 锁定 / 颜色 / 线型 / 线宽 / 新建 / 当前图层。

═══ 为什么图层改动必须走命令层 ═══

图层状态在 `Document.layers`（`LayerTable`），不在列式实体数组里。
看起来「直接改 `LayerTable` 再重画」就够了 —— 实际有三个后果：

    ① **撤销记不住**。撤销栈只认 Delta（列名 + 下标），图层没有列。
    ② **保存丢改动**。增量保存只重写 ENTITIES 段的实体字节；
       图层在 TABLES 段，改完保存再打开会回到原状。
    ③ **重画范围搞不清**。改一个图层的颜色只需重光栅；改可见性还要
       连「可见实体数」一起重算；改当前图层则视图都不用动。

所以本模块做三件事：
    - 把图层状态的一次改动包成可撤销的 `EditSet`（用 Delta 的特殊
      通道记录「前值 / 后值」字典）
    - 给文档挂上 `_layer_dirty`，保存时由 `Document._layer_transform`
      在最末尾做一次字节级重写（见 `app/io/fast_layers.py`）
    - 按改动类型决定重画方式（见 `EditSet.repaint`）
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .base import Command, CommandError
from .delta import Delta, EditSet

#: 一次图层最多能改多少个（防止误传整张表）
_MAX_BATCH = 512


@dataclass
class LayerChange:
    """一个图层的一次改动：只记真正变了的字段。"""

    name: str
    old: dict = field(default_factory=dict)
    new: dict = field(default_factory=dict)


#: `LayerState` 里允许经界面修改的字段
LAYER_FIELDS = ("on", "frozen", "locked", "color", "linetype",
                "lineweight", "true_color", "plot")


#: 字段名 → (值 → 显示文字) 的可读映射。状态栏提示会原样显示，
#: 写「图层 X：on」等于什么都没说 —— 用户看不出自己是打开还是关闭。
_FIELD_TEXT = {
    "on": {True: "显示", False: "关闭"},
    "frozen": {True: "冻结", False: "解冻"},
    "locked": {True: "锁定", False: "解锁"},
    "plot": {True: "可打印", False: "不打印"},
}


def _field_text(field_name: str, value) -> str:
    table = _FIELD_TEXT.get(field_name)
    if table is not None and isinstance(value, bool):
        return table[value]
    if field_name == "color":
        return f"颜色 {value}"
    if field_name == "linetype":
        return f"线型 {value}"
    if field_name == "lineweight":
        return f"线宽 {value}"
    return f"{field_name}={value}"


def _snapshot(st, fields=None) -> dict:
    """取图层状态的字段快照（只取给定的字段）。"""
    out = {}
    for f in (fields or LAYER_FIELDS):
        if hasattr(st, f):
            out[f] = getattr(st, f)
    return out


class LayerCommand(Command):
    """修改图层状态。`kind` 来自界面，`name` 是要改的图层名。"""

    name = "修改图层"

    def __init__(self, changes: dict[str, dict], *, label: str = "") -> None:
        """changes: {图层名: {字段: 新值}}"""
        super().__init__()
        self.changes = changes
        self.name = label or "修改图层"
        #: 执行后填好的 LayerChange 列表（撤销要用）
        self.applied: list[LayerChange] = []

    def _run(self, tx) -> str:
        doc = getattr(tx.table, "doc", None)
        if doc is None:
            raise CommandError("没有文档")
        if len(self.changes) > _MAX_BATCH:
            raise CommandError(f"一次最多修改 {_MAX_BATCH} 个图层")

        lt = doc.layers
        changes: list[LayerChange] = []
        for name, fields in self.changes.items():
            if name not in lt.names():
                raise CommandError(f"图层不存在：{name}")
            st = lt.get(name)
            old = _snapshot(st)
            new = {}
            for f, v in fields.items():
                if f not in LAYER_FIELDS:
                    raise CommandError(f"图层字段不可改：{f}")
                if getattr(st, f) != v:
                    new[f] = v
            if new:
                changes.append(LayerChange(name=name, old=old, new=new))

        if not changes:
            # 没有实质变化：不留撤销步、不标脏。否则「点了同一个开关两下」
            # 会白占两个撤销槽，用户按 Ctrl+Z 看到的却是「什么也没发生」。
            self.applied = []
            return "图层没有变化"

        self.applied = changes
        for ch in changes:
            st = lt.get(ch.name)
            for f, v in ch.new.items():
                setattr(st, f, v)
        # 颜色/线型/线宽的改动不影响「实体在不在」，但都改变「怎么画」。
        # 选择掩码与光栅缓存都以 `_visible_version` 为键，统一 touch 最省心。
        lt.touch()
        # 只要改了 LAYER_FIELDS 里的任何一个字段，画面就可能变（开启/关闭
        # 是显隐，颜色/线型/线宽是画法）。全部视为需要重光栅。
        doc._layer_paint = True

        # ═══ 登记撤销 ═══
        # ═══ 为什么图层名要编进 `idx` 而不能另加字段 ═══
        # `Delta` 是 `@dataclass(slots=True)`，只能有 col/idx/old/new
        # 四个属性。想加 `target` 字段就得改全局的撤销数据结构 ——
        # 而图层只是它的一种「非列式」用法，不值得动那个结构。
        # 把名字编进 idx 元组（``("layer", 名字)``）既不占新字段，
        # 又让「一条 Delta 对应一个图层」这件事一目了然。
        for ch in changes:
            tx.deltas.append(Delta(col="", idx=("layer", ch.name),
                                   old=ch.old, new=ch.new))

        # ═══ 标记保存需要重写图层表 ═══
        doc._layer_dirty = True
        # 图层不是实体，但改了可见性会影响「哪些实体该画」。
        # 仍要标 structural：完整保存路径必须知道内存里的图层表优先。
        tx.mark_structural()
        # 图层改动不产生行级 patch
        n = len(changes)
        if n == 1:
            ch = changes[0]
            detail = "、".join(_field_text(f, v) for f, v in ch.new.items())
            return f"图层 {ch.name}：{detail}"
        return f"修改 {n} 个图层"


class NewLayerCommand(Command):
    """新建图层。"""

    name = "新建图层"

    def __init__(self, name: str, *, color: int = 7,
                 linetype: str = "Continuous", lineweight: int = -3) -> None:
        super().__init__()
        self.layer_name = name
        self.color = color
        self.linetype = linetype
        self.lineweight = lineweight

    def _run(self, tx) -> str:
        from ..kernel.layers import LayerState

        doc = getattr(tx.table, "doc", None)
        if doc is None:
            raise CommandError("没有文档")
        nm = (self.layer_name or "").strip()
        if not nm:
            raise CommandError("图层名不能为空")
        # AutoCAD 的图层名禁用字符。不拦的话写进 DXF 会成畸形标签。
        for bad in '<>/\\":;?*|,=':
            if bad in nm:
                raise CommandError(f"图层名不能含字符 {bad}")
        lt = doc.layers
        if nm in lt.names():
            raise CommandError(f"图层已存在：{nm}")
        # ═══ 线型必须在 LTYPE 表里定义 ═══
        # ezdxf 允许图层引用未定义的线型（audit 0 错，但会悄悄把引用
        # 改成 Continuous）；ODA 转 DWG 同样会改。这是 INSERT 缺 `100`
        # 标记的同类问题：文件合法、语义被静默修改。所以新建图层时
        # 只允许用文件里已有的线型；想用 DASHED 得先在 LTYPE 表里定义。
        known = {"BYLAYER", "BYBLOCK", "CONTINUOUS"}
        F = getattr(doc, "fast", None)
        if F is not None:
            try:
                _ids, names = F.ltype_ids()
                known.update(n.upper() for n in names)
            except Exception:
                pass
        # `F.ltype_ids()` 只含**实体用到**的线型，没被实体引用的
        # LTYPE 表定义它看不到（实测夹具只返回 BYLAYER）。完整表
        # 要从 ezdxf 文档取；快路径没建 ezdxf 时只能用前者，但
        # 三个内建线型始终放行。
        ed = getattr(doc, "doc", None)
        if ed is not None:
            try:
                known.update(l.dxf.name.upper() for l in ed.linetypes)
            except Exception:
                pass
        want = str(self.linetype or "Continuous").upper()
        if known and want not in known:
            raise CommandError(
                f"线型 {self.linetype} 未在本图纸中定义；"
                f"可用：{', '.join(sorted(known)[:8])}")

        st = LayerState(name=nm, color=int(self.color),
                        linetype=self.linetype,
                        lineweight=int(self.lineweight))
        lt._layers[nm] = st
        lt.touch()
        doc._layer_dirty = True
        doc._layer_paint = True
        if not hasattr(doc, "_new_layers") or doc._new_layers is None:
            doc._new_layers = {}
        doc._new_layers[nm] = st

        tx.deltas.append(Delta(col="", idx=("layer_new", nm),
                               old=None, new={"name": nm}))
        tx.mark_structural()
        return f"新建图层 {nm}"


class SetCurrentLayerCommand(Command):
    """切换当前图层（$CLAYER）。"""

    name = "当前图层"

    def __init__(self, name: str) -> None:
        super().__init__()
        self.layer_name = name

    def _run(self, tx) -> str:
        doc = getattr(tx.table, "doc", None)
        if doc is None:
            raise CommandError("没有文档")
        lt = doc.layers
        if self.layer_name not in lt.names():
            raise CommandError(f"图层不存在：{self.layer_name}")
        # ═══ 锁定的图层不能设为当前 ═══
        # 与「当前图层不能关闭」同一类陷阱：设为当前之后，用户画的每一条
        # 线都落在锁定层上，于是**刚画完就改不动**（`Editor._guard_locked`
        # 会拦住所有修改命令）。画面看起来正常，操作却处处失败，
        # 用户很难联想到是图层锁着。这里直接拒绝并说明原因。
        #
        # 注意这与「绘制命令本身不受锁层限制」不矛盾：锁层仍可作为参照，
        # 只是不能当**当前层**（当前层是新建实体的落点）。
        tgt = lt.get(self.layer_name)
        if tgt is not None and tgt.locked:
            raise CommandError(
                f"图层 {self.layer_name} 已锁定，不能设为当前图层；"
                "请先解锁")
        old = lt.current
        if old == self.layer_name:
            return f"当前图层已是 {old}"
        lt.set_current(self.layer_name)
        doc._layer_dirty = True
        tx.deltas.append(Delta(col="", idx=("layer_current", self.layer_name),
                               old=old, new=self.layer_name))
        tx.mark_structural()
        return f"当前图层：{self.layer_name}"


class DeleteLayerCommand(Command):
    """删除图层。

    ═══ 为什么默认拒绝删「有实体的图层」═══
    删掉图层后，该层上的实体要么跟着消失、要么被丢到图层 0 —— 两种
    都算静默数据变更。AutoCAD 自己也拒绝删除非空图层。这里照做，并且
    **明确报错**而不是「删了但实体没了」。
    """

    name = "删除图层"

    def __init__(self, name: str, *, force: bool = False) -> None:
        super().__init__()
        self.layer_name = name
        self.force = force

    def _run(self, tx) -> str:
        doc = getattr(tx.table, "doc", None)
        if doc is None:
            raise CommandError("没有文档")
        lt = doc.layers
        nm = self.layer_name
        if nm == "0":
            raise CommandError("不能删除图层 0")
        if nm not in lt.names():
            raise CommandError(f"图层不存在：{nm}")
        if lt.current == nm:
            raise CommandError(f"不能删除当前图层 {nm}")

        # 统计该层上的存活实体
        F = getattr(doc, "fast", None)
        used = 0
        if F is not None and F.layers is not None and len(F):
            ids, names = F.layer_ids()
            li = names.index(nm) if nm in names else -1
            if li >= 0:
                import numpy as np

                mask = ids == li
                dead = doc.dead_rows
                if dead:
                    keep = np.ones(len(ids), dtype=bool)
                    keep[list(dead)] = False
                    mask = mask & keep
                used = int(mask.sum())
        if used and not self.force:
            raise CommandError(f"图层 {nm} 上还有 {used} 个实体，不能删除")

        st = lt._layers.pop(nm)
        lt.touch()
        doc._layer_dirty = True
        doc._layer_paint = True
        if getattr(doc, "_deleted_layers", None) is None:
            doc._deleted_layers = {}
        doc._deleted_layers[nm] = st
        tx.deltas.append(Delta(col="", idx=("layer_del", nm),
                               old={"name": nm, "state": st}, new=None))
        tx.mark_structural()
        return f"删除图层 {nm}"


# ══════════════════════════════════════════════════════════════════
# 撤销 / 重做：把 Delta 的特殊通道翻成图层表操作
# ══════════════════════════════════════════════════════════════════

def apply_layer_delta(doc, d: Delta, *, forward: bool) -> bool:
    """执行 / 撤回一条图层 Delta。返回 True 表示已处理（调用方跳过默认路径）。

    由 `EditSet.undo/redo` 在遇到 ``col == ""`` 时先调它。放在这里而不是
    `delta.py` 里，是为了让 delta 模块不必认识 `LayerTable` 的形状 ——
    它只需要一句「非列式的 Delta 交给别人处理」。
    """
    if doc is None:
        return False
    lt = getattr(doc, "layers", None)
    if lt is None:
        return False
    idx = d.idx
    if not (isinstance(idx, tuple) and idx and str(idx[0]).startswith("layer")):
        return False

    kind = idx[0]
    name = idx[1] if len(idx) > 1 else None

    if kind == "layer":
        st = lt._layers.get(name)
        if st is None:
            return False
        for f, v in (d.new if forward else d.old).items():
            setattr(st, f, v)
        lt.touch()
        doc._layer_dirty = True
        doc._layer_paint = True
        return True

    if kind == "layer_new":
        if forward:
            # 新建时的 `LayerState` 对象原样留着，重做直接放回去。
            # 不重新构造是为了保住用户当时设的 true_color 等冷字段。
            st = (getattr(doc, "_new_layers", None) or {}).get(name)
            if st is not None:
                lt._layers[name] = st
        else:
            lt._layers.pop(name, None)
        lt.touch()
        doc._layer_dirty = True
        doc._layer_paint = True
        return True

    if kind == "layer_del":
        if forward:
            lt._layers.pop(name, None)
        else:
            st = (d.old or {}).get("state")
            if st is not None:
                lt._layers[name] = st
        lt.touch()
        doc._layer_dirty = True
        doc._layer_paint = True
        return True

    if kind == "layer_current":
        want = d.new if forward else d.old
        if want:
            lt.set_current(want)
            doc._layer_dirty = True
        return True

    return False
