"""绘图命令（LINE / CIRCLE / ARC / LWPOLYLINE / POINT / TEXT）。

═══ 为什么新实体也要进列式数组 ═══
若新实体只写进 ezdxf（`self.doc`），就必须先 `ensure_ezdxf()`——那
是 14–18s。因此新实体**追加到列式数组末尾**，与打开的图纸同构：
渲染直接从数组读，保存时由 `_pending_patch` / 追加日志写回 DXF。

═══ 追加实体的三个必做动作 ═══
1. 所有列都 append 一个值（列长度必须始终等于实体数，漏一列就是
   「数组越界」或「读到别人的值」）。
2. `registry` 追加一行（渲染的可见性判定、图层、颜色都从这里读）。
3. `spatial` 记为 overlay（全量重建 336ms，不可每次编辑都做）。

═══ 句柄 ═══
新实体必须有唯一句柄。用「当前最大句柄 + 1」会与 DXF 的十六进制
惯例不符，但同文件内仍唯一；真正写入 DXF 时由 `_next_handle` 统一
发号，保证与 ezdxf 的 `$HANDSEED` 不冲突。这里先占一个高位段。
"""

from __future__ import annotations

import math

import numpy as np

from .base import Command, CommandError
from .delta import Delta

#: 新实体的句柄前缀。避开源文件里的小句柄（C00→C42 之类）。
#: 用 E 段（DXF 句柄是十六进制，E 段在真实图纸里很少用到万级）。
_NEW_HANDLE_BASE = 0xE00000


class DrawCommand(Command):
    """新增一个几何实体。"""

    name = "绘制"

    def __init__(self, kind: str, params: dict) -> None:
        super().__init__()
        self.kind = kind.upper()
        self.params = params

    def _run(self, tx) -> str:
        t = self.table
        F = t.F
        row = t.n                      # 追加位置
        kind = self.kind

        # ---------- 参数校验（宁可在命令期报错，也不要写入坏数据） ----------
        if kind == "LINE":
            p0 = _pt(self.params, "start")
            p1 = _pt(self.params, "end")
            if p0 == p1:
                raise CommandError("线段两端点重合")
            geom = _geom_line(p0, p1)
        elif kind == "CIRCLE":
            c = _pt(self.params, "center")
            r = float(self.params.get("radius", 0.0))
            if not (r > 0):
                raise CommandError("圆半径必须大于 0")
            geom = _geom_circle(c, r)
        elif kind == "ARC":
            c = _pt(self.params, "center")
            r = float(self.params.get("radius", 0.0))
            a0 = float(self.params.get("start_angle", 0.0))
            a1 = float(self.params.get("end_angle", 0.0))
            if not (r > 0):
                raise CommandError("圆弧半径必须大于 0")
            if abs((a1 - a0) % 360.0) < 1e-9:
                raise CommandError("圆弧起止角相同")
            geom = _geom_arc(c, r, a0, a1)
        elif kind == "POINT":
            p = _pt(self.params, "point")
            geom = _geom_point(p)
        elif kind == "LWPOLYLINE":
            pts = [(float(p[0]), float(p[1]),
                    float(p[2]) if len(p) > 2 else 0.0)
                   for p in self.params.get("points", [])]
            if len(pts) < 2:
                raise CommandError("多段线至少需要 2 个顶点")
            closed = bool(self.params.get("closed", False))
            geom = _geom_lwpolyline(pts, closed)
        elif kind == "TEXT":
            p = _pt(self.params, "insert")
            s = str(self.params.get("text", ""))
            h = float(self.params.get("height", 2.5))
            rot = float(self.params.get("rotation", 0.0))
            if not s:
                raise CommandError("文字内容为空")
            if not (h > 0):
                raise CommandError("字高必须大于 0")
            geom = _geom_text(p, s, h, rot)
        elif kind in _DIM_KINDS:
            geom = _geom_dimension(kind, self.params, t)
        elif kind == "INSERT":
            geom = _geom_insert(self.params, t)
        elif kind == "HATCH":
            geom = _geom_hatch(self.params, t)
        else:
            raise CommandError(f"不支持的绘制类型：{kind}")

        # ---------- 追加到列式数组 ----------
        # 多条标注一次追加时逐个分配句柄区间：两条新标注用同一个
        # `handle_base` 会产生重号，ezdxf audit 会把冲突实体直接删掉
        # （打开文件后发现「只画上了最后一条」）。
        n_before = t.n
        _append_row(tx, geom)
        # 登记「追加了一行」：追加不写既有列，不会自动产生 Delta，
        # 不显式记录的话撤销栈里就没有这一步（撤销会直接跳过）。
        # 同时把 geom 存进去，使重做能把实体真的画回来。
        tx.record_append(n_before, [geom])
        return geom["name"]


# ══════════════════════════════════════════════════════════════════
# 几何描述（纯字典，便于统一 append）
# ══════════════════════════════════════════════════════════════════

def _pt(d: dict, key: str) -> tuple[float, float]:
    v = d.get(key)
    if v is None:
        raise CommandError(f"缺少参数：{key}")
    if len(v) < 2:
        raise CommandError(f"参数 {key} 需要两个坐标")
    return (float(v[0]), float(v[1]))


def _geom_line(p0, p1) -> dict:
    x0, y0 = p0
    x1, y1 = p1
    aabb = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    return dict(kind="LINE", name="直线", type_str="LINE", aabb=aabb,
                p0=(x0, y0), p1=(x1, y1))


def _geom_circle(c, r) -> dict:
    x, y = c
    return dict(kind="CIRCLE", name="圆", type_str="CIRCLE",
                aabb=(x - r, y - r, x + r, y + r),
                p0=(x, y), radius=r)


def _geom_arc(c, r, a0_deg, a1_deg) -> dict:
    from ..io.fast_dxf import _arc_extent

    x, y = c
    box = _arc_extent(np.array([x]), np.array([y]), np.array([r]),
                      np.radians([a0_deg]), np.radians([a1_deg]))
    return dict(kind="ARC", name="圆弧", type_str="ARC",
                aabb=tuple(float(v) for v in box[0]),
                p0=(x, y), radius=r, a0=a0_deg, a1=a1_deg)


def _geom_point(p) -> dict:
    x, y = p
    # 零尺寸扩张，与 aabb.fast_aabb 一致
    return dict(kind="POINT", name="点", type_str="POINT",
                aabb=(x, y, x, y), p0=(x, y))


#: 标注类型（与 `dimension.DIM_KINDS` 同源，这里复制一份避免循环导入）
_DIM_KINDS = frozenset(("DIMLINEAR", "DIMALIGNED", "DIMANGULAR",
                        "DIMRADIUS", "DIMDIAMETER", "DIMORDINATE"))


