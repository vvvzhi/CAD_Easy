"""文字渲染：把 TEXT / MTEXT 画成真实字形。

═══════════════════════════════════════════════════════════════════
为什么文字**不走** QPainterPath 管线
═══════════════════════════════════════════════════════════════════
实测（`_p_text6.py` / `_p_text7.py`，Segoe UI，25 字符）：

    字形轮廓 path   构造 48 µs/条（828 个路径元素）  填充 86 µs/条
    drawText        构造  0 µs/条                   绘制 22 µs/条

也就是说把文字变成轮廓会**同时**让瓦片构建变慢（40 条文字 = 33k 路径
元素）和光栅变慢（4 倍）。而 `drawText` 是分辨率无关的：字体按**像素**
字号设定，每次重光栅都按当前缩放重新取字形，放大后不会糊。

所以文字走独立通道：瓦片里存**文字项**，光栅化时用 `drawText` 画。
平移时贴光栅图，成本为零；缩放时付一次重光栅（按字号/角度分组后
37 µs/条）。

═══════════════════════════════════════════════════════════════════
字号换算：DXF 的「字高」是大写字母高，不是 em
═══════════════════════════════════════════════════════════════════
DXF 的 `height` 定义为大写字母高度。Qt 的 `setPixelSize` 设的是 em 尺寸。
Segoe UI 实测 cap/em = 0.7002，所以

    pixelSize = height_px / 0.7002 = height_world * scale / 0.7002

`CAP_RATIO` 在**运行时**测量（不硬编码），换字体或换平台都不会失准。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QFont, QPainterPath, QPen

from .. import config

#: 兜底字体族。DXF 没写字体或字体缺失时使用。
FONT_FAMILY = config.FONT_FALLBACK

#: 小于这个像素高度就不画：0.8px 的字形是一团灰雾，既看不清又白花时间
MIN_TEXT_PX = config.MIN_TEXT_PX

#: 单条文字最多画多少个字符（防止畸形文件里 10 万字符的 TEXT 卡死一帧）
MAX_CHARS = config.MAX_TEXT_CHARS

#: cap/em 比值缓存：字体族 → 比值（首次使用时测量）
_CAP_RATIO: dict[str, float] = {}


def cap_ratio(family: str | None = None) -> float:
    """大写字母高度 / em 尺寸。需要 QGuiApplication 已创建。

    按字体族分别测量。DXF 字高定义为大写字母高，`setPixelSize` 是 em，
    两者的比值随字体而变 —— 一个字体一套比值才能保证「字高 2.5 就是
    2.5 的大写高度」，而不是换了字体就把文字整体放大或缩小。
    """
    fam = family or FONT_FAMILY
    hit = _CAP_RATIO.get(fam)
    if hit is None:
        f = QFont(fam)
        f.setPixelSize(100)
        p = QPainterPath()
        p.addText(0, 0, f, "H")
        r = p.boundingRect().height() / 100.0
        # 测量失败（字体缺失/无 GUI）时用 Segoe UI 的实测值兜底
        hit = r if 0.3 < r < 1.5 else 0.7002
        _CAP_RATIO[fam] = hit
    return hit


# ══════════════════════════════════════════════════════════════════
# 文本内容规整：DXF 控制码 → 可显示字符
# ══════════════════════════════════════════════════════════════════

def plain_text(raw: str, is_mtext: bool = False) -> str:
    """DXF 原始文本 → 可显示文本（去格式码、展开 ``%%`` 控制码）。

    ═══ 两条分支都必须展开 ``%%`` ═══
    MTEXT 走 `plain_mtext`，TEXT 走下面的快路径。两条路径里 ``%%`` 的
    展开**都委托给 kernel 的 `expand_pct`**，不是各自实现一份：
    包围盒（kernel）与字形（这里）一旦分叉，``%%c400`` 就会按 7 个字符
    算宽度、只画 4 个字形，点选框比字宽出一大截。

    历史坑：早先只有 TEXT 分支展开 ``%%``，MTEXT 分支没有。而 ezdxf
    生成的**所有**标注文字都是 MTEXT，于是直径标注永远显示成
    ``%%c400``——而普通 TEXT 实体的直径符号却是正常的，看起来像
    「标注坏了、文字没坏」。
    """
    if not raw:
        return ""
    from ..kernel.aabb import expand_pct, plain_mtext

    if is_mtext:
        s = plain_mtext(raw)
    else:
        s = expand_pct(raw)
    if len(s) > MAX_CHARS:
        s = s[:MAX_CHARS]
    return s


# ══════════════════════════════════════════════════════════════════
# 文字项
# ══════════════════════════════════════════════════════════════════

@dataclass(slots=True)
class TextItem:
    """一条要画的文字。

    坐标是**世界坐标的基线锚点**（已按对齐方式偏移并旋转），
    因此绘制时只需定位、不需要再算对齐。
    """

    style: tuple[int, int]          # (color, layer_id)，与几何瓦片同键
    text: str                       # 已规整的可显示文本
    x: float                        # 基线起点（世界）
    y: float
    h: float                        # 字高（世界，>0）
    rot: float                      # 旋转角度（度，逆时针）
    pitch: float = 0.0              # 多行行距（世界），0 = 单行
    family: str = FONT_FAMILY       # Qt 字体族（STYLE 表解析得到）


def item_for_text(style, plain: str, insert, h: float, rot: float,
                  halign: int = 0, valign: int = 0,
                  family: str = FONT_FAMILY) -> TextItem | None:
    """TEXT → TextItem。对齐语义与 `aabb.text_bbox` 严格一致。"""
    from ..kernel.aabb import text_anchor

    if not plain:
        return None
    hh = abs(h) or 2.5
    # 必须用具名参数：`text_anchor` 的第 4 个位置参数是 rotation_deg，
    # 位置传递会把 halign 当成旋转角、valign 当成 halign——症状是
    # 「对齐方式整体错位一个」，而且看起来像是包围盒算错了。
    bx, by = text_anchor(plain, insert, hh, rotation_deg=rot,
                         halign=halign, valign=valign)
    return TextItem(style=style, text=plain, x=bx, y=by, h=hh, rot=rot,
                    family=family)


def item_for_mtext(style, plain: str, insert, h: float, rot: float,
                   attach: int = 1, width_limit: float = 0.0,
                   family: str = FONT_FAMILY) -> TextItem | None:
    """MTEXT → TextItem。多行按 `_LINE_PITCH` 行距排开。

    折行必须调 `kernel.aabb.wrap_mtext`，与 `mtext_bbox` **同一份**：
    ═══ 早先这里是「按 40 字符硬折行」═══
    盒按 `width_limit` 折行、画按 40 字符折行，两条路各断各的，
    于是「盒是两行、字是三行」，点选框只能框住前两行。而且 40 字符
    与图纸单位毫无关系：字高 2.5 的图里 40 字符约 100 单位宽，字高
    50 的标题栏里 40 字符约 2000 单位宽——同一条规则在两端都错。
    """
    from ..kernel.aabb import _LINE_PITCH, mtext_anchor, wrap_mtext

    if not plain:
        return None
    hh = abs(h) or 2.5
    lines = wrap_mtext(plain, hh, width_limit)
    body = "\n".join(lines)
    bx, by = mtext_anchor(body, insert, hh, attachment=attach,
                          rotation_deg=rot, width_limit=width_limit)
    pitch = _LINE_PITCH * hh if len(lines) > 1 else 0.0
    return TextItem(style=style, text=body, x=bx, y=by, h=hh, rot=rot,
                    pitch=pitch, family=family)


def item_from_entity(ent, style) -> TextItem | None:
    """ezdxf 实体 → TextItem（慢路径用）。

    与列式路径（`pipeline.text_item_of`）必须给出**完全相同**的锚点：
    G1 的逐像素审计就是比对这两条路径，任何偏差都会变成「同一张图纸，
    快慢两条路径画出的文字错位」。
    """
    try:
        t = ent.dxftype()
    except Exception:
        return None
    if t not in ("TEXT", "MTEXT", "ATTRIB"):
        return None
    try:
        d = ent.dxf
        ins = d.get("insert") or (0.0, 0.0)
        rot = float(d.get("rotation", 0.0) or 0.0)
        if t == "MTEXT":
            raw = ent.text if hasattr(ent, "text") else d.get("text", "")
            h = float(d.get("char_height", 0.0) or 0.0)
            att = int(d.get("attachment_point", 1) or 1)
            # 组码 41 = 参考矩形宽度（不是字高）。它决定折行位置，
            # 必须与 `mtext_bbox` 用同一个值，否则盒与字形行数不同。
            wl = float(d.get("width", 0.0) or 0.0)
            return item_for_mtext(style, plain_text(str(raw), True),
                                  (ins[0], ins[1]), h, rot,
                                  att if 1 <= att <= 9 else 1, wl)
        raw = d.get("text", "")
        h = float(d.get("height", 0.0) or 0.0)
        ha = int(d.get("halign", 0) or 0)
        va = int(d.get("valign", 0) or 0)
        return item_for_text(style, plain_text(str(raw), False),
                             (ins[0], ins[1]), h, rot, ha, va)
    except Exception:
        return None


def items_from_tree(ent, style, _depth: int = 0) -> list:
    """标注 / 块引用 → 其中所有文字项（慢路径用）。

    ═══ 为什么必须递归 ═══
    DIMENSION 的几何（含尺寸数字）固化在匿名块 `*Dn` 里，块引用里
    也能套块（图框 → 标题栏 → 文字）。`virtual_entities()` 会把这些
    都展开成 TEXT/MTEXT，但**只展开一层**——嵌套的 INSERT 仍要再展。

    ═══ 与快路径的对齐 ═══
    快路径在解析期就把块内文字写成 SUB_TXT 子图元（见
    `fast_expand._text`），锚点用块仿射映射。这里必须给出**同一批**
    文字与**同一套**锚点，否则两条路径的文字位置不同，G1 的逐像素
    审计立刻抓到。因此这里同样先算块局部锚点、再用实体的变换映射。
    """
    if _depth > 16:
        return []
    out: list = []
    try:
        subs = list(ent.virtual_entities())
    except Exception:
        return out

    # 标注的覆盖文字（DIMENSION 组码 1）。块内那条 MTEXT 存的是
    # `dim.render()` 当时算出的**测量值**，用户改过的文字只写在
    # DIMENSION 自己的组码 1 里。不看它，慢路径就永远显示旧值，
    # 而快路径（`fast_expand._dim_override`）显示新值 —— G1 的
    # 逐像素审计会在每条被改过的标注上抓到文字差异。
    ov = None
    try:
        if ent.dxftype() == "DIMENSION":
            raw_ov = str(ent.dxf.get("text", "") or "").strip()
            if raw_ov and raw_ov != "<>":
                ov = raw_ov
    except Exception:
        ov = None
    used = False

    for v in subs:
        t = v.dxftype()
        if t in ("TEXT", "MTEXT", "ATTRIB"):
            if ov is not None and not used:
                # 用覆盖值替换**第一条**文字（标注块里就是尺寸数字）。
                # 字号、锚点、对齐全部沿用块内那条的——用户只改内容，
                # 位置与字形随原标注走，与快路径同源。
                used = True
                it = _replace_text(v, ov, style)
                if it is not None:
                    out.append(it)
                continue
            it = item_from_entity(v, style)
            if it is not None:
                out.append(it)
        elif t in ("INSERT", "DIMENSION"):
            out.extend(items_from_tree(v, style, _depth + 1))
    return out


def _replace_text(ent, new_text: str, style) -> TextItem | None:
    """同一条文字，但内容换成 `new_text`（字号/锚点/对齐不变）。"""
    try:
        d = ent.dxf
        ins = d.get("insert") or (0.0, 0.0)
        rot = float(d.get("rotation", 0.0) or 0.0)
        if ent.dxftype() == "MTEXT":
            h = float(d.get("char_height", 0.0) or 0.0)
            att = int(d.get("attachment_point", 1) or 1)
            wl = float(d.get("width", 0.0) or 0.0)
            return item_for_mtext(style, plain_text(new_text, True),
                                  (ins[0], ins[1]), h, rot,
                                  att if 1 <= att <= 9 else 1, wl)
        h = float(d.get("height", 0.0) or 0.0)
        ha = int(d.get("halign", 0) or 0)
        va = int(d.get("valign", 0) or 0)
        return item_for_text(style, plain_text(new_text, False),
                             (ins[0], ins[1]), h, rot, ha, va)
    except Exception:
        return None


# ══════════════════════════════════════════════════════════════════
# 绘制
# ══════════════════════════════════════════════════════════════════

#: 复用的 QFont（每块瓦片重建一次字体对象要 20µs）。按字体族缓存。
_FONTS: dict[str, QFont] = {}


def _font(family: str = FONT_FAMILY) -> QFont:
    f = _FONTS.get(family)
    if f is None:
        f = QFont(family)
        _FONTS[family] = f
    return f


def draw_items(painter, items, to_px, scale: float,
               resolve_rgb) -> int:
    """把文字项画到 painter（屏幕坐标，y 向下）。

    Args:
        painter:     已设好抗锯齿的 QPainter（变换必须是恒等）
        items:       TextItem 列表
        to_px:       (wx, wy) -> (sx, sy) 世界 → 屏幕像素
        scale:       px / world（决定字号）
        resolve_rgb: style -> (r, g, b)

    Returns:
        实际画出的条目数。

    分组是**必须**的：`setFont` 每次 278µs、`setPixelSize` 每次 484µs
    （实测 `_p_text.py`），逐条设字体 200 条文字要 145ms；按
    (颜色, 字号, 角度) 分组后只设 2~3 次，200 条 7.5ms。

    旋转角按 0.5° 量化后再分组：差异小于 0.5° 肉眼不可见，而分组数
    从「每条一组」降到「几个角度一组」。
    """
    if not items:
        return 0

    groups: dict[tuple, list[TextItem]] = {}
    for it in items:
        fam = it.family or FONT_FAMILY
        px = int(round(it.h * scale / cap_ratio(fam)))
        if px < MIN_TEXT_PX:
            continue
        rot = round(it.rot * 2.0) * 0.5
        key = (fam, it.style, px, rot)
        lst = groups.get(key)
        if lst is None:
            groups[key] = [it]
        else:
            lst.append(it)

    if not groups:
        return 0

    last_font = None
    last_px = -1
    last_style = None
    drawn = 0
    painter.setRenderHint(painter.RenderHint.Antialiasing, True)

    for (fam, style, px, rot), lst in groups.items():
        if fam != last_font or px != last_px:
            font = _font(fam)
            font.setPixelSize(px)
            painter.setFont(font)
            last_font = fam
            last_px = px
        if style != last_style:
            rgb = resolve_rgb(style)
            pen = QPen(Qt.GlobalColor.black)
            pen.setColor(_qcolor(rgb))
            painter.setPen(pen)
            last_style = style

        if rot == 0.0 and lst[0].pitch == 0.0:
            # 快路径：不 save/restore，直接按基线画（200 条 5ms）
            dt = painter.drawText
            for it in lst:
                sx, sy = to_px(it.x, it.y)
                if it.text and "\n" not in it.text:
                    dt(QPointF(sx, sy), it.text)
                else:
                    _draw_multiline(painter, it, sx, sy, 0.0, scale)
                drawn += 1
            continue

        for it in lst:
            sx, sy = to_px(it.x, it.y)
            # 世界逆时针旋转 = 屏幕顺时针（y 轴翻转）
            _draw_multiline(painter, it, sx, sy, -rot, scale)
            drawn += 1

    return drawn


def _draw_multiline(painter, it: TextItem, sx: float, sy: float,
                    rot_deg: float, scale: float) -> None:
    """画多行文字。第一行基线在 (sx, sy)，后续每行下移 pitch。"""
    if rot_deg != 0.0:
        painter.save()
        painter.translate(sx, sy)
        painter.rotate(rot_deg)
        ox, oy = 0.0, 0.0
    else:
        ox, oy = sx, sy

    if "\n" not in it.text:
        painter.drawText(QPointF(ox, oy), it.text)
    else:
        pitch_px = it.pitch * scale
        for i, line in enumerate(it.text.split("\n")):
            if line:
                painter.drawText(QPointF(ox, oy + i * pitch_px), line)

    if rot_deg != 0.0:
        painter.restore()


def _qcolor(rgb):
    from PySide6.QtGui import QColor

    return QColor(int(rgb[0]), int(rgb[1]), int(rgb[2]))


def measure_px(text: str, h: float, scale: float,
               family: str = FONT_FAMILY) -> float:
    """估算文字在屏幕上的像素宽度（供调试与测试用）。"""
    from PySide6.QtGui import QFontMetricsF

    f = _font(family)
    f.setPixelSize(max(int(round(h * scale / cap_ratio(family))), 1))
    return QFontMetricsF(f).horizontalAdvance(text)
