"""快速包围盒计算（精度与 ezdxf 精确模式对齐，速度 ~38× 于 fast=True）。

═══════════════════════════════════════════════════════════════════
为什么必须自己算（tools/probe_bottleneck.py 实测）
═══════════════════════════════════════════════════════════════════
    ezdxf.bbox.extents([ent], fast=True)      61.0 µs/实体 → 200k = 12.2s ❌
    ezdxf.bbox.extents([ent])  (精确)           更慢
    本模块                                   1.73 µs/实体 → 200k = 0.35s ✅

只有少数复杂实体（HATCH / DIMENSION / INSERT / MULTILEADER）
回退到 ezdxf 的通用算法。

═══════════════════════════════════════════════════════════════════
几何约定（已用 ezdxf.path 展平结果逐一验证，见 tests/test_aabb.py）
═══════════════════════════════════════════════════════════════════
ARC
    包围盒 = 两个端点 + 落在弧内的 4 个象限点。**精确**。
    注意：ezdxf 的 fast bbox 在这里偏保守（30°–120° 给出 11.42 而非 10.0），
          本模块给出的是数学精确值。

LWPOLYLINE 凸度
    bulge b → 圆心角 θ = 4·atan(b)，半径 r = L(1+b²)/(4|b|)，
    弦中点沿**左法线**偏移 sign(b)·L(1-b²)/(4|b|) 即得圆心。
    常见错误是用矢高 s = |b|L/2 当偏移量（应为 r-s），会算出错误的圆。

ELLIPSE
    长半轴 a、短半轴 b = a·ratio、旋转 φ：
        半宽 = hypot(a·cosφ, b·sinφ)
        半高 = hypot(a·sinφ, b·cosφ)
    用 max(a,b) 当半径的圆包围盒会大出 √2 倍（45° 时），浪费裁剪预算。

TEXT / MTEXT
    字形度量依赖字体，无法精确估算。按实测最大比例取保守值：
        每字符宽 ≤ 1.05·h（中文全角约 1.05h，'A' 约 0.93h）
        纵向 insert.y-0.35h .. insert.y+1.2h
    有旋转时退化为以文字对角线为直径的圆。
"""

from __future__ import annotations

import math
import re

TAU = math.tau
#: 视为"平面实体"（无 3D 倾斜）的挤出方向
_DEFAULT_EXTRUSION = (0.0, 0.0, 1.0)


# ═══════════════════════════════════════════════════════════════════
# 基础：圆弧 / 凸度
# ═══════════════════════════════════════════════════════════════════

def arc_bbox(cx: float, cy: float, r: float,
             a0_deg: float, a1_deg: float) -> tuple[float, float, float, float]:
    """圆弧包围盒：端点 + 落在弧内的象限点（精确）。

    角度从 a0 逆时针扫到 a1（DXF 约定）。
    """
    a0 = math.radians(a0_deg)
    a1 = math.radians(a1_deg)
    span = (a1 - a0) % TAU
    if span < 1e-12:            # 起止重合 → 整圆
        span = TAU

    xs = [cx + r * math.cos(a0), cx + r * math.cos(a0 + span)]
    ys = [cy + r * math.sin(a0), cy + r * math.sin(a0 + span)]

    for k in range(4):
        d = (k * math.pi / 2 - a0) % TAU
        if d <= span:
            xs.append(cx + r * math.cos(k * math.pi / 2))
            ys.append(cy + r * math.sin(k * math.pi / 2))

    return (min(xs), min(ys), max(xs), max(ys))