def _geom_dimension(kind: str, params: dict, t) -> dict:
    """生成一条标注的几何描述 + 子图元 + 保存用的字节。

    ═══ 三条产出必须同源 ═══
    `dimension.generate()` 在**同一次** ezdxf 生成里同时取出：
        子图元（画面）、DIMENSION/块/表条目的字节（保存）、外接盒。
    若各自生成一次，DIMTXT 的舍入会让箭头差半像素，重开文件时标注
    会「跳一下」——用户会以为软件在乱动他的图。

    ═══ 句柄区间必须错开 ═══
    `handle_base` 按「本行行号」派生：同一文档里连画三条标注，若都用
    默认基址，三个 DIMENSION 会共用句柄，ezdxf audit 直接把后两个当作
    冲突实体删除。用行号派生保证唯一，且与 `_handle_at`（0xE00000 段）
    不重叠（标注走 0x7FFF0000 段）。
    """
    from .dimension import _HANDLE_STRIDE, generate

    # 句柄区间按**行号**派生。同一文档连画三条标注，若都用默认基址，
    # 三个 DIMENSION 会共用句柄 —— ezdxf audit 把后两个当冲突实体删掉，
    # 打开文件后发现「只画上了最后一条」。行号在追加前后都不变（新行
    # 的行号 = 当前 n），所以这样得到的基址稳定且唯一。
    base = 0x7FFF0000 + (int(getattr(t, "n", 0)) + 1) * _HANDLE_STRIDE

    try:
        r = generate(kind, params, handle_base=base)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc
    except Exception as exc:
        raise CommandError(f"标注生成失败：{type(exc).__name__}: {exc}") from exc

    box = r["bounds"]
    if box is None:
        raise CommandError("标注没有产生几何")

    # 保存用的载荷挂在 geom 上，由 `Document._append_text` 取用
    return dict(kind=kind, name=_DIM_NAMES.get(kind, "标注"),
                type_str="DIMENSION",
                aabb=(float(box[0]), float(box[1]),
                      float(box[2]), float(box[3])),
                sub=r["sub"],
                dim_tags=r["dim_tags"],
                block_tags=r["block_tags"],
                record_tags=r["record_tags"],
                block_name=r["block_name"],
                dim_text=r["text"],
                measurement=r["measurement"])


_DIM_NAMES = {
    "DIMLINEAR": "线性标注", "DIMALIGNED": "对齐标注",
    "DIMANGULAR": "角度标注", "DIMRADIUS": "半径标注",
    "DIMDIAMETER": "直径标注", "DIMORDINATE": "坐标标注",
}


def _geom_insert(params: dict, t) -> dict:
    """插入一个块引用：展开块 + 现造 INSERT 标签。

    ═══ 必须同时产出三样，缺一样就「看起来对、打开是空」 ═══
        子图元     画面（`kernel.blocks.expand_block`，与解析期同一套展开）
        INSERT 标签 保存（块名 / 插入点 / 缩放 / 旋转）
        外接盒     瓦片归属与 `fit` 视图

    ═══ 为什么块定义**不用**新建 ═══
    用户插入的是图纸里**已有的**块：它的定义已经在源文件的 BLOCKS 段与
    BLOCK_RECORD 表里。只写一条 INSERT 就能正确引用。若这里也去写一份
    块定义，文件里会出现两个同名块（ezdxf audit 报重复、AutoCAD 取前者），
    而两者的内容可能不一致 —— 属于制造数据损坏。

    ═══ 为什么不支持从外部文件导入块 ═══
    那需要合并 BLOCKS + BLOCK_RECORD + 所有引用的子块与文字样式，
    且必须处理「同名不同内容」的冲突策略。这是独立功能（`BLOCKIMPORT`），
    不在「插入引用」的范围内。
    """
    from ..kernel.blocks import block_table, expand_block

    name = str(params.get("name", "")).strip()
    if not name:
        raise CommandError("没有指定要插入的块名")
    if name.startswith("*"):
        # 匿名块（`*D1` 标注块、`*U3` 填充边界）由生成它的实体拥有，
        # 手工插入会得到一个「脱离标注的孤立标注图形」，改尺寸文字时
        # 也找不到宿主。明确拒绝，而不是悄悄画出个怪东西。
        raise CommandError("匿名块不能手工插入（它们属于标注等复合实体）")

    tbl = block_table(t.doc) if getattr(t, "doc", None) is not None else None
    if tbl is not None and tbl.get(name) is None:
        raise CommandError(f"图纸里没有块「{name}」")

    ins = _pt(params, "insert")
    sx = float(params.get("scale_x", 1.0))
    sy = float(params.get("scale_y", sx))
    rot = float(params.get("rotation", 0.0))
    if not (sx > 0 and sy > 0):
        raise CommandError("块缩放的 X/Y 比例必须大于 0")

    S, box = expand_block(t.doc, name, insert=ins, scale_x=sx, scale_y=sy,
                          rotation_deg=rot)
    if S is None or box is None:
        raise CommandError(f"块「{name}」展开后没有可见几何")

    doc = getattr(t, "doc", None)
    try:
        layer = (doc.layers.current if doc is not None else "") or "0"
    except Exception:
        layer = "0"

    return dict(kind="INSERT", name=f"块 {name}", type_str="INSERT",
                aabb=(float(box[0]), float(box[1]),
                      float(box[2]), float(box[3])),
                p0=(float(ins[0]), float(ins[1])),
                sub=S, block_name=name, layer=layer,
                insert=(float(ins[0]), float(ins[1])),
                scale_x=sx, scale_y=sy, rotation=rot)


def insert_tags(row: int, g: dict, layer: str = "0") -> bytes:
    """生成一条 INSERT 的 DXF 标签。

    句柄用 `_handle_at(row)` —— 与 `_append_rows` 分配给这一行的句柄
    完全一致。两边不一致时 ezdxf audit 会把该实体当冲突删掉，症状是
    「插入了，重开就没了」。

    `layer` 由调用方给：本函数还会在**重做**路径上被调用，那里没有
    `EditTable`（只有 `_AppendSink`），拿不到 `doc.layers`。图层名在
    创建那一刻就定下来了，跟着 geom 字典走比再去查文档更可靠 ——
    用户中途切换当前图层时，重做不应该把实体画到新图层上。
    """
    name = str(g["block_name"])
    layer = str(g.get("layer") or layer or "0")
    x, y = g["insert"]
    sx = float(g["scale_x"])
    sy = float(g["scale_y"])
    rot = float(g.get("rotation", 0.0))

    out: list[bytes] = []

    def tag(code: int, value) -> None:
        out.append(b"%3d\r\n" % code)
        if isinstance(value, str):
            out.append(value.encode("utf-8") + b"\r\n")
        else:
            out.append(("%.17g" % value).encode("ascii") + b"\r\n")

    tag(0, "INSERT")
    tag(5, _handle_at(row).decode("ascii").rstrip("\0"))
    # ═══ INSERT 必须写 100 子类标记 ═══
    #
    # 早先这里（以及 `append_entities_text`）不写 100，理由是「ezdxf 能
    # 正确读回」。**这条理由只对 ezdxf 成立**：实测把一条没有
    # `100 AcDbBlockReference` 的 INSERT 交给 ODA 转 DWG，它不报错、
    # audit 0 错，却把块名**静默改写**成 `$TD_AUDIT_GENERATED_(0)` ——
    # 图纸里只剩一个指向不存在块的空引用，块里的几何全没了。
    # 对照实验（同一文件、只改这三个标记）：
    #     100 AcDbEntity + 100 AcDbBlockReference  → BOLT   ✔
    #     只有 100（缺 330）                        → BOLT   ✔
    #     只有 330（缺 100）                        → $TD_AUDIT_GENERATED_(0)
    # 说明 330（属主）可以省，**子类标记不能省**。其它实体类型不做此要求
    # （LINE/CIRCLE/ARC/POINT/LWPOLYLINE/TEXT/SOLID 都试过，无 100 也正常），
    # 所以 `append_entities_text` 维持原样；差异是实测结论，不是风格选择。
    tag(100, "AcDbEntity")
    tag(8, layer)
    tag(100, "AcDbBlockReference")
    tag(2, name)
    tag(10, x)
    tag(20, y)
    tag(30, 0.0)
    # 41/42/43 与 50 只在非缺省时写出。
    # 缺省（1,1,1,0°）写出来也合法，但会让文件多出四个无意义标签，
    # 且与 AutoCAD 自己的写法不一致（它省略缺省值）。
    if abs(sx - 1.0) > 1e-12:
        tag(41, sx)
    if abs(sy - 1.0) > 1e-12:
        tag(42, sy)
    if abs(rot) > 1e-12:
        tag(50, rot)
    return b"".join(out)


