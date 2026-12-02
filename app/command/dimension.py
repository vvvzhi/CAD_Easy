"""标注生成：6 种标注 → 子图元几何 + 自包含的 DXF 标记载荷。

═══ 为什么借 ezdxf 算几何，却不碰用户文档的 ezdxf ═══
标注的几何（尺寸线 / 界线 / 箭头 / 尺寸数字）在 AutoCAD 里**不是**
独立实体，而是固化成匿名块 `*Dn`。手工复刻这四条线 + 两个箭头 +
文字位置要重现 DIMVAR 的几十条规则（DIMEXO/DIMEXE/DIMTAD/DIMGAP/
DIMSCALE/文字避让…）。实测 ezdxf 算一次只要 1ms，自研要 2000 行，
而且必然与真实图纸不一致。

关键是**不能用 `self.doc`**：那是用户的文档，一旦 `ensure_ezdxf()`
就是 16s（P1/P6 全部失守）。所以这里维护一个**私有模板 Drawing**，
每次在它里面生成 → 取几何 → 序列化字节 → 立刻删掉，模板不落盘、
不进用户文档。

═══ 三条产出必须同源 ═══
    ① 子图元（画面上看到的）
    ② DIMENSION + 匿名块的 DXF 字节（保存后的）
    ③ 外接盒（瓦片归属 / 捕捉 / `fit`）
全部从**同一次** ezdxf 生成里取。若各自生成一次，DIMTXT 的舍入会让
箭头差半像素，重开文件时标注会「跳一下」。

═══ 块必须自包含 ═══
箭头默认是块引用（`_ClosedFilled` / `_ArchTick`）。若直接把 INSERT
写进标注块，而目标图纸里没有这个块，AutoCAD/ODA 会画不出箭头——实测
ODA 转 DWG 时直接失败。因此这里把箭头 INSERT **内联展开**成 SOLID/
LINE 写进标注块，块内外零依赖。

同理，块内那 3 个 `POINT` 是「尺寸定义点」标记，AutoCAD 放在
`Defpoints`（不打印）图层。我们的渲染器不区分不打印图层，会画出三个
小叉；而且 `Defpoints` 图层在目标图纸里往往不存在。实测删掉它们后
几何与测量值完全不变（测量取自 DIMENSION 的 defpoint2/3），因此删除。

═══ 四个必须显式覆盖的 DIMVAR（实测踩过） ═══
`dimlfac`  ezdxf 内置样式是 **100**（米→厘米）。不归 1 的话 900 单位
           的长度标成 "90000"。
`dimzin`   默认 0 会补到 dimdec 位小数；给 8（抑制末尾零）才能让
           900 显示成 "900" 而不是 "900.00"。
`dimdsep`  默认是 **逗号**（欧洲写法）。中国/美国施工图都用小数点，
           不设就会出现 "721,11"。
`dimtad`   1 = 文字在尺寸线上方。默认 0（居中）会把数字压在线上，
           字与线重叠后基本看不清。

═══ 单位与坐标系 ═══
命令行给的是世界坐标（y 向上，与 DXF 一致），ezdxf 也是，因此不需要
翻转。`virtual_entities()` 返回的块内坐标**已含** DIMENSION 的组码 12
平移，无需再加。
"""

from __future__ import annotations

import io
import math

import numpy as np

#: 支持的标注类型（与 `DrawCommand` 的 kind 一一对应）
DIM_KINDS = ("DIMLINEAR", "DIMALIGNED", "DIMANGULAR",
             "DIMRADIUS", "DIMDIAMETER", "DIMORDINATE")

#: 默认标注样式覆盖。参照 AutoCAD「ISO-25」的比例关系：
#: 字高与箭头同高，界线偏移 = 1/4 字高，间隙 = 1/4 字高。
DEFAULT_OVERRIDE = {
    "dimlfac": 1.0,       # 长度比例因子（ezdxf 默认 100，必须归 1）
    "dimdec": 0,          # 小数位数
    "dimzin": 8,          # 抑制末尾零（900 而非 900.00）
    "dimdsep": ord("."),  # 小数点是点号（ezdxf 默认逗号）
    "dimtxt": 2.5,        # 尺寸文字高（世界单位）
    "dimasz": 2.5,        # 箭头尺寸
    "dimexo": 0.625,      # 界线起点偏移
    "dimexe": 1.25,       # 界线超出尺寸线
    "dimgap": 0.625,      # 文字与尺寸线间隙
    "dimtad": 1,          # 文字在尺寸线上方
}