def bulge_center(p0, p1, b: float):
    """凸度段 → (圆心x, 圆心y, 半径, 起始角, 跨度)。跨度带符号，正为逆时针。

    推导见模块头注释。b→0 时返回 None。
    """
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    chord = math.hypot(dx, dy)
    if chord < 1e-12 or abs(b) < 1e-12:
        return None

    ab = abs(b)
    r = chord * (1.0 + b * b) / (4.0 * ab)
    # 圆心到弦的有符号距离 = L(1-b²)/(4b)
    # b>0 → 正（圆心在弦左侧）；b<0 → 负。漏掉符号会让顺时针弧算错方向。
    offset = chord * (1.0 - b * b) / (4.0 * b)
    # 左法线
    nx, ny = -dy / chord, dx / chord
    cx = (p0[0] + p1[0]) * 0.5 + nx * offset
    cy = (p0[1] + p1[1]) * 0.5 + ny * offset

    a0 = math.atan2(p0[1] - cy, p0[0] - cx)
    a1 = math.atan2(p1[1] - cy, p1[0] - cx)
    # 逆时针取跨角（b>0 逆时针，b<0 顺时针）
    span = (a1 - a0) % TAU if b > 0 else -((a0 - a1) % TAU)
    if abs(span) < 1e-12:
        span = TAU if b > 0 else -TAU
    return (cx, cy, r, a0, span)


def bulge_bbox(p0, p1, b: float):
    """凸度段包围盒（端点 + 弧内象限点）。无法计算返回 None。"""
    got = bulge_center(p0, p1, b)
    if got is None:
        return None
    cx, cy, r, a0, span = got

    xs = [p0[0], p1[0]]
    ys = [p0[1], p1[1]]
    for k in range(4):
        qa = k * math.pi / 2
        d = (qa - a0) % TAU if span > 0 else (a0 - qa) % TAU
        if d <= abs(span):
            xs.append(cx + r * math.cos(qa))
            ys.append(cy + r * math.sin(qa))
    return (min(xs), min(ys), max(xs), max(ys))


def lwpolyline_bbox(points_xyb, closed: bool) -> tuple[float, float, float, float]:
    """多段线包围盒：顶点 + 每段凸度圆弧的极值。"""
    if not points_xyb:
        return (0.0, 0.0, 0.0, 0.0)

    xs = [float(p[0]) for p in points_xyb]
    ys = [float(p[1]) for p in points_xyb]

    n = len(points_xyb)
    seg_count = n if closed else n - 1
    for i in range(seg_count):
        b = float(points_xyb[i][2]) if len(points_xyb[i]) > 2 else 0.0
        if abs(b) < 1e-12:
            continue
        p0 = (points_xyb[i][0], points_xyb[i][1])
        q = points_xyb[(i + 1) % n]
        p1 = (q[0], q[1])
        seg = bulge_bbox(p0, p1, b)
        if seg is not None:
            xs.extend((seg[0], seg[2]))
            ys.extend((seg[1], seg[3]))

    return (min(xs), min(ys), max(xs), max(ys))


# ═══════════════════════════════════════════════════════════════════
# 椭圆
# ═══════════════════════════════════════════════════════════════════

def ellipse_bbox(cx: float, cy: float, major_axis, ratio: float,
                 start_param: float = 0.0,
                 end_param: float = TAU) -> tuple[float, float, float, float]:
    """椭圆（含椭圆弧）包围盒。

    精确做法：求 X(t)、Y(t) 在参数区间内的极值。
        X(t) = a·cos t·cosφ - b·sin t·sinφ
        Y(t) = a·cos t·sinφ + b·sin t·cosφ
    极值出现在端点或 dX/dt=0 / dY/dt=0 处。
    """
    a = math.hypot(major_axis[0], major_axis[1])
    if a < 1e-12:
        return (cx, cy, cx, cy)
    b = abs(a * ratio)
    phi = math.atan2(major_axis[1], major_axis[0])
    cos_p, sin_p = math.cos(phi), math.sin(phi)

    span = (end_param - start_param) % TAU
    if span < 1e-12:
        span = TAU

    def point(t: float) -> tuple[float, float]:
        ct, st = math.cos(t), math.sin(t)
        return (cx + a * ct * cos_p - b * st * sin_p,
                cy + a * ct * sin_p + b * st * cos_p)

    # 候选参数：端点 + 两类驻点
    ts = [start_param, start_param + span]
    # dX/dt = -a sin t cosφ - b cos t sinφ = 0 → tan t = -b sinφ / (a cosφ)
    tx = math.atan2(-b * sin_p, a * cos_p)
    # dY/dt = -a sin t sinφ + b cos t cosφ = 0 → tan t = b cosφ / (a sinφ)
    ty = math.atan2(b * cos_p, a * sin_p)
    for base in (tx, ty):
        for k in range(2):
            ts.append(base + k * math.pi)

    xs, ys = [], []
    for t in ts:
        if (t - start_param) % TAU <= span:
            px, py = point(t)
            xs.append(px)
            ys.append(py)
    if not xs:                                  # 数值退化兜底
        px, py = point(start_param)
        xs, ys = [px], [py]

    return (min(xs), min(ys), max(xs), max(ys))