def _geom_hatch(params: dict, t) -> dict:
    """新建一条 HATCH（实心或图案填充）。

    ═══ 为什么和 INSERT 一样要自带完整标签 ═══
    HATCH 的边界顶点、图案定义都不在列式数组里。只追加一行、只靠
    `append_entities_text` 写 p0x/p0y，保存出来会是一条**没有边界**的
    HATCH —— ezdxf audit 不报错，AutoCAD 重开却是空白。所以这里同时
    产出三样，走 INSERT 用过的同一条 `_clone_payloads` 通道：

        sub       图案线/实心子图元（渲染，文件里 HATCH 边界不可见）
        clone_tags 完整 HATCH 标签（保存，含边界顶点与图案定义）
        aabb      由边界多边形给出的外接盒（瓦片归属）

    ═══ 图案填充的两条一致性要求 ═══
    1. `.pat` 原值必须先经过 `hatch_patterns.transform()` 预变换，写进
       文件里的是**叠加过 52/41 之后**的 53/43/44/45/46/49。渲染侧的
       `fast_expand._hatch_pattern_lines()` 直接读这组值，两边天然一致。
    2. 即时显示用的子图元由同一组值经 `kernel.hatch.generate()` 生成 ——
       与保存后重开走同一套数学，不依赖 ezdxf 对象。
    """
    from ..render.fast_sub import SubBuilder

    raw_pts = params.get("points", [])
    pts: list[tuple[float, float]] = []
    for p in raw_pts:
        if p is None or len(p) < 2:
            continue
        x, y = float(p[0]), float(p[1])
        if x != x or y != y or abs(x) == float("inf") or abs(y) == float("inf"):
            raise CommandError("填充顶点含非法坐标")
        pts.append((x, y))
    if len(pts) >= 2 and pts[0] == pts[-1]:
        pts.pop()                       # 闭合点由组码 73 表达，不重复写
    if len(pts) < 3:
        raise CommandError("填充至少需要 3 个不重合的顶点")

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    box = (min(xs), min(ys), max(xs), max(ys))
    if box[2] - box[0] < 1e-9 or box[3] - box[1] < 1e-9:
        raise CommandError("填充区域退化（所有顶点共线）")

    # 图案参数：solid=True 忽略 pattern；否则 pattern 必填。
    solid = bool(params.get("solid", True))
    pattern = ""
    scale = 1.0
    angle = 0.0
    lines: list[dict] = []
    if not solid:
        from ..kernel.hatch_patterns import transform

        pattern = str(params.get("pattern") or "").strip()
        try:
            scale = float(params.get("scale", 1.0))
            angle = float(params.get("angle", 0.0))
        except (TypeError, ValueError) as exc:
            raise CommandError("图案比例与角度必须是数值") from exc
        if not pattern:
            raise CommandError("图案填充必须指定图案名")
        try:
            lines = transform(pattern, angle, scale)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

    b = SubBuilder()
    if solid:
        b.fill(xs, ys)
    else:
        from ..kernel.hatch import generate, pattern_definition

        defs = [pattern_definition(d["angle"], d["base"], d["offset"],
                                   d["dashes"]) for d in lines]
        for x0, y0, x1, y1 in generate([(xs, ys)], defs):
            b.line(x0, y0, x1, y1)
    sub = b.build(1, np.array([0, len(b)], dtype=np.int64))

    doc = getattr(t, "doc", None)
    try:
        layer = (doc.layers.current if doc is not None else "") or "0"
    except Exception:
        layer = "0"

    return dict(kind="HATCH", name="填充", type_str="HATCH", aabb=box,
                p0=(box[0], box[1]), points=list(pts), solid=solid,
                pattern=pattern.upper(), pattern_scale=scale,
                pattern_angle=angle, pattern_lines=lines,
                sub=sub, layer=layer)


def hatch_tags(row: int, g: dict, layer: str = "0") -> bytes:
    """生成一条 HATCH 的 DXF 标签（结构与 ezdxf `add_hatch` 一致）。"""
    pts = list(g.get("points") or [])
    layer = str(g.get("layer") or layer or "0")
    solid = bool(g.get("solid", True))
    out: list[bytes] = []

    def tag(code: int, value) -> None:
        out.append(b"%3d\r\n" % code)
        if isinstance(value, str):
            out.append(value.encode("utf-8") + b"\r\n")
        elif isinstance(value, int):
            out.append(b"%d\r\n" % value)
        else:
            out.append(("%.17g" % float(value)).encode("ascii") + b"\r\n")

    tag(0, "HATCH")
    tag(5, _handle_at(row).decode("ascii").rstrip("\0"))
    tag(100, "AcDbEntity")
    tag(8, layer)
    tag(100, "AcDbHatch")
    tag(10, 0.0)                        # 标高点，不是坐标顶点
    tag(20, 0.0)
    tag(30, 0.0)
    tag(210, 0.0)
    tag(220, 0.0)
    tag(230, 1.0)
    tag(2, "SOLID" if solid else str(g.get("pattern") or "ANSI31"))
    tag(70, 1 if solid else 0)          # bit0 = 实心填充
    tag(71, 0)                          # 关联性
    tag(91, 1)                          # 一条边界路径
    tag(92, 3)                          # bit0 外部 + bit1 多段线
    tag(72, 0)                          # 无凸度
    tag(73, 1)                          # 闭合
    tag(93, len(pts))
    for x, y in pts:
        tag(10, x)
        tag(20, y)
    tag(97, 0)                          # 源边界对象数
    tag(75, 0 if solid else 1)
    tag(76, 1)
    if not solid:
        # 图案定义：53/43/44/45/46/49 已是 52/41 预变换后的值，
        # 不能再乘一遍比例或叠加旋转角。
        tag(52, float(g.get("pattern_angle", 0.0)))
        tag(41, float(g.get("pattern_scale", 1.0)))
        tag(77, 0)
        lines = list(g.get("pattern_lines") or [])
        tag(78, len(lines))
        for d in lines:
            tag(53, d["angle"])
            bx, by = d["base"]
            ox, oy = d["offset"]
            tag(43, bx)
            tag(44, by)
            tag(45, ox)
            tag(46, oy)
            dashes = tuple(d["dashes"])
            tag(79, len(dashes))
            for dash in dashes:
                tag(49, dash)
    tag(98, 0)
    return b"".join(out)