#: 复用的模板 Drawing（None 表示还没建）。
_TPL = None

#: 模板里用到的标注样式名。必须选目标文件也存在的那一个。
#: `Standard` 是所有 DXF 都有的默认样式；ezdxf 自带的 `EZDXF` 只存在于
#: `setup=True` 新建的文档里，写进别人的图纸就是悬空引用（audit 会
#: 报「标注样式不存在」，AutoCAD 会退回默认值，字高/箭头尺寸全变）。
DIMSTYLE = "Standard"

#: 新句柄起始段。避开源文件里的小句柄（真实图纸通常在 0x1000 以内），
#: 也避开 `draw._NEW_HANDLE_BASE = 0xE00000`（普通追加实体占用的段）。
_HANDLE_BASE = 0x7FFF0000

#: 每个标注块预留的句柄区间。一个标注块含 ~10 个子实体，
#: 128 足够且不会与下一个标注撞车。
_HANDLE_STRIDE = 128


# ══════════════════════════════════════════════════════════════════
# 模板
# ══════════════════════════════════════════════════════════════════

def _template():
    """惰性创建模板 Drawing（首次约 9ms，之后零成本）。

    只建一次：`ezdxf.new(setup=True)` 要建十几个标注样式与箭头块，
    每次标注都建一遍会让「画一条标注」从 1ms 变成 10ms。
    """
    global _TPL
    if _TPL is None:
        import ezdxf

        _TPL = ezdxf.new("R2018", setup=True)
        # 留一条退化线：某些 ezdxf 版本对空 modelspace 有边界分支
        _TPL.modelspace().add_line((0, 0), (0, 0))
    return _TPL


def _pt(d: dict, key: str) -> tuple[float, float]:
    v = d.get(key)
    if v is None:
        raise ValueError(f"缺少参数：{key}")
    if len(v) < 2:
        raise ValueError(f"参数 {key} 需要两个坐标")
    return (float(v[0]), float(v[1]))


# ══════════════════════════════════════════════════════════════════
# 角度标注的几何预处理
# ══════════════════════════════════════════════════════════════════

def _intersect(a, b, c, d):
    """两条**无限长直线**的交点（a-b 与 c-d）。平行返回 None。"""
    x1, y1 = a
    x2, y2 = b
    x3, y3 = c
    x4, y4 = d
    den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(den) < 1e-12:
        return None
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
    return (x1 + t * (x2 - x1), y1 + t * (y2 - y1))


def _angular_rays(line1, line2):
    """两条直线 → (顶点, 射线1端点, 射线2端点)，保证夹角 ≤ 180°。

    ═══ 为什么必须自己算，不能直接交给 `add_angular_dim_2l` ═══
    `add_angular_dim_2l` 的测量值恒为「line1 逆时针转到 line2」，与
    `location` 无关。实测反例：line1 = +X、line2 = 56.31° 时
    `get_measurement()` 返回 **56.31**，而画出的弧跨越 **303.69°**、
    文字也写 **303.69°**——测量值与显示值互相矛盾，`get_measurement()`
    的所有下游（状态栏、编辑框、二次标注）全部拿到错的值。

    改成 3 点式（`add_angular_dim_3p`）后两者恒一致：实测
    「水平+上斜」56.31、「上斜+水平」交换两射线后仍是 56.31、
    「垂直+水平」90.00，六种 `location` 象限全部吻合。

    ═══ 为什么取「离顶点较远的端点」 ═══
    两条线可能有重叠段（共线部分），近端端点可能落在对方线上，方向
    退化。取远端端点让射线方向被最长边决定，数值上最稳。

    ═══ 为什么夹角 > 180° 要交换 ═══
    建筑制图里标注的是**锐角/钝角**（≤180°），不是优角。`add_angular_dim_3p`
    恒按逆时针从 p1 到 p2 测量，所以把两射线对调就能得到 360−span。
    """
    ctr = _intersect(line1[0], line1[1], line2[0], line2[1])
    if ctr is None:
        raise ValueError("两条线平行或共线，无法标注角度")

    def far(line):
        p, q = line
        dp = math.hypot(p[0] - ctr[0], p[1] - ctr[1])
        dq = math.hypot(q[0] - ctr[0], q[1] - ctr[1])
        return p if dp >= dq else q

    p1 = far(line1)
    p2 = far(line2)

    a1 = math.degrees(math.atan2(p1[1] - ctr[1], p1[0] - ctr[0]))
    a2 = math.degrees(math.atan2(p2[1] - ctr[1], p2[0] - ctr[0]))
    span = (a2 - a1) % 360.0
    if span > 180.0:
        p1, p2 = p2, p1
        span = 360.0 - span
    return ctr, p1, p2


