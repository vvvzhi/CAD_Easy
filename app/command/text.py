"""文字编辑命令：改内容 / 字高 / 对齐 / 旋转。

═══ 为什么 TEXT 与"标注尺寸文字"要分开处理 ═══
`TEXT` / `MTEXT` 的内容在 `FastEntities.text` 列里，改它就是改一列；
但**标注的尺寸文字**根本不在那一列——它固化在匿名块 `*Dn` 里，快路径
已把它展开成 `SUB_TXT` 子图元（`SubGeom.txt`），DXF 里的真身则在
DIMENSION 的组码 1（`text_override`）或标注块内的 TEXT。

于是编辑分两条路：
    `SetTextCommand`    改行级 `text` 列（TEXT/MTEXT/ATTRIB 用）
    `SetDimTextCommand` 改 `SUB_TXT` 的文字串 + 回写 DIMENSION 的组码 1

═══ 为什么改字高要连带改锚点 ═══
TEXT 的插入点是对齐点，基线锚点 = insert + 对齐偏移（偏移量 ∝ 字高）。
只改 `t_height` 而不同步锚点，症状是「居中/右对齐的文字改完字号后整体
平移了半个字宽」——看起来像位置被莫名挪动。所以这里用
`text_anchor()` 重算 SUB_TXT 的锚点，与渲染路径用同一份几何。
"""

from __future__ import annotations

import numpy as np

from .base import Command, CommandError


def _as_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", "replace")
    return str(v)


class SetTextCommand(Command):
    """改 TEXT / MTEXT / ATTRIB 的内容、字高、对齐。"""

    name = "编辑文字"
    edits_entities = True

    def __init__(self, handle: str, text: str | None = None,
                 height: float | None = None,
                 halign: int | None = None,
                 valign: int | None = None,
                 attach: int | None = None,
                 rotation: float | None = None) -> None:
        super().__init__()
        if text is None and height is None and halign is None \
                and valign is None and attach is None and rotation is None:
            raise CommandError("没有指定要修改的属性")
        self.handle = handle
        self.text = text
        self.height = height
        self.halign = halign
        self.valign = valign
        self.attach = attach
        self.rotation = rotation

    def target_handles(self):
        return [self.handle]

    def _run(self, tx) -> str:
        t = self.table
        r = t.row_of(self.handle)
        ty = t.type_of(r)
        if ty not in ("TEXT", "MTEXT", "ATTRIB"):
            raise CommandError(f"{ty} 不是可编辑文字")
        F = t.F
        changed = []

        if self.text is not None:
            s = str(self.text)
            if not s:
                raise CommandError("文字内容不能为空")
            t.set_text(r, s, tx)
            changed.append("内容")

        if self.height is not None:
            h = float(self.height)
            if not (h > 0):
                raise CommandError("字高必须大于 0")
            old = float(F.t_height[r]) if F.t_height is not None else 2.5
            if abs(h - old) > 1e-12:
                # 必须经事务写入：`t_height` 是渲染读取的列（字号），
                # 也是 `text_aabb` 的输入（包围盒）。
                tx.write("t_height", r, h, row=r)
                tx.note_row(r, {40: float(h)})
                changed.append("字高")

        if self.rotation is not None:
            rot = float(self.rotation)
            old = float(F.t_rot[r]) if F.t_rot is not None else 0.0
            if abs(rot - old) > 1e-12:
                tx.write("t_rot", r, rot, row=r)
                tx.note_row(r, {50: float(rot)})
                changed.append("旋转")

        if self.halign is not None or self.valign is not None:
            if ty == "MTEXT":
                if self.attach is not None:
                    a = int(self.attach)
                    if not (1 <= a <= 9):
                        raise CommandError("MTEXT 附着点必须在 1..9")
                    tx.write("t_attach", r, float(a), row=r)
                    tx.note_row(r, {71: a})
                    changed.append("对齐")
            else:
                ha = int(self.halign) if self.halign is not None else \
                    int(F.t_halign[r])
                va = int(self.valign) if self.valign is not None else \
                    int(F.t_valign[r])
                tx.write("t_halign", r, float(ha), row=r)
                tx.write("t_valign", r, float(va), row=r)
                tx.note_row(r, {72: ha, 73: va})
                changed.append("对齐")
        elif self.attach is not None and ty == "MTEXT":
            a = int(self.attach)
            if not (1 <= a <= 9):
                raise CommandError("MTEXT 附着点必须在 1..9")
            tx.write("t_attach", r, float(a), row=r)
            tx.note_row(r, {71: a})
            changed.append("对齐")

        t.recompute_aabb(r, tx)
        return f"编辑文字（{'/'.join(changed) or '无变化'}）"