def _geom_lwpolyline(pts, closed: bool) -> dict:
    from ..kernel.aabb import lwpolyline_bbox

    box = lwpolyline_bbox(pts, closed)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return dict(kind="LWPOLYLINE", name="多段线", type_str="LWPOLYLINE",
                aabb=box, p0=(xs[0], ys[0]), pts=pts, closed=closed)


def _geom_text(p, s, h, rot) -> dict:
    from ..kernel.aabb import text_bbox

    x, y = p
    box = text_bbox(s, (x, y), h, rot, halign=0, valign=0)
    return dict(kind="TEXT", name="文字", type_str="TEXT", aabb=box,
                p0=(x, y), text=s, height=h, rot=rot)


# ══════════════════════════════════════════════════════════════════
# 追加到列式数组
# ══════════════════════════════════════════════════════════════════

def _append_row(tx, g: dict) -> int:
    """追加单个实体。返回新行号。"""
    return _append_rows(tx, [g])[0]


def _append_rows(tx, geoms: list[dict]) -> list[int]:
    """批量追加实体行，返回新行号列表。

    ═══ 为什么必须批量 ═══
    `np.append` 每次都复制整列。200k 图纸上实测单列 0.3–8ms（图层列
    8ms，句柄 3ms，AABB 3ms），一条实体要碰 23 列 ≈ 30–50ms。
    画 100 个图形就是 **5 秒**——用户会认为软件卡死。
    批量把 23×N 次整列拷贝压成 23 次：100 个图形从 5015ms 降到
    只需一次拷贝。

    ═══ 列长度必须严格等于实体数 ═══
    漏一列、或某列为 None 时直接跳过，会让该列比实体数短。后果不是
    「少一个值」而是「后面所有行读到别人的值」——而报错位置离肇事
    点极远。因此所有列统一走 `_cat`，它会补齐历史空洞。
    """
    t = tx.table
    F = t.F
    k = len(geoms)
    if k == 0:
        return []
    n0 = t.n
    rows = list(range(n0, n0 + k))

    # ---------- 顶点池（整批一次拼接） ----------
    if F.vert_off is None:
        F.vert_x = np.zeros(0, dtype=np.float64)
        F.vert_y = np.zeros(0, dtype=np.float64)
        F.vert_b = np.zeros(0, dtype=np.float64)
        F.vert_off = np.zeros(1, dtype=np.int64)
        F.vert_closed = np.zeros(0, dtype=bool)

    slot = int(F.vert_closed.size)
    lwp_slot_new = np.full(k, -1, dtype=np.int64)
    poly_slot_new = np.full(k, -1, dtype=np.int64)
    vx: list[float] = []
    vy: list[float] = []
    vb: list[float] = []
    counts: list[int] = []
    closeds: list[bool] = []
    for i, g in enumerate(geoms):
        if g["kind"] != "LWPOLYLINE":
            continue
        pts = g["pts"]
        vx.extend(float(p[0]) for p in pts)
        vy.extend(float(p[1]) for p in pts)
        vb.extend(float(p[2]) if len(p) > 2 else 0.0 for p in pts)
        counts.append(len(pts))
        closeds.append(bool(g.get("closed", False)))
        lwp_slot_new[i] = slot
        slot += 1

    # ---------- 公共列 ----------
    handles = [_handle_at(n0 + i) for i in range(k)]
    F.handles = _cat(F.handles, np.array(handles, dtype=F.handles.dtype), n0)
    F.types = _cat(F.types,
                   np.array([g["type_str"] for g in geoms],
                            dtype=F.types.dtype), n0)
    F.layers = _cat(F.layers,
                    np.array([_layer_bytes(t)] * k, dtype=F.layers.dtype), n0)
    F.ltypes = _cat(F.ltypes,
                    np.array([b"BYLAYER"] * k, dtype=F.ltypes.dtype), n0)
    F.colors = _cat(F.colors, np.full(k, 256, dtype=F.colors.dtype), n0)
    F.lineweights = _cat(F.lineweights,
                         np.full(k, -1, dtype=F.lineweights.dtype), n0)
    F.fallback = _cat(F.fallback, np.zeros(k, dtype=bool), n0)

    F.aabb = np.concatenate(
        [F.aabb, np.array([g["aabb"] for g in geoms], dtype=F.aabb.dtype)])

    # ---------- 几何列（本类型用不到的填 NaN） ----------
    p0s = [g.get("p0", (0.0, 0.0)) for g in geoms]
    p1s = [g.get("p1") for g in geoms]
    F.p0x = _cat(F.p0x, np.array([p[0] for p in p0s], dtype=np.float64), n0)
    F.p0y = _cat(F.p0y, np.array([p[1] for p in p0s], dtype=np.float64), n0)
    F.p1x = _cat(F.p1x, np.array([p[0] if p else np.nan for p in p1s],
                                 dtype=np.float64), n0)
    F.p1y = _cat(F.p1y, np.array([p[1] if p else np.nan for p in p1s],
                                 dtype=np.float64), n0)
    F.radius = _cat(F.radius,
                    np.array([g.get("radius", np.nan) for g in geoms],
                             dtype=np.float64), n0)
    F.a0 = _cat(F.a0, np.array([g.get("a0", np.nan) for g in geoms],
                               dtype=np.float64), n0)
    F.a1 = _cat(F.a1, np.array([g.get("a1", np.nan) for g in geoms],
                               dtype=np.float64), n0)

    # ---------- 顶点池写入 ----------
    if counts:
        F.vert_x = np.concatenate([F.vert_x, np.array(vx, dtype=F.vert_x.dtype)])
        F.vert_y = np.concatenate([F.vert_y, np.array(vy, dtype=F.vert_y.dtype)])
        F.vert_b = np.concatenate([F.vert_b, np.array(vb, dtype=F.vert_b.dtype)])
        F.vert_off = np.concatenate(
            [F.vert_off, F.vert_off[-1] + np.cumsum(counts, dtype=np.int64)])
        F.vert_closed = np.concatenate(
            [F.vert_closed, np.array(closeds, dtype=bool)])

    # 槽号列在这批追加之后才对齐到 n0+k（必须最后做，长度依赖新行数）
    F.lwp_slot = _cat_slot(F.lwp_slot, lwp_slot_new, n0)
    F.poly_slot = _cat_slot(F.poly_slot, poly_slot_new, n0)

    # ---------- 文字列 ----------
    F.text = _cat_text(F.text, [g.get("text", "") for g in geoms], n0)
    F.t_height = _cat(F.t_height,
                      np.array([g.get("height", np.nan) for g in geoms],
                               dtype=np.float64), n0)
    F.t_rot = _cat(F.t_rot,
                   np.array([g.get("rot", np.nan) for g in geoms],
                            dtype=np.float64), n0)
    F.t_halign = _cat(F.t_halign, np.zeros(k, dtype=np.float64), n0)
    F.t_valign = _cat(F.t_valign, np.zeros(k, dtype=np.float64), n0)
    F.t_attach = _cat(F.t_attach, np.ones(k, dtype=np.float64), n0)
    # 新增的文字实体没有参考矩形宽度（我们只画单行 TEXT）。
    # 必须补这一列：老的 `FastEntities` 里它是 None，`_cat` 会造一列
    # 全 NaN；缺了它渲染层取组码 41 会 AttributeError。
    F.t_width = _cat(F.t_width,
                     np.full(k, np.nan, dtype=np.float64), n0)
    # 新追加的实体平移量为 0（它们从当前位置开始记账）。
    # 漏了这两列 → 「画一条标注，再移动它」直接 IndexError：
    # `xlat_dx` 只有源实体那么长，新行取不到值。
    F.xlat_dx = _cat(F.xlat_dx, np.zeros(k, dtype=np.float64), n0)
    F.xlat_dy = _cat(F.xlat_dy, np.zeros(k, dtype=np.float64), n0)
    F.xform_a = _cat(F.xform_a, np.zeros(k, dtype=np.float64), n0)
    F.xform_k = _cat(F.xform_k, np.ones(k, dtype=np.float64), n0)
    F.baked_dx = _cat(F.baked_dx, np.zeros(k, dtype=np.float64), n0)
    F.baked_dy = _cat(F.baked_dy, np.zeros(k, dtype=np.float64), n0)
    F.baked_a = _cat(F.baked_a, np.zeros(k, dtype=np.float64), n0)
    F.baked_k = _cat(F.baked_k, np.ones(k, dtype=np.float64), n0)

    # ---------- 子图元（标注/填充等复合实体的几何） ----------
    # 必须在 `F.sub` 上**追加**，而不是重建整个 `SubGeom`：`SubBuilder`
    # 只在解析期跑一次，重跑要重新展开全图（200k 实测 1.2s）——画一条
    # 标注卡一秒，用户会以为死机。`extend_sub` 只拼末几行，实测 <1ms。
    sub_delta = _sub_delta_of(geoms)
    # ═══ 即便本批没有子图元，也必须给 `off` 补项 ═══
    # `off.size` 的契约是「行数 + 1」。早先这里只在 `sub_delta` 非空时
    # 才 extend，于是「已有标注的图上再画一条直线」之后 `off` 比实体数
    # 短一项——渲染层按行号取 `off[r+1]` 直接 IndexError。
    # 只在「两边都空」时跳过（源文件本来就没有复合实体）。
    if sub_delta is not None or F.sub is not None:
        from ..render.fast_sub import extend_sub

        F.sub = extend_sub(F.sub, sub_delta, k, n_old=n0)

    # ---------- 标注的保存载荷 ----------
    # 标注的字节**不能**由 `append_entities_text` 现场生成：那里只有
    # 列式数组（p0x/p1x/...），而标注要做的是「三处插入 + 匿名块」。
    # 所以在生成那一刻就把三段字节存到文档上，保存时直接取用。
    _register_dim_payloads(t, rows, geoms)

    # ---------- 派生结构 ----------
    _append_registry(t, rows, geoms, handles)
    for r, g in zip(rows, geoms):
        _append_spatial(t, r, g["aabb"])

    tx.rows.update(rows)
    return rows