def _default_arc_location(ctr, p1, p2) -> tuple[float, float]:
    """没给 location 时，把弧放在角平分线上、距顶点 1/4 射线长处。"""
    a1 = math.atan2(p1[1] - ctr[1], p1[0] - ctr[0])
    a2 = math.atan2(p2[1] - ctr[1], p2[0] - ctr[0])
    span = (a2 - a1) % (2 * math.pi)
    if span > math.pi:
        span = 2 * math.pi - span
        a1 = a2
    mid = a1 + span / 2.0
    reach = 0.25 * min(math.hypot(p1[0] - ctr[0], p1[1] - ctr[1]),
                       math.hypot(p2[0] - ctr[0], p2[1] - ctr[1]))
    reach = max(reach, 1e-6)
    return (ctr[0] + reach * math.cos(mid), ctr[1] + reach * math.sin(mid))


# ══════════════════════════════════════════════════════════════════
# 生成标注（模板内）
# ══════════════════════════════════════════════════════════════════

def _make(kind: str, params: dict):
    """在模板里造一个标注，返回 (ent, 块名列表)。"""
    tpl = _template()
    msp = tpl.modelspace()
    before_names = set(tpl.blocks.block_names())
    before_ent = len(msp)
    ov = dict(DEFAULT_OVERRIDE)
    ov.update(params.get("override") or {})
    text = str(params.get("text") or "<>")

    if kind == "DIMLINEAR":
        # `angle` 决定测量哪个方向：0 = 量 X 间距，90 = 量 Y 间距。
        # 0 是「两点水平距离」的直觉默认，但用户画一条竖边时应当传 90。
        ref = msp.add_linear_dim(
            base=_pt(params, "base"),
            p1=_pt(params, "p1"), p2=_pt(params, "p2"),
            angle=float(params.get("angle", 0.0)),
            text=text, dimstyle=DIMSTYLE, override=ov)
    elif kind == "DIMALIGNED":
        # `distance` 是必填的**位置参数**：尺寸线沿法线的偏移量。
        # 正负只决定落在哪一侧，测量值不受影响（实测 ±200 都是 1000.00）。
        ref = msp.add_aligned_dim(
            p1=_pt(params, "p1"), p2=_pt(params, "p2"),
            distance=float(params["distance"]),
            text=text, dimstyle=DIMSTYLE, override=ov)
    elif kind == "DIMANGULAR":
        ctr, p1, p2 = _angular_rays((_pt(params, "line1s"), _pt(params, "line1e")),
                                    (_pt(params, "line2s"), _pt(params, "line2e")))
        loc = params.get("location")
        loc = _pt(params, "location") if loc is not None else \
            _default_arc_location(ctr, p1, p2)
        ref = msp.add_angular_dim_3p(
            base=loc, center=ctr, p1=p1, p2=p2, location=loc,
            text=text, dimstyle=DIMSTYLE, override=ov)
    elif kind == "DIMRADIUS":
        ref = msp.add_radius_dim(
            center=_pt(params, "center"),
            radius=float(params["radius"]),
            location=_pt(params, "location"),
            text=text, dimstyle=DIMSTYLE, override=ov)
    elif kind == "DIMDIAMETER":
        ref = msp.add_diameter_dim(
            center=_pt(params, "center"),
            radius=float(params["radius"]),
            location=_pt(params, "location"),
            text=text, dimstyle=DIMSTYLE, override=ov)
    elif kind == "DIMORDINATE":
        # ═══ dtype 的实际语义是反的 ═══
        # `add_ordinate_dim` 的文档写 `dtype: 1 = x-type, 0 = y-type`，
        # 与直觉（0=X）相反。实测 point=(300, 2100)：
        #     dtype=1 → dimtype=102 → 文字 "300"  （X 坐标）
        #     dtype=0 → dimtype= 38 → 文字 "2100" （Y 坐标）
        # 若按直觉传 0 想标 X，会得到一个标着 Y 值的标注，而且
        # `dimtype` 低位也是错的——DWG 转出去后 AutoCAD 里同样标错。
        #
        # ═══ offset 是**相对特征点的增量** ═══
        # 不是引线终点的绝对坐标。给绝对坐标 (500, 2300) 会得到一条
        # 起于 (800, 4400) 的引线——完全跑到图纸外。
        axis = str(params.get("axis", "x")).lower()
        dt = 1 if axis == "x" else 0
        feat = _pt(params, "point")
        lead = _pt(params, "leader_end")
        off = (lead[0] - feat[0], lead[1] - feat[1])
        ref = msp.add_ordinate_dim(
            feat, off, dt, text=text, dimstyle=DIMSTYLE, override=ov)
    else:
        raise ValueError(f"不支持的标注类型：{kind}")

    ref.render()
    ent = ref.dimension
    if len(msp) != before_ent + 1:
        raise RuntimeError(f"模板状态异常：实体数 {len(msp)} != {before_ent + 1}")
    blocks = sorted(set(tpl.blocks.block_names()) - before_names)
    return ent, blocks