# ═══════════════════════════════════════════════════════════════════
# 文字
# ═══════════════════════════════════════════════════════════════════

#: 逐字符宽度 / 字高（ASCII 32..126，实测自 ezdxf 默认字体，见 tests/_cal_text.py）。
#: 注意空格不是 0 而是 0.388——单独量一个空格会得到 0（包围盒被裁掉），
#: 但出现在句中时确实占 0.388h。
_WIDTH_TABLE = (
    0.388, 0.388, 0.496, 0.777, 0.777, 1.242, 0.932, 0.267,   #   !"#$%&'
    0.465, 0.465, 0.544, 0.816, 0.388, 0.465, 0.388, 0.388,   # ()*+,-./
    0.777, 0.777, 0.777, 0.777, 0.777, 0.777, 0.777, 0.777,   # 01234567
    0.777, 0.777, 0.388, 0.388, 0.816, 0.816, 0.816, 0.777,   # 89:;<=>?
    1.418, 0.932, 0.932, 1.009, 1.009, 0.932, 0.853, 1.087,   # @ABCDEFG
    1.009, 0.388, 0.698, 0.932, 0.777, 1.164, 1.009, 1.087,   # HIJKLMNO
    0.932, 1.087, 1.009, 0.932, 0.853, 1.009, 0.932, 1.319,   # PQRSTUVW
    0.932, 0.932, 0.853, 0.388, 0.388, 0.388, 0.816, 0.777,   # XYZ[\]^_
    0.465, 0.777, 0.777, 0.698, 0.777, 0.777, 0.388, 0.777,   # `abcdefg
    0.777, 0.310, 0.310, 0.698, 0.310, 1.164, 0.777, 0.777,   # hijklmno
    0.777, 0.777, 0.465, 0.698, 0.388, 0.777, 0.698, 1.009,   # pqrstuvw
    0.698, 0.698, 0.698, 0.467, 0.363, 0.467, 0.816,          # xyz{|}~
)
#: 非 ASCII（CJK 全角 1.048、制表符 0.99…）按 1.10 保守处理
_DEFAULT_CHAR_W = 1.10

#: 基线以下 / 以上（相对字高），多行行距
_DESCENT = 0.278
_ASCENT = 1.000
_LINE_PITCH = 1.670                    # 多行行距（相对字高）
_MTEXT_BOX = 1.278                     # MTEXT 单行总高（相对字高）


#: MTEXT 内联格式码：\fArial|b1|i0;  \H2.5x;  \C1;  \P(换行)  以及排版开关
_MT_FMT_RE = re.compile(
    r"\\[fFhHwWqQtTaAcCpP][^;\\]*;?"   # 带参数的格式码
    r"|\\[LlOoKkNn]"                   # 无参数的格式码
    r"|[{}]"                           # 分组标记
)


#: TEXT / MTEXT 的 ``%%`` 控制码。
#: 两个通道都要展开它：标注的尺寸文字就是 ``%%c400``（直径）这类写法，
#: 而且同一段文字在 TEXT 与 MTEXT 里都可能出现——只在一个通道展开，
#: 症状是「直径符号时有时无」，取决于 ezdxf 给标注选了哪种文字实体。
#: 键一律小写：DXF 里 ``%%C`` 与 ``%%c`` 等价。
_PCT_CODES = {
    "%%d": "\u00b0",   # 度
    "%%c": "\u00d8",   # 直径
    "%%p": "\u00b1",   # 正负
    "%%%": "%",         # 百分号
}