def _register_dim_payloads(t, rows, geoms) -> None:
    """把标注的三段字节按行号登记到文档（保存时取用）。

    ═══ 为什么挂在文档上，而不是每次保存时重新生成 ═══
    重新生成会得到**新的随机块名与句柄**：撤销/重做一次、或保存两次，
    文件里的标注就会换一批 `*Dxxxx` 块名。真实图纸里这属于「每次保存
    都在改动图元标识」，外部引用（图纸集、外部参照、修订云线）会失配。
    生成一次、存下来反复用，才是最省事也最稳的。
    """
    doc = getattr(t, "doc", None)
    if doc is None:
        return
    for r, g in zip(rows, geoms):
        if not g.get("dim_tags"):
            continue
        store = getattr(doc, "_dim_payloads", None)
        if store is None:
            store = {}
            doc._dim_payloads = store
        store[int(r)] = {
            "dim_tags": g["dim_tags"],
            "block_tags": g.get("block_tags") or b"",
            "record_tags": g.get("record_tags") or b"",
            "name": g.get("block_name") or "",
        }

    # 克隆的 INSERT / HATCH / SPLINE：完整标签存在文档上，保存时直接写。
    # 这三类无法从列式数组重建（块名、图案线、节点矢量都不在列里）。
    #
    # 新插入的 INSERT 走同一条通道：它自带现造的标签（块名 + 插入点 +
    # 缩放 + 旋转），列式数组里没有块名这一列。若交给
    # `append_entities_text`，那里只认 p0x/p0y 与 type_str，写出来的
    # INSERT 会**没有组码 2（块名）** —— 一条没有任何引用的块引用，
    # ezdxf 读回即报错、ODA 直接拒绝转换。
    for r, g in zip(rows, geoms):
        tags = g.get("clone_tags")
        if not tags and g.get("type_str") == "INSERT":
            tags = insert_tags(int(r), g, g.get("layer") or "0")
        if not tags and g.get("type_str") == "HATCH":
            tags = hatch_tags(int(r), g, g.get("layer") or "0")
        if not tags:
            continue
        cstore = getattr(doc, "_clone_payloads", None)
        if cstore is None:
            cstore = {}
            doc._clone_payloads = cstore
        cstore[int(r)] = tags


def _sub_delta_of(geoms: list[dict]):
    """把本批 `geoms` 里的子图元合成一张单「批」子图元表。

    返回 `SubGeom`（`off = [0, ..., m]`，长度 = 批内行数 + 1），
    没有子图元时返回 None。

    ═══ 为什么允许「中间行有空」 ═══
    一次 `_append_rows` 可能同时追加普通线（无子图元）和标注（有）。
    规定**只有批内最后一行**带子图元会让 `_append_rows` 无法逐行对齐，
    所以这里按批内行序逐行拼：`off[i]` 给出第 i 行从哪个子图元开始。
    这样即便顺序是「标注、线、标注」也能正确摆放。
    """
    from ..render.fast_sub import SubGeom, SubBuilder

    parts = [g.get("sub") for g in geoms]
    if not any(p is not None for p in parts):
        return None

    b = SubBuilder()
    off = [0]
    for p in parts:
        if p is not None and len(p) > 0:
            # 复制到 builder 的列表里（p 是一个独立的 SubGeom）
            for i in range(len(p)):
                k = int(p.kind[i])
                b.kind.append(k)
                b.f.append(tuple(float(x) for x in p.f[i]))
                a, c = int(p.p_off[i]), int(p.p_off[i + 1])
                b.px.extend(float(x) for x in p.px[a:c])
                b.py.extend(float(x) for x in p.py[a:c])
                if p.pb is not None and p.pb.size:
                    b.pb.extend(float(x) for x in p.pb[a:c])
                else:
                    b.pb.extend([0.0] * (c - a))
                b.p_off.append(len(b.px))
                txt = ""
                if p.txt is not None and i < len(p.txt):
                    txt = p.txt[i] or ""
                b.txt.append(txt)
        off.append(len(b.kind))

    if not b.kind:
        return None
    return b.build(len(geoms), np.array(off, dtype=np.int64))


