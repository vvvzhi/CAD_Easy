"""实体公共属性命令：图层 / 颜色 / 线型 / 线宽。

═══ 为什么这四条属性要单独一条命令 ═══

它们看起来只是四个 numpy 标量，实际牵动**三份真相**：

    ① `FastEntities.layers/colors/ltypes/lineweights` —— 列式数组，是真相
    ② `GeometryRegistry._layer_id/_color/_ltype_id/_lineweight` —— 渲染读它
    ③ 源 DXF 的组码 8/62/6/370 —— 不写回去，下次打开全部还原

早先属性面板只读，正是因为「只改①」会得到一个「界面变了、画面没变、
保存又丢」的假入口。本命令经 `Transaction` 同时写①②③，撤销精确回滚，
增量保存经 `_pending_patch` 落到组码。

═══ 注册表列要作为 Delta 写入 ═══

注册表是渲染读取的派生结构。若只改 `F` 的颜色，瓦片里 `style_of` 仍取
旧 ACI 颜色，画面纹丝不动。所以 `EditTable.col()` 提供 `reg_*` 虚拟列，
让注册表列和普通列一样进撤销栈（`editable.py`）。

═══ 组码不存在时要「插入」而不是替换 ═══

DXF 缺省值是 BYLAYER：实体里通常**没有**组码 62/6/370。把颜色从「随层」
改成 ACI 1 时，`patch_tags` 只替换已有组码，改完保存等于没改。这里用
`io.fast_write.InsertCode` 标记：组码已存在就替换，不存在就在组码 8
（图层，每个实体必有）后插入。
"""

from __future__ import annotations

from .base import Command, CommandError
from ..io.fast_write import InsertCode

#: 实体字符串列的长度（与 `fast_dxf.attr_str` 一致）
_STR_WIDTH = 64

#: ACI 合法区间（0 = BYBLOCK，256 = BYLAYER，1..255 为具体颜色）
_ACI_MIN, _ACI_MAX = 0, 256


class SetPropertiesCommand(Command):
    """批量修改实体的公共属性。

    未传的字段保持原值；值完全相同的实体不产生 Delta（不留空撤销步）。
    """

    name = "修改属性"
    edits_entities = True

    def __init__(self, handles, *, layer: str | None = None,
                 color: int | None = None, ltype: str | None = None,
                 lineweight: int | None = None) -> None:
        super().__init__()
        self.handles = list(handles)
        self.layer = layer
        self.color = color
        self.ltype = ltype
        self.lineweight = lineweight
        if (layer is None and color is None and ltype is None
                and lineweight is None):
            raise CommandError("没有指定要修改的属性")

    def target_handles(self) -> list[str]:
        return list(self.handles)

    def _run(self, tx) -> str:
        t = self.table
        if not self.handles:
            raise CommandError("没有选中实体")
        doc = getattr(t, "doc", None)
        reg = getattr(doc, "registry", None) if doc is not None else None
        if reg is None:
            raise CommandError("文档没有注册表，无法修改属性")

        F = t.F
        rows = [t.row_of(h) for h in self.handles]
        changed: list[str] = []
        n_touched = 0

        for r in rows:
            touched = False

            # ---------- 图层（组码 8）----------
            if self.layer is not None:
                name = str(self.layer).strip()
                if not name:
                    raise CommandError("图层名不能为空")
                # 注册表只收录「实体用到过的图层」，空 DXF 里新建但未引用
                # 的图层不在其中。必须查真实图层表；`reg.layer_id()` 会
                # 自动补登记，让渲染列拿到正确的索引。
                layer_table = getattr(doc, "layers", None)
                known = (layer_table.names() if layer_table is not None
                         else reg.layer_names())
                if name not in known:
                    raise CommandError(f"图层不存在：{name}")
                raw = name.encode("utf-8")[:_STR_WIDTH]
                if bytes(F.layers[r]).rstrip(b"\0 ") != raw.rstrip(b"\0 "):
                    tx.write("layers", r, raw, row=r, codes={8: name})
                    tx.write("reg_layer", r, int(reg.layer_id(name)), row=r)
                    touched = True
                    if "图层" not in changed:
                        changed.append("图层")

            # ---------- 颜色（组码 62）----------
            if self.color is not None:
                aci = int(self.color)
                if not (_ACI_MIN <= aci <= _ACI_MAX) or aci in ():
                    raise CommandError(f"颜色索引超出范围：{aci}")
                if int(F.colors[r]) != aci:
                    tx.write("colors", r, aci, row=r,
                             codes={62: InsertCode(8, 62, aci)})
                    tx.write("reg_color", r, aci, row=r)
                    touched = True
                    if "颜色" not in changed:
                        changed.append("颜色")

            # ---------- 线型（组码 6）----------
            if self.ltype is not None:
                ltype = str(self.ltype).strip().upper() or "BYLAYER"
                raw = ltype.encode("utf-8")[:_STR_WIDTH]
                if bytes(F.ltypes[r]).rstrip(b"\0 ").upper() != raw.rstrip(b"\0 "):
                    tx.write("ltypes", r, raw, row=r,
                             codes={6: InsertCode(8, 6, ltype)})
                    tx.write("reg_ltype", r, int(reg.ltype_id(ltype)), row=r)
                    touched = True
                    if "线型" not in changed:
                        changed.append("线型")

            # ---------- 线宽（组码 370）----------
            if self.lineweight is not None:
                lw = int(self.lineweight)
                if lw < -3 or lw > 211:
                    raise CommandError(f"线宽值非法：{lw}")
                if int(F.lineweights[r]) != lw:
                    tx.write("lineweights", r, lw, row=r,
                             codes={370: InsertCode(8, 370, lw)})
                    tx.write("reg_lineweight", r, lw, row=r)
                    touched = True
                    if "线宽" not in changed:
                        changed.append("线宽")

            if touched:
                n_touched += 1

        if not n_touched:
            return "属性没有变化"
        # 属性改动不改变几何，AABB/瓦片归属都不变；但 style 缓存以
        # (aci, layer_id) 为键，新键会重新解析，无需手工失效。
        return f"修改 {n_touched} 个实体的{'/'.join(changed)}"