def expand_pct(s: str) -> str:
    """展开 ``%%d`` / ``%%c`` / ``%%p`` / ``%%%`` 控制码（大小写不敏感）。

    ═══ 为什么必须自己展开 ═══
    每修一次「直径符号没显示」都要重新发现一遍：ezdxf 生成的标注文字
    **不是**常规 TEXT，而是 MTEXT，内容里直接写着 ``%%c400``。
    AutoCAD 在显示 MTEXT 时同样展开 ``%%``，但 ezdxf 的
    ``plain_mtext()`` 只管格式码（``\\f`` / ``\\H`` / ``{}``），
    不管 ``%%``——所以 ``%%c400`` 会原样画成 "%%c400"，
    或者被当成格式码吃掉一部分变成 "4?400"。

    ═══ 为什么放在 kernel ═══
    包围盒与字形必须用**同一份**解析结果。若渲染层展开而包围盒不展开，
    ``%%c400`` 按 7 个字符算宽度、实际只画 4 个字形，点选框会比字宽
    出一大截。
    """
    if "%%" not in s:
        return s
    low = s.lower()
    if not any(k in low for k in _PCT_CODES):
        return s
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "%" and i + 2 < n and s[i + 1] == "%":
            tri = s[i:i + 3].lower()
            rep = _PCT_CODES.get(tri)
            if rep is not None:
                out.append(rep)
                i += 3
                continue
        out.append(s[i])
        i += 1
    return "".join(out)


def plain_mtext(raw: str) -> str:
    """MTEXT 原始内容 → 纯文本（去格式码、\\P 转换行）。

    **三处必须共用这一份**：快速读路径算包围盒、慢路径算包围盒、
    渲染层出字形。各写一份的症状是「MTEXT 的框比字宽一截」——
    框按 `{\\fArial|b1;BOLD}` 的全部 19 个字符算，字只有 `BOLD` 4 个，
    于是点选框比可见字形宽出三四倍，看起来像包围盒算错了。

    放在 kernel 而不是 render：kernel 不能依赖 Qt（基准脚本、IO 线程
    都要用它），而 render 可以依赖 kernel。
    """
    if not raw:
        return ""
    s = raw.replace("\\P", "\n").replace("\\~", " ")
    s = _MT_FMT_RE.sub("", s)
    s = s.replace("\\\\", "\\")
    # %% 控制码放在最后展开：格式码里可能出现 %%（如 ``\\H0.8x;`` 以外的
    # 宽度因子写法），先剥格式码再展开可以避免误伤。
    return expand_pct(s)


def text_width(text: str, height: float) -> float:
    """估算文字宽度（相对字高的逐字符求和）。

    宽度表是三位小数，向下舍入会让总宽略小于真实值（'iii' 实测差 0.01），
    因此统一加 0.5% 安全余量。
    """
    total = 0.0
    for ch in text:
        code = ord(ch)
        if 32 <= code <= 126:
            total += _WIDTH_TABLE[code - 32]
        elif ch == "\t":
            total += 2.5
        else:
            total += _DEFAULT_CHAR_W
    return total * height * 1.005