def _cat(col, values, n_old: int, fill=None):
    """把 `values` 拼到列尾；列缺失或过短时先补齐历史空洞。

    `n_old` 是本批追加前的实体数。列若为 None 或短于它，说明之前有
    代码漏了某列——这里补上而不是继续错位。
    """
    dtype = values.dtype if values.size else (
        col.dtype if col is not None else np.float64)
    if col is None:
        col = np.zeros(0, dtype=dtype)
    if col.size < n_old:
        pad = n_old - col.size
        if fill is None:
            fill = np.nan if np.issubdtype(dtype, np.floating) else 0
        col = np.concatenate([col, np.full(pad, fill, dtype=dtype)])
    if values.size == 0:
        return col
    return np.concatenate([col, values.astype(dtype, copy=False)])


def _cat_text(col, values, n_old: int):
    """字符串列（dtype=object）：缺失历史行补空串。"""
    vals = np.array(values, dtype=object)
    if col is None:
        col = np.empty(0, dtype=object)
    if col.size < n_old:
        col = np.concatenate(
            [col, np.array([""] * (n_old - col.size), dtype=object)])
    return np.concatenate([col, vals])


def _cat_slot(col, values, n_old: int):
    """槽号列：缺失历史行补 -1（-1 = 不是该类型）。"""
    if col is None:
        col = np.full(n_old, -1, dtype=np.int64)
    elif col.size < n_old:
        col = np.concatenate([col, np.full(n_old - col.size, -1, dtype=col.dtype)])
    return np.concatenate([col, values.astype(col.dtype, copy=False)])


def _handle_at(row: int) -> bytes:
    """第 `row` 行的句柄。用行号发号，保证同一文件内唯一。"""
    return ("%X" % (_NEW_HANDLE_BASE + row)).encode("ascii")[:24].ljust(24, b"\0")


def _layer_bytes(t) -> bytes:
    """新实体放在当前图层（`Document.layers` 的 current）。

    `t` 是 `EditTable`（不是 Transaction）。图层从 `t.doc` 取。
    """
    doc = getattr(t, "doc", None)
    cur = "0"
    if doc is not None:
        try:
            cur = doc.layers.current or "0"
        except Exception:
            cur = "0"
    return cur.encode("utf-8")[:64]


def _append_registry(t, rows, geoms, handles) -> None:
    """注册表批量追加（渲染的可见性/样式来源）。

    走 `add_many` 而不是循环 `add`：前者按倍增扩容，200k 行上循环
    `add` 会反复整列复制。
    """
    reg = getattr(t.doc, "registry", None)
    if reg is None:
        return
    from ..kernel.registry import EntityRecord

    layer = _layer_bytes(t).decode("utf-8", "replace")
    recs = []
    for h, g in zip(handles, geoms):
        recs.append(EntityRecord(
            handle=h.decode("ascii", "replace").rstrip("\0"),
            dxftype=g["type_str"],
            layer=layer,
            color=256,          # BYLAYER
            ltype="BYLAYER",
            lineweight=-1,
            aabb=g["aabb"],
        ))
    try:
        reg.add_many(recs)
    except Exception:
        # 注册表不可写时至少别让编辑失败；渲染会退回按 fast 数组画
        pass


def _append_spatial(t, row: int, aabb) -> None:
    """空间索引：改动进 overlay，不触发全量重建（249–336ms）。"""
    sp = getattr(t.doc, "spatial", None)
    if sp is None:
        return
    try:
        sp.add_override(row, aabb)
    except AttributeError:
        pass


class DeleteCommand(Command):
    """删除实体（逻辑删除：行标记为 dead，保存时省略）。"""

    name = "删除"
    edits_entities = True

    def __init__(self, handles: list[str]) -> None:
        super().__init__()
        self.handles = handles

    def target_handles(self):
        return list(self.handles)

    def _run(self, tx) -> str:
        t = self.table
        rows = []
        for h in self.handles:
            rows.append(t.row_of(h))
        if not rows:
            raise CommandError("没有要删除的实体")

        # ????????? Document ???????????
        newly = t.doc.mark_dead(rows)
        for r in rows:
            tx.note_row(r)
        # 删除是结构性改动：增量保存无法表达「少了一个实体」
        tx.mark_structural()
        # 删除不写任何列 → 没有 Delta → 撤销会无事可做，`_dead_rows`
        # 也永远恢复不了（实测「撤销删除后实体仍然不显示」）。
        # 这里显式记一条「把这几个行号从删除集合里移除」的逆操作。
        if newly:
            tx.deltas.append(Delta(col="", idx="undelete", old=list(newly),
                                   new=None))
        return f"删除 {len(rows)} 个实体"


# ══════════════════════════════════════════════════════════════════
# 复合实体的复制（DIMENSION / INSERT / HATCH / SPLINE）
# ══════════════════════════════════════════════════════════════════

#: 复制时块名与句柄的新段。与 `_NEW_HANDLE_BASE`(0xE00000)、
#: 标注的 `_HANDLE_BASE`(0x7FFF0000) 都错开，避免同文件内重号。
#: ezdxf audit 遇到重号会**直接删掉**后一个实体，症状是「复制了，
#: 但重开只剩一个」。
_CLONE_HANDLE_BASE = 0x6FF00000
_CLONE_STRIDE = 64


def _clone_handle_base(row: int, seq: int = 0) -> int:
    """复制副本的句柄基址。按行号 + 序号派生，保证同文件内唯一。"""
    return _CLONE_HANDLE_BASE + (int(row) + 1) * _CLONE_STRIDE + int(seq) * 0x1000


def _remap_handle(tags: bytes, mapping: dict) -> bytes:
    """把 DXF 标签里出现的旧句柄换成新句柄（组码 5 / 330 / 340 / 350）。

    只替换**精确匹配**的整值，不做子串替换：句柄 `8F` 是 `8F0` 的子串，
    子串替换会把无关的句柄改坏。
    """
    from ..io.fast_write import split_tags

    if not mapping:
        return tags
    out: list[bytes] = []
    for code, cline, vline in split_tags(tags):
        if code in (5, 105, 330, 340, 350, 360):
            key = vline.strip().decode("ascii", "replace")
            new = mapping.get(key)
            if new is not None:
                out.append(cline)
                out.append(new.encode("ascii") + b"\r\n")
                continue
        out.append(cline)
        out.append(vline)
    return b"".join(out)