class SetDimTextCommand(Command):
    """改标注的**尺寸文字**（DIMENSION）。

    ═══ 为什么要单独一条命令 ═══
    标注的尺寸数字不在 `F.text` 列：它固化在匿名块 `*Dn` 里，快路径
    展开成 `SUB_TXT` 子图元。因此「改内容」= 改 `SubGeom.txt` 里那几条；
    「改字高」= 改 `SUB_TXT` 的 f[2]，并按新字高重算基线锚点。

    ═══ 保存怎么办 ═══
    DXF 里 DIMENSION 的覆盖文字是组码 1。`note_row` 记下 `{1: 文本}`
    后由 `patch_tags` 写回；`<>` 表示"用测量值"，这正是 AutoCAD 的
    语义——用户想恢复自动测量就填 `<>`。
    """

    name = "编辑尺寸文字"
    edits_entities = True

    def __init__(self, handle: str, text: str | None = None,
                 height: float | None = None) -> None:
        super().__init__()
        if text is None and height is None:
            raise CommandError("没有指定要修改的属性")
        self.handle = handle
        self.text = text
        self.height = height

    def target_handles(self):
        return [self.handle]

    def _run(self, tx) -> str:
        t = self.table
        r = t.row_of(self.handle)
        if t.type_of(r) != "DIMENSION":
            raise CommandError(f"{t.type_of(r)} 不是标注")
        F = t.F
        S = getattr(F, "sub", None)
        if S is None or S.txt is None:
            raise CommandError("标注没有展开子图元，无法编辑尺寸文字")

        from ..render.fast_sub import SUB_TXT

        a, b = S.spans(r)
        idx = [i for i in range(a, b) if int(S.kind[i]) == SUB_TXT]
        if not idx:
            raise CommandError("该标注没有可编辑的尺寸文字")
        changed = []

        if self.text is not None:
            s = str(self.text)
            if not s:
                raise CommandError("尺寸文字不能为空")
            for i in idx:
                tx.write("sub_txt", i, s, row=r)
            changed.append("内容")
            # DXF 组码 1：覆盖文字。"<>" 表示使用测量值（AutoCAD 语义）。
            tx.note_row(r, {1: s})

        if self.height is not None:
            h = float(self.height)
            if not (h > 0):
                raise CommandError("字高必须大于 0")
            for i in idx:
                v = S.f[i].copy()
                # 锚点必须跟着字高重算：对齐偏移量 ∝ 字高，只改 h 会让
                # 居中/右对齐的文字整体平移半个字宽。
                v[0], v[1] = _anchor_at_height(S.txt[i], v, h)
                v[2] = h
                tx.write("sub_f", i, v, row=r)
            changed.append("字高")

        t.recompute_aabb(r, tx)
        return f"编辑尺寸文字（{'/'.join(changed) or '无变化'}）"


def _anchor_at_height(txt: str, v, new_h: float) -> tuple[float, float]:
    """把字高从 v[2] 改成 new_h 后，重新算出的基线锚点。

    ═══ 为什么要反推 insert ═══
    `SUB_TXT` 存的是**已偏移并旋转过的基线锚点**（不是 insert）。
    对齐偏移量 ∝ 字高，所以改字高时偏移量也要按比例变，否则居中/
    右对齐的文字会平移半个字宽。

        锚点 = rotate(insert + off(h), rot)      其中 off(h) = off(h0)·(h/h0)

    所以先反解 insert = 锚点 - R·off(h0)，再算新锚点 = rotate(insert +
    off(new_h), rot)。两步都用 `aabb.text_offsets`——与渲染共用同一份
    几何，不会分叉。
    """
    import math

    ax, ay = float(v[0]), float(v[1])
    h0 = float(v[2])
    halign, valign = int(v[4]), int(v[5])
    if not txt or h0 <= 0 or new_h <= 0:
        return ax, ay
    # 左对齐 + 基线：off 恒为 (0, _DESCENT·h)，其 x 分量为 0 且 y 分量
    # 与字高成正比；但 insert 的 y 会被 revit 到基线，所以仍走通用式。
    from ..kernel.aabb import text_offsets

    rot = math.radians(float(v[3]))
    c, s = math.cos(rot), math.sin(rot)
    ox, oy, _y0, _w = text_offsets(txt, h0, halign, valign)
    ix = ax - (ox * c - oy * s)
    iy = ay - (ox * s + oy * c)
    nx, ny, _y1, _w1 = text_offsets(txt, new_h, halign, valign)
    return (ix + (nx * c - ny * s), iy + (nx * s + ny * c))