def text_offsets(text: str, height: float,
                 halign: int = 0, valign: int = 0):
    """TEXT 相对 insert 的 (基线起点 dx, dy) 与 (盒左下 y0, 宽 w)。

    **渲染与包围盒共用这一份**：字形画在 `(insert + (dx, dy))` 的基线上，
    包围盒用 `(x0, y0, x0 + w, y1)`。两处若各写一份，改动必然分叉，
    症状是「点选文字框偏了一截」——不看到实物很难发现。

    对齐语义（实测，见 tests/_probe_text2.py）：
        halign  0=左(baseline左)  1=中  2=右  4=正中
        valign  0=基线  1=底  2=中  3=顶
    """
    h = abs(height) if height else 2.5
    w = text_width(text, h)
    span = _ASCENT + _DESCENT

    if halign in (1, 4):                       # 居中
        dx = -w * 0.5
    elif halign == 2:                          # 右对齐
        dx = -w
    else:                                      # 左对齐（3/5 用左对齐兜底）
        dx = 0.0

    if halign == 4:                            # 正中：垂直也居中
        y0 = -_MTEXT_BOX * 0.5 * h
    elif valign == 1:                          # 底
        y0 = 0.0
    elif valign == 2:                          # 中
        y0 = -span * 0.5 * h
    elif valign == 3:                          # 顶
        y0 = -span * h
    else:                                      # 基线
        y0 = -_DESCENT * h

    # 基线在盒底之上 **_DESCENT** 处，不是 _ASCENT：
    # 盒高固定为 (_ASCENT + _DESCENT)·h —— 底边是降部线、顶边是大写字母顶。
    # 所以「盒底→基线」是降部 _DESCENT·h，「基线→盒顶」才是大写高 _ASCENT·h。
    # 写成 _ASCENT 会让**每一条**文字都上抬 (1-_DESCENT)·h = 0.722h：
    # va=0 时基线跑到 insert 上方，va=3（顶对齐）时字形整条冲出盒顶，
    # 症状是「顶对齐的文字不见了、其余文字比框高一截」。
    return dx, y0 + _DESCENT * h, y0, w


def _rotate_pt(px, py, cx, cy, rotation_deg):
    """把点 (px, py) 绕 (cx, cy) 旋转。"""
    if abs(rotation_deg) < 1e-9:
        return px, py
    rad = math.radians(rotation_deg)
    cos_r, sin_r = math.cos(rad), math.sin(rad)
    dx, dy = px - cx, py - cy
    return cx + dx * cos_r - dy * sin_r, cy + dx * sin_r + dy * cos_r


def text_anchor(text: str, insert, height: float,
                rotation_deg: float = 0.0,
                halign: int = 0, valign: int = 0) -> tuple[float, float]:
    """TEXT 的**基线起点**（已旋转，世界坐标）。

    渲染直接在这一点落笔并按 `rotation_deg` 旋转；偏移向量随文字一起
    转，所以旋转中心必须是 insert 而不是基线起点。
    """
    dx, dy, _y0, _w = text_offsets(text, height, halign, valign)
    x, y = float(insert[0]), float(insert[1])
    return _rotate_pt(x + dx, y + dy, x, y, rotation_deg)


def text_bbox(text: str, insert, height: float,
              rotation_deg: float = 0.0,
              halign: int = 0, valign: int = 0) -> tuple[float, float, float, float]:
    """TEXT 保守包围盒。insert 指的是对齐点，因此盒相对 insert 有偏移。"""
    h = abs(height) if height else 2.5
    dx, _dy, y0, w = text_offsets(text, h, halign, valign)
    x, y = float(insert[0]), float(insert[1])
    x0 = x + dx
    y0 = y + y0
    if halign == 4:
        y1 = y0 + _MTEXT_BOX * h
    else:
        y1 = y0 + (_ASCENT + _DESCENT) * h
    return _rotate_box(x0, y0, x0 + w, y1, x, y, rotation_deg)