def _dispose(ent, blocks) -> None:
    """把模板恢复到生成前的状态（模板会被反复使用）。"""
    tpl = _template()
    try:
        tpl.modelspace().delete_entity(ent)
    except Exception:
        pass
    for name in blocks:
        try:
            tpl.blocks.delete_block(name, safe=False)
        except Exception:
            pass


def _inline_arrows(blk) -> int:
    """把标注块里的箭头 INSERT 内联成 SOLID/LINE，并删掉 Defpoints 点。

    ═══ 为什么必须内联 ═══
    箭头默认是块引用 `_ClosedFilled` / `_ArchTick`。目标图纸里通常没有
    这些块（它们由 `ezdxf.new(setup=True)` 创建）。实测把 INSERT 直接
    写进标注块后：ezdxf 能读（只在 audit 里报缺块），但 **ODA 转 DWG
    会直接失败** —— 用户的标注在 DWG 里根本存不下来。

    ═══ 为什么删 Defpoints 点 ═══
    块内 3 个 POINT 是尺寸定义点标记，AutoCAD 放在 `Defpoints`
    （不打印）图层。我们的渲染器不区分不打印图层，会画出三个小叉；
    而且目标图纸里往往没有 `Defpoints` 图层。实测删掉后几何与测量值
    完全不变（测量取自 DIMENSION 自身的 defpoint2/3）。

    返回内联的实体数（供诊断）。
    """
    n = 0
    for ins in [e for e in blk if e.dxftype() == "INSERT"]:
        try:
            subs = list(ins.virtual_entities())
        except Exception:
            continue
        for s in subs:
            # 只内联真正属于箭头的图元。自定义箭头块里若出现文字/属性，
            # 复制过来会带进无主的 ATTDEF，宁可少画一笔。
            if s.dxftype() in ("SOLID", "TRACE", "LINE", "ARC", "CIRCLE",
                               "LWPOLYLINE", "POLYLINE", "ELLIPSE"):
                blk.add_entity(s)
                n += 1
        blk.delete_entity(ins)
    for p in [e for e in blk if e.dxftype() == "POINT"]:
        try:
            blk.delete_entity(p)
        except Exception:
            pass
    return n


# ══════════════════════════════════════════════════════════════════
# 几何 → 子图元
# ══════════════════════════════════════════════════════════════════

def build_sub(ent, builder) -> None:
    """把标注的虚拟实体追加进 `SubBuilder`。

    ═══ 为什么自己遍历 virtual_entities，而不用 fast_expand ═══
    快路径展开读的是 DXF 标签；新建标注此刻只有 ezdxf 对象。直接遍历
    `virtual_entities()` 保证两者给出同一批几何（它内部就是同一个
    `DimensionRenderer`）。

    ═══ 与快路径的图层语义必须一致 ═══
    已内联的箭头块是 SOLID，`fast_expand` 把块内 SOLID 写成 SUB_POLY
    （闭合、描边）；这里也必须写 POLY 而不是 FILL，否则「刚画出来的
    标注」是实心箭头、「保存重开后」变成空心轮廓——同一张图两种样子。
    """
    for v in ent.virtual_entities():
        _one_into(v, builder)