def _rename_block(tags: bytes, mapping: dict) -> bytes:
    """把 BLOCK / BLOCK_RECORD / DIMENSION 里的 2 号组码（块名）换掉。"""
    from ..io.fast_write import split_tags

    out: list[bytes] = []
    seen_block = False
    for code, cline, vline in split_tags(tags):
        if code == 2:
            key = vline.strip().decode("utf-8", "replace")
            new = mapping.get(key)
            if new is not None:
                out.append(cline)
                out.append(new.encode("utf-8") + b"\r\n")
                seen_block = True
                continue
        out.append(cline)
        out.append(vline)
    _ = seen_block
    return b"".join(out)


def clone_dim_payload(payload: dict, row: int, dx: float, dy: float,
                      seq: int = 0) -> dict:
    """克隆一条标注的三段字节，平移 (dx, dy) 并换掉句柄与块名。

    ═══ 为什么整段克隆而不是重新 generate ═══
    重新 generate 会按当前点击参数重建，尺寸文字、DIMVAR 覆盖、
    箭头样式全部重来一遍 —— 复制出来的标注可能和原件不一致
    （例如用户改过尺寸文字成 "L=900mm"，重建后变回 "900"）。
    复制必须**逐字节等价**，只换标识、只平移。
    """
    from ..io.tags_xlate import translate_entity

    dim_tags = payload.get("dim_tags") or b""
    block_tags = payload.get("block_tags") or b""
    record_tags = payload.get("record_tags") or b""
    old_name = payload.get("name") or ""

    base = _clone_handle_base(row, seq)
    new_name = "*D%X" % (base & 0xFFFFF)

    # 句柄映射：BLOCK_RECORD(base) / BLOCK(base+1) / ENDBLK(base+2) /
    # DIMENSION(base+3) / 块内实体(base+16+j)。块内实体的旧句柄无规律，
    # 按出现顺序重发 —— 只要同文件内唯一、且 owner 指向新表记录即可。
    from ..io.fast_write import split_tags

    mapping: dict[str, str] = {}
    for code, _c, vline in split_tags(record_tags):
        if code == 5:
            mapping[vline.strip().decode("ascii", "replace")] = "%X" % base
    for code, _c, vline in split_tags(block_tags):
        if code == 5:
            old = vline.strip().decode("ascii", "replace")
            if old not in mapping:
                mapping[old] = "%X" % (base + 16 + len(mapping))
    for code, _c, vline in split_tags(dim_tags):
        if code == 5:
            mapping[vline.strip().decode("ascii", "replace")] = "%X" % (base + 3)

    names = {old_name: new_name} if old_name else {}
    out_dim = _rename_block(_remap_handle(dim_tags, mapping), names)
    out_blk = _rename_block(_remap_handle(block_tags, mapping), names)
    out_rec = _rename_block(_remap_handle(record_tags, mapping), names)

    # 平移：DIMENSION 走 tags_xlate（含 12/22 补位）；块定义**不动**
    # —— 块内容已在世界坐标，靠 DIMENSION 的 12/22 整体搬过去。
    out_dim = translate_entity(out_dim, "DIMENSION", dx, dy)
    return {"dim_tags": out_dim, "block_tags": out_blk,
            "record_tags": out_rec, "name": new_name}


def _clone_composite(t, row: int, dx: float, dy: float, seq: int) -> dict | None:
    """克隆一条复合实体，返回可直接喂给 `_append_row` 的几何描述。

    ═══ 三条产出都要克隆，缺一不可 ═══
        子图元（画面）        `clone_sub`
        保存字节               `clone_dim_payload`（DIMENSION）
                              或原样重写（INSERT/HATCH/SPLINE 走普通追加）
        外接盒                 由平移后的子图元重算
    只克隆画面、不克隆字节 → 「复制后重开，副本消失了」。
    """
    import numpy as _np

    F = t.F
    ty = t.type_of(row)
    doc = getattr(t, "doc", None)

    # ── 子图元 ──
    S = getattr(F, "sub", None)
    sub = clone_sub(S, row, dx, dy)
    if sub is not None:
        # 平移后重算包围盒（解析式，不重跑展开）
        box = _translated_bounds(sub, dx, dy)
    else:
        bb = F.aabb[row]
        box = (float(bb[0]) + dx, float(bb[1]) + dy,
               float(bb[2]) + dx, float(bb[3]) + dy)

    p0 = (float(F.p0x[row]) + dx, float(F.p0y[row]) + dy)
    g = dict(kind=ty, name=ty, type_str=ty, aabb=box, p0=p0)

    if ty == "DIMENSION":
        store = getattr(doc, "_dim_payloads", None) or {}
        payload = store.get(int(row))
        if payload is None:
            # 源文件里的标注：字节在源文件里，`_make_patch` 会按平移量
            # 处理。但**副本是新行**，源字节不会被复制 —— 必须现场造。
            payload = _payload_from_source(t, row)
        if payload is None:
            return None
        cloned = clone_dim_payload(payload, int(t.n), dx, dy, seq)
        g.update(dim_tags=cloned["dim_tags"],
                 block_tags=cloned["block_tags"],
                 record_tags=cloned["record_tags"],
                 block_name=cloned["name"])
    elif ty in ("INSERT", "HATCH", "SPLINE"):
        # 这三类的完整定义（块名、图案线、样条节点矢量）列式数组里没有，
        # 只能回原文整段克隆。
        blob = _source_tags(t, row)
        if blob is None:
            return None
        from ..io.tags_affine import transform_entity
        from ..io.tags_xlate import translate_entity

        # ═══ 先叠加源行已保存的累计变换，再叠加本次复制位移 ═══
        # `_source_tags` 取的是**磁盘原文**；源实体移动/旋转后的累计量
        # 只在 `xlat/xform` 列里，尚未写进这些字节。若只叠加复制位移，
        # 副本落盘后会丢掉源行此前的移动量（P0-4）。
        sa = float(getattr(F, "xform_a", [0])[row]) \
            if getattr(F, "xform_a", None) is not None else 0.0
        sk = float(getattr(F, "xform_k", [1])[row]) \
            if getattr(F, "xform_k", None) is not None else 1.0
        sx = float(getattr(F, "xlat_dx", [0])[row]) \
            if getattr(F, "xlat_dx", None) is not None else 0.0
        sy = float(getattr(F, "xlat_dy", [0])[row]) \
            if getattr(F, "xlat_dy", None) is not None else 0.0
        if sk != 1.0:
            blob = transform_entity(blob, ty, factor=sk)
        if sa != 0.0:
            blob = transform_entity(blob, ty, angle=sa)
        blob = translate_entity(blob, ty, sx + dx, sy + dy)
        # ═══ 句柄必须换掉 ═══
        # 原实体还在文件里，副本若沿用同一个句柄，ezdxf audit 会把后者
        # 当作冲突实体**直接删掉** —— 症状是「复制了，重开只剩一个」。
        # 用 `_append_rows` 即将分配给这一行的同一个句柄，两边一致。
        new_h = _handle_at(int(t.n) + seq)
        old_h = _entity_handle(blob)
        if old_h:
            blob = _remap_handle(blob, {old_h: new_h.decode("ascii").rstrip("\0")})
        g["clone_tags"] = blob
        g["clone_handle"] = new_h

    if sub is not None:
        g["sub"] = sub
    return g