def wrap_mtext(plain: str, height: float, width_limit: float = 0.0,
               max_chars: int = 4096) -> list[str]:
    """MTEXT 按参考矩形宽度折行（**盒与渲染必须共用这一份**）。

    ═══ 为什么折行要下沉到 kernel ═══
    早先渲染层自己按「40 个字符」硬折行，而 kernel 的 `mtext_bbox`
    根本不折行：一条 67 字符的 MTEXT 在画面上是两行、包围盒却按一行
    算，点选框只有字形的一半高。两边各写一份折行，迟早分叉。

    ═══ 宽度是估算，不是真实字体度量 ═══
    `width_limit`（组码 41）是**参考矩形宽度**，AutoCAD 按真实字体
    度量折行。我们只有 `text_width` 的字符宽度表，所以折行点会与
    AutoCAD 差一两个字。这可以接受：它只影响「哪一行断」，不影响
    「文字画得对不对」。宽度给 0（MTEXT 未设宽度）时**不折行**，
    仅按 ``\\P`` 分段——那是 AutoCAD 的行为。
    """
    if not plain:
        return [""]
    if len(plain) > max_chars:
        plain = plain[:max_chars]
    lim = float(width_limit) if width_limit and width_limit > 0 else 0.0
    out: list[str] = []
    for para in plain.split("\n"):
        if not lim:
            out.append(para)
            continue
        cur = ""
        for ch in para:
            if cur and text_width(cur + ch, height) > lim:
                # ASCII 单词整体下移：在最后 50% 之后找空格断开，
                # 免得把 "concrete" 切成 "concre" / "te"。
                # 阈值取 30% 而不是 50%：50% 时 "wrap sever|al"
                # 这种中段硬切仍会发生（空格在最宽点的 40% 处），
                # 实测英文单词被切碎，看起来像乱码。只有「空格在
                # 极前段」才退回硬切，否则会得到一行只有一个词、
                # 右边大片空白。
                sp = cur.rfind(" ")
                if sp > 0 and sp >= len(cur) * 0.3 and ch != " ":
                    out.append(cur[:sp])
                    cur = cur[sp + 1:] + ch
                else:
                    out.append(cur)
                    cur = ch
            else:
                cur += ch
        out.append(cur)
    return out or [""]


def mtext_bbox(plain: str, insert, height: float,
               rotation_deg: float = 0.0, attachment: int = 1,
               width_limit: float = 0.0) -> tuple[float, float, float, float]:
    """MTEXT 保守包围盒。

    附着点 1..9 为 3×3 网格（左上 / 中上 / 右上 … 左下 / 中下 / 右下）。
    换行（\\P）按 _LINE_PITCH 累加高度。
    """
    h = abs(height) if height else 2.5
    # 统一在这里剥格式码：调用方一律传**原始**内容（列式字符串、
    # ezdxf `ent.text`、编辑表、渲染层），重复剥也是幂等的。
    # 不剥的症状：框按 `{\\fArial|b1;BOLD}` 全部 19 字符算，字只有
    # `BOLD` 4 个，点选框比可见字形宽出三四倍。
    plain = plain_mtext(plain)
    lines = wrap_mtext(plain, h, width_limit)
    n = max(len(lines), 1)

    w = max((text_width(ln, h) for ln in lines), default=0.0)
    if width_limit and width_limit > 0:
        w = min(w, float(width_limit))
    total_h = _MTEXT_BOX * h + (n - 1) * _LINE_PITCH * h

    x, y = float(insert[0]), float(insert[1])
    col = (attachment - 1) % 3          # 0=左 1=中 2=右
    row = (attachment - 1) // 3          # 0=上 1=中 2=下

    if col == 1:
        x0 = x - w * 0.5
    elif col == 2:
        x0 = x - w
    else:
        x0 = x

    if row == 0:
        y0 = y - total_h
    elif row == 1:
        y0 = y - total_h * 0.5
    else:
        y0 = y

    return _rotate_box(x0, y0, x0 + w, y0 + total_h, x, y, rotation_deg)