def _one_into(v, builder) -> None:
    t = v.dxftype()
    if t == "LINE":
        builder.line(v.dxf.start.x, v.dxf.start.y,
                     v.dxf.end.x, v.dxf.end.y)
    elif t == "ARC":
        builder.arc(v.dxf.center.x, v.dxf.center.y, v.dxf.radius,
                    v.dxf.start_angle, v.dxf.end_angle)
    elif t == "CIRCLE":
        builder.arc(v.dxf.center.x, v.dxf.center.y, v.dxf.radius, 0.0, 360.0)
    elif t in ("SOLID", "TRACE"):
        pts = [v.dxf.vtx0, v.dxf.vtx1, v.dxf.vtx3, v.dxf.vtx2]
        builder.poly([p.x for p in pts], [p.y for p in pts], None, True)
    elif t == "LWPOLYLINE":
        _lwpoly_into(v, builder)
    elif t in ("TEXT", "MTEXT"):
        _text_into(v, builder)
    elif t == "INSERT":
        # 理论上已全部内联；万一还有（自定义块），内联展开同样处理
        for sub in v.virtual_entities():
            _one_into(sub, builder)
    # POINT：已从块里删掉（Defpoints），出现则说明是自定义图元，跳过


def _lwpoly_into(v, builder) -> None:
    xyb = list(v.get_points("xyb"))
    xs = [p[0] for p in xyb]
    ys = [p[1] for p in xyb]
    bs = [p[2] for p in xyb]
    builder.poly(xs, ys, bs, bool(v.closed))


def _text_into(v, builder) -> None:
    """块内文字 → `SUB_TXT`（真实文字，走 drawText 通道）。

    锚点与字高必须与 `fast_expand._text` 用**同一套**函数：那边是
    `text_anchor` / `mtext_anchor`。各算一遍必然分叉，后果是「刚画的
    标注数字偏半个字宽，保存重开后就正了」——用户会以为软件在乱动。
    """
    from ..kernel.aabb import mtext_anchor, plain_mtext, text_anchor
    from ..render.text_layer import plain_text

    ins = (v.dxf.insert.x, v.dxf.insert.y)
    rot = float(v.dxf.get("rotation", 0.0) or 0.0)
    if v.dxftype() == "MTEXT":
        h = float(v.dxf.char_height)
        txt = plain_mtext(str(v.text))
        att = int(v.dxf.get("attachment_point", 1) or 1)
        wl = float(v.dxf.get("width", 0.0) or 0.0)
        bx, by = mtext_anchor(txt, ins, h,
                              attachment=att if 1 <= att <= 9 else 1,
                              rotation_deg=rot,
                              width_limit=wl if wl > 0 else 0.0)
    else:
        h = float(v.dxf.height)
        txt = plain_text(str(v.dxf.text), False)
        ha = int(v.dxf.get("halign", 0) or 0)
        va = int(v.dxf.get("valign", 0) or 0)
        bx, by = text_anchor(txt, ins, h, rotation_deg=rot,
                             halign=ha, valign=va)
    if txt:
        builder.text(txt, bx, by, h, rot)


# ══════════════════════════════════════════════════════════════════
# 序列化
# ══════════════════════════════════════════════════════════════════

def to_tags(entities) -> bytes:
    """ezdxf 实体 → DXF 标签字节（UTF-8 + CRLF）。

    用 `TagWriter` 而不是 `saveas`：后者写出**整个文件**（40ms，还带
    OBJECTS/TABLES 段），而这里只需要这几条实体的标签。
    """
    from ezdxf.lldxf.tagwriter import TagWriter

    buf = io.StringIO()
    w = TagWriter(buf, write_handles=True)
    for e in entities:
        e.export_dxf(w)
    return (buf.getvalue().replace("\r\n", "\n")
            .replace("\n", "\r\n").encode("utf-8"))


def _measurement(ent) -> float:
    """标注测量值（标量）。

    DIMORDINATE 的 `get_measurement()` 返回 **Vec3**（坐标点），其余
    类型返回 float。统一成 float 供 AABB / 状态栏使用，避免「一画坐标
    标注就 TypeError」。
    """
    try:
        m = ent.get_measurement()
    except Exception:
        return 0.0
    if m is None:
        return 0.0
    if hasattr(m, "x"):
        # 坐标标注：X 型标注的是 x，Y 型标注的是 y。
        # 用 dimtype 判断比「取绝对值较大者」正确：点 (300, 2100) 的
        # X 型标注值是 300，绝对值比较会错误地取 2100。
        try:
            is_x = (int(ent.dxf.dimtype) & 64) != 0
        except Exception:
            is_x = True
        return float(m.x if is_x else m.y)
    try:
        return float(m)
    except (TypeError, ValueError):
        return 0.0