def _entity_handle(block: bytes) -> str:
    """取标签块里组码 5 的值（实体句柄）。"""
    from ..io.fast_write import split_tags

    for code, _c, vline in split_tags(block):
        if code == 5:
            return vline.strip().decode("ascii", "replace")
    return ""


def _source_tags(t, row: int) -> bytes | None:
    """取某行实体在**源文件**里的原始标签字节。

    `INSERT` / `HATCH` / `SPLINE` 的完整定义（块名、图案定义、样条
    节点矢量…）列式数组里没有，只能回原文读。读不到返回 None ——
    宁可报错，也不要写出一个「看起来能开、其实缺定义」的副本。
    """
    F = t.F
    src = getattr(F, "src", None)
    if src is None or src.eb0 is None:
        return None
    # row 是**内存行号**；保存后重绑源时源条目号 ≠ 行号。
    if src.rows is not None:
        k = next((j for j in range(int(src.eb0.size))
                  if int(src.rows[j]) == int(row)), -1)
    else:
        k = int(row)
    if k < 0 or k >= int(src.eb0.size):
        return None
    raw = getattr(F, "raw", None)
    if raw is None:
        return None
    b0, b1 = int(src.eb0[k]), int(src.eb1[k])
    return raw[b0:b1].tobytes()


def _payload_from_source(t, row: int) -> dict | None:
    """为源文件里的标注造一份 payload（供复制用）。

    源文件的标注字节在磁盘上，`_make_patch` 按平移量改写它；但**副本是
    新行**，必须自带一份完整的三段字节。这里取原文的 DIMENSION 标签，
    再从原文 BLOCKS 段取 `*Dn` 块定义与 BLOCK_RECORD 表条目。
    """
    dim = _source_tags(t, row)
    if dim is None:
        return None
    import re as _re

    m = _re.search(rb"\r\n  2\r\n(\*D[^\r\n]*)\r\n", dim)
    if m is None:
        return None
    name = m.group(1).decode("utf-8", "replace")

    F = t.F
    raw = getattr(F, "raw", None)
    if raw is None:
        return None
    buf = raw.tobytes()

    # ═══ 不能直接 `find(b"  2\r\n" + name)` ═══
    # 同一个块名在文件里出现**两次**：BLOCK_RECORD 表条目（组码 2）和
    # BLOCKS 段里的块定义（组码 2）。而且 DXF 的段序是
    # ``TABLES → BLOCKS → ENTITIES``，表在**前**、块定义在**后** ——
    # 直接 find 拿到的是表条目，`rfind("0\r\nBLOCK")` 于是找到 -1
    # （那个位置之前只有 BLOCK_RECORD），整条克隆链静默失败。
    #
    # 改成顺序扫描 (组码, 值) 对：记录所有 `0/BLOCK` 与 `0/BLOCK_RECORD`
    # 的起点，再按「其后第一条 2 号组码等于目标名」配对。
    block_tags = _find_record_bytes(buf, b"BLOCK", b"BLOCK", name)
    record_tags = _find_record_bytes(buf, b"BLOCK_RECORD", b"BLOCK_RECORD",
                                     name)
    if block_tags is None or record_tags is None:
        return None
    return {"dim_tags": dim, "block_tags": block_tags,
            "record_tags": record_tags, "name": name}


def _scan_tags(buf: bytes):
    """顺序产出 (组码, 值, 起点, 终点)。值已 strip。"""
    pos = 0
    n = len(buf)
    while pos < n:
        e1 = buf.find(b"\n", pos)
        if e1 < 0:
            return
        e2 = buf.find(b"\n", e1 + 1)
        if e2 < 0:
            return
        try:
            code = int(buf[pos:e1].strip())
        except ValueError:
            return
        yield code, buf[e1 + 1:e2].strip(), pos, e2 + 1
        pos = e2 + 1


def _find_record_bytes(buf: bytes, kind: bytes, want: bytes,
                       name: str) -> bytes | None:
    """找一条以 `0/<kind>` 开头、组码 2 等于 `name` 的记录字节。

    `kind` 是 `BLOCK` 或 `BLOCK_RECORD`。`want` 是结束标记：块定义到
    `0/ENDBLK`（含），表条目到下一个 `0/组码` 之前。
    """
    nb = name.encode("utf-8")
    start = None
    matched = False
    for code, val, b0, b1 in _scan_tags(buf):
        if code == 0:
            if start is not None and matched:
                return buf[start:b0]          # 表条目：不含下一条的 0 行
            start = b0 if val == kind else None
            matched = False
            continue
        if start is None:
            continue
        if code == 2 and val == nb:
            matched = True
            if kind == b"BLOCK":
                # 块定义要一直取到 ENDBLK
                for c2, v2, _b2, e2 in _scan_tags(buf[b1:]):
                    if c2 == 0 and v2 == b"ENDBLK":
                        # ENDBLK 自己还有一行值，取到它的结束
                        tail = b1 + e2
                        eol = buf.find(b"\n", tail)
                        return buf[start:(eol + 1 if eol >= 0 else tail)]
                return None
    if start is not None and matched:
        return buf[start:]
    return None


def _translated_bounds(sub, dx: float, dy: float):
    """平移后的子图元包围盒。

    直接对 `SubGeom` 逐子图元求极值（`row_bounds` 已经在 `sub` 上，
    而这里的 `sub.off = [0, m]` 只有一行，所以 `row_bounds(0)` 够用）。
    """
    box = sub.row_bounds(0)
    if box is None:
        return (dx, dy, dx, dy)
    return (float(box[0]) + dx, float(box[1]) + dy,
            float(box[2]) + dx, float(box[3]) + dy)


def clone_sub(S, row: int, dx: float, dy: float):
    """把第 `row` 行的子图元整段克隆并平移，返回单行 `SubGeom`。"""
    from ..render.fast_sub import SubGeom, _N_F

    if S is None:
        return None
    a, b = S.spans(row)
    if b <= a:
        return None
    import numpy as _np

    lo, hi = int(S.p_off[a]), int(S.p_off[b])
    m = b - a
    off = _np.array([0, m], dtype=_np.int64)
    # p_off 是**全局**偏移，克隆后必须改成从 0 起算的本批偏移
    p_off = (S.p_off[a:b + 1] - lo).astype(_np.int64)
    txt = None
    if S.txt:
        txt = list(S.txt[a:b])
    return SubGeom(
        kind=S.kind[a:b].copy(),
        f=S.f[a:b].copy(),
        p_off=p_off,
        px=S.px[lo:hi].copy(),
        py=S.py[lo:hi].copy(),
        pb=S.pb[lo:hi].copy(),
        off=off,
        txt=txt,
    )