def mtext_anchor(plain: str, insert, height: float,
                 attachment: int = 1,
                 rotation_deg: float = 0.0,
                 width_limit: float = 0.0) -> tuple[float, float]:
    """MTEXT 的**首行基线起点**（已旋转，世界坐标）。

    与 `mtext_bbox` 共用同一套附着点几何：盒顶/中/底由 attachment 决定，
    首行基线在盒顶之下 `_ASCENT` 处。
    """
    h = abs(height) if height else 2.5
    # 统一在这里剥格式码：调用方一律传**原始**内容（列式字符串、
    # ezdxf `ent.text`、编辑表、渲染层），重复剥也是幂等的。
    # 不剥的症状：框按 `{\\fArial|b1;BOLD}` 全部 19 字符算，字只有
    # `BOLD` 4 个，点选框比可见字形宽出三四倍。
    plain = plain_mtext(plain)
    lines = wrap_mtext(plain, h, width_limit)
    n = max(len(lines), 1)
    w = max((text_width(ln, h) for ln in lines), default=0.0)
    total_h = _MTEXT_BOX * h + (n - 1) * _LINE_PITCH * h

    x, y = float(insert[0]), float(insert[1])
    col = (attachment - 1) % 3
    row = (attachment - 1) // 3

    if col == 1:
        x0 = x - w * 0.5
    elif col == 2:
        x0 = x - w
    else:
        x0 = x

    if row == 0:
        y0 = y - total_h
    elif row == 1:
        y0 = y - total_h * 0.5
    else:
        y0 = y

    # 首行基线在**首行盒顶**之下 _ASCENT 处。
    # y0 是整块（含所有行）底边，首行盒顶 = y0 + total_h。
    # 单行时 total_h = _MTEXT_BOX·h = (_ASCENT+_DESCENT)·h，退化为
    # y0 + _DESCENT·h，与 TEXT 的基线落点完全一致。
    # 写成 y0 + _ASCENT·h 会让基线高到首行盒顶附近，字形整条冲出盒外。
    bx, by = x0, y0 + total_h - _ASCENT * h
    return _rotate_pt(bx, by, x, y, rotation_deg)


def _rotate_box(x0: float, y0: float, x1: float, y1: float,
                px: float, py: float, rotation_deg: float):
    """把轴对齐盒绕 (px, py) 旋转，返回旋转后的轴对齐包围盒。

    必须旋转四个角再取极值：绕 insert 点旋转会使盒中心平移，
    用「以未旋转盒中心为圆心的外接圆」会漏掉真实范围（实测差 2.2 单位）。
    """
    if abs(rotation_deg) < 1e-9:
        return (x0, y0, x1, y1)

    rad = math.radians(rotation_deg)
    cos_r, sin_r = math.cos(rad), math.sin(rad)

    xs, ys = [], []
    for cx, cy in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        dx, dy = cx - px, cy - py
        xs.append(px + dx * cos_r - dy * sin_r)
        ys.append(py + dx * sin_r + dy * cos_r)
    return (min(xs), min(ys), max(xs), max(ys))



# ═══════════════════════════════════════════════════════════════════
# 主入口
# ═══════════════════════════════════════════════════════════════════

def fast_aabb(ent) -> tuple[float, float, float, float] | None:
    """快速计算实体包围盒。返回 None 表示需要回退到 ezdxf。"""
    t = ent.dxftype()

    try:
        if t == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            return (min(s[0], e[0]), min(s[1], e[1]),
                    max(s[0], e[0]), max(s[1], e[1]))

        if t == "CIRCLE":
            c, r = ent.dxf.center, ent.dxf.radius
            return (c[0] - r, c[1] - r, c[0] + r, c[1] + r)

        if t == "ARC":
            c, r = ent.dxf.center, ent.dxf.radius
            return arc_bbox(c[0], c[1], r, ent.dxf.start_angle, ent.dxf.end_angle)

        if t == "POINT":
            p = ent.dxf.location
            return (p[0], p[1], p[0], p[1])

        if t == "LWPOLYLINE":
            pts = ent.get_points("xyb")
            return lwpolyline_bbox(pts, bool(ent.closed))

        if t == "POLYLINE":
            return _polyline3d_bbox(ent)

        if t == "ELLIPSE":
            d = ent.dxf
            return ellipse_bbox(d.center[0], d.center[1], d.major_axis,
                                d.ratio, d.start_param, d.end_param)

        if t == "TEXT":
            d = ent.dxf
            return text_bbox(str(d.get("text", "")), d.insert,
                             float(d.get("height", 2.5)),
                             float(d.get("rotation", 0.0)),
                             int(d.get("halign", 0)),
                             int(d.get("valign", 0)))

        if t == "MTEXT":
            d = ent.dxf
            return mtext_bbox(ent.plain_text(), d.insert,
                              float(d.get("char_height", 2.5)),
                              float(d.get("rotation", 0.0)),
                              int(d.get("attachment_point", 1)),
                              float(d.get("width", 0.0)))

        if t == "ATTRIB":
            d = ent.dxf
            return text_bbox(str(d.get("text", "")), d.insert,
                             float(d.get("height", 2.5)),
                             float(d.get("rotation", 0.0)))

        if t in ("SOLID", "TRACE"):
            pts = [ent.dxf.vtx0, ent.dxf.vtx1, ent.dxf.vtx3, ent.dxf.vtx2]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            return (min(xs), min(ys), max(xs), max(ys))

        if t == "SPLINE":
            return _spline_bbox(ent)

        if t == "3DFACE":
            xs, ys = [], []
            for k in ("vtx0", "vtx1", "vtx2", "vtx3"):
                v = ent.dxf.get(k)
                if v is not None:
                    xs.append(v[0])
                    ys.append(v[1])
            if not xs:
                return None
            return (min(xs), min(ys), max(xs), max(ys))

        if t in ("XLINE", "RAY"):
            # 无限长：给一个很大的范围，防止被误剔除
            p, d = ent.dxf.start, ent.dxf.unitvector
            k = 1e9
            xs = (p[0], p[0] + d[0] * k)
            ys = (p[1], p[1] + d[1] * k)
            if t == "RAY":
                xs = (p[0], p[0] + d[0] * k)
                ys = (p[1], p[1] + d[1] * k)
            return (min(xs), min(ys), max(xs), max(ys))

    except Exception:
        return None

    return None      # HATCH / DIMENSION / INSERT / MULTILEADER 等走回退