def generate(kind: str, params: dict, handle_base: int = _HANDLE_BASE) -> dict:
    """一次性生成标注，返回可直接用于「追加行 + 保存」的结果字典。

    返回字段：
        sub        `SubGeom`（单行，row_off = [0, n]）
        bounds     外接盒 (x0, y0, x1, y1)，与 `SubGeom.row_bounds` 同源
        dim_tags   DIMENSION 实体的 DXF 字节
        block_tags 标注块（BLOCK + 块内实体 + ENDBLK）的 DXF 字节
        record_tags BLOCK_RECORD 表条目的 DXF 字节
        block_name 标注块名（`*D8xxxxx` 之类唯一名）
        handle     DIMENSION 实体的句柄
        text       尺寸文字（已剥格式码），供 `F.text` 列 / 编辑层使用
        measurement 测量值
        bbox       同 bounds

    `handle_base` 供调用方按「已有标注数」错开句柄区间，避免同一文档里
    两条新标注用重号（重号会被 ezdxf audit 当作冲突实体直接删掉）。
    """
    from ..render.fast_sub import SubBuilder

    ent, blocks = _make(kind, params)
    try:
        tpl = _template()
        blkname = ent.dxf.geometry
        blk = tpl.blocks.get(blkname)
        if blk is None:
            raise RuntimeError(f"标注块 {blkname} 未生成")
        n_inline = _inline_arrows(blk)

        # ── 几何 ──
        builder = SubBuilder()
        build_sub(ent, builder)
        if len(builder) == 0:
            raise RuntimeError("标注没有产生任何几何")
        sub = builder.build(1, np.array([0, len(builder)], dtype=np.int64))
        bounds = sub.row_bounds(0)

        # ── 尺寸文字 ──
        from ..render.text_layer import plain_text

        txt = ""
        for v in ent.virtual_entities():
            if v.dxftype() in ("TEXT", "MTEXT"):
                raw = str(v.text if v.dxftype() == "MTEXT" else v.dxf.text)
                txt = plain_text(raw, v.dxftype() == "MTEXT")
                break

        # ── 重发句柄 + 改名，保证与目标文件不冲突 ──
        # 块名也必须换：源文件里已有 `*D1`..`*Dn` 时直接沿用会撞名，
        # 撞名后 AutoCAD 会把两个块合并成混乱的一个。
        new_name = "*D%X" % (handle_base & 0xFFFFF)
        rec = tpl.block_records.get(blkname)
        if rec is None:
            raise RuntimeError(f"标注块 {blkname} 没有 BLOCK_RECORD")

        rec.dxf.handle = "%X" % handle_base
        rec.dxf.name = new_name
        rec.dxf.owner = "9"                 # BLOCK_RECORD 表自身
        blk.block.dxf.handle = "%X" % (handle_base + 1)
        blk.block.dxf.owner = "%X" % handle_base
        blk.block.dxf.name = new_name
        blk.endblk.dxf.handle = "%X" % (handle_base + 2)
        blk.endblk.dxf.owner = "%X" % handle_base
        ent.dxf.handle = "%X" % (handle_base + 3)
        ent.dxf.geometry = new_name
        for j, e in enumerate(blk):
            e.dxf.handle = "%X" % (handle_base + 16 + j)
            e.dxf.owner = "%X" % handle_base

        dim_tags = to_tags([ent])
        block_tags = to_tags([blk.block, *list(blk), blk.endblk])
        record_tags = to_tags([rec])

        return {
            "sub": sub,
            "bounds": bounds,
            "dim_tags": dim_tags,
            "block_tags": block_tags,
            "record_tags": record_tags,
            "block_name": new_name,
            "handle": "%X" % (handle_base + 3),
            "text": txt,
            "measurement": _measurement(ent),
            "dimtype": int(ent.dxf.dimtype),
            "kind": kind,
            "inlined": n_inline,
            "defpoint": (float(ent.dxf.defpoint.x),
                         float(ent.dxf.defpoint.y)),
        }
    finally:
        _dispose(ent, blocks)