def _polyline3d_bbox(ent) -> tuple[float, float, float, float] | None:
    """旧式 POLYLINE：顶点 + 凸度段。"""
    xs, ys = [], []
    verts = []
    try:
        for v in ent.vertices:
            loc = v.dxf.location
            verts.append((loc[0], loc[1], float(v.dxf.get("bulge", 0.0))))
            xs.append(loc[0])
            ys.append(loc[1])
    except Exception:
        return None
    if not xs:
        return None

    closed = bool(ent.is_closed)
    n = len(verts)
    seg_count = n if closed else n - 1
    for i in range(seg_count):
        b = verts[i][2]
        if abs(b) < 1e-12:
            continue
        p0 = (verts[i][0], verts[i][1])
        q = verts[(i + 1) % n]
        seg = bulge_bbox(p0, (q[0], q[1]), b)
        if seg is not None:
            xs.extend((seg[0], seg[2]))
            ys.extend((seg[1], seg[3]))
    return (min(xs), min(ys), max(xs), max(ys))


def _spline_bbox(ent) -> tuple[float, float, float, float] | None:
    """样条包围盒。

    - 有控制点：B 样条具备**凸包性质**，曲线严格位于控制多边形凸包内，
      因此控制点包围盒是精确上界，无需外扩（实测 0,0,10,7.5 ⊂ 0,0,10,10）。
    - 仅有拟合点：曲线必定经过拟合点，但点间可能溢出，外扩 3%。
    """
    xs, ys = [], []
    try:
        for p in ent.control_points:
            xs.append(p[0])
            ys.append(p[1])
    except Exception:
        pass

    if xs:
        return (min(xs), min(ys), max(xs), max(ys))

    try:
        for p in ent.fit_points:
            xs.append(p[0])
            ys.append(p[1])
    except Exception:
        pass
    if not xs:
        return None

    pad = max(max(xs) - min(xs), max(ys) - min(ys)) * 0.03
    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)


def aabb_with_fallback(ent) -> tuple[float, float, float, float] | None:
    """快速路径优先，复杂实体回退到 ezdxf。"""
    box = fast_aabb(ent)
    if box is not None:
        return box
    try:
        from ezdxf import bbox as ezbbox

        b = ezbbox.extents([ent], fast=True)
        if not b.has_data:
            return None
        mn, mx = b.extmin, b.extmax
        return (mn.x, mn.y, mx.x, mx.y)
    except Exception:
        return None
