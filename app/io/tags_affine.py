"""复合实体的旋转 / 缩放：把仿射变换写进标签里。

═══ 为什么必须**按类型**显式处理，不能按组码通用处理 ═══

同一个组码在不同类型里含义完全不同：

    41  INSERT 的 X 缩放 / HATCH 的图案缩放 / SPLINE 的节点矢量值
    43  HATCH 图案线基点 X / SPLINE 的 Z 缩放 / 线宽
    50  INSERT 的旋转角 / TEXT 的旋转角
    52  HATCH 的图案角度

早先的写法是「列出 `{41: k, 42: k, 43: k}` 全乘一遍」，结果给 SPLINE
做 2 倍缩放时把**节点矢量乘了 2** —— 节点矢量是无量纲参数，乘完曲线
形状完全崩掉（实测重开后点数从 53 变 77，`np.allclose` 直接广播错误）。
所以这里每个类型各写一段，只动该类型里确实是坐标 / 角度 / 缩放的码。

═══ 为什么必须支持「插入组码」 ═══

`INSERT` 若从未旋转过，源文件里根本没有 `50`；从未缩放过，也没有
`41/42/43`（缺省即 1）。只在「已存在的组码」上做增量，等于什么都没
改 —— 症状是「内存里块转过去了、磁盘上还留在原方向」，与 §M3d 那批
静默丢失同类。所以 INSERT 分支会在 `30` 之后补写缺失的 `41/42/43/50`。
"""

from __future__ import annotations

import math

from .fast_write import split_tags

#: 支持「绕点旋转」与「等比缩放」的类型。
AFFINE_ROTATABLE = frozenset(("INSERT", "HATCH", "SPLINE"))


def _fmt(v: float) -> bytes:
    return ("%.17g" % v).encode("ascii")


def _num(vline: bytes) -> float | None:
    try:
        return float(vline)
    except ValueError:
        return None


def _apply(tags, edits: dict[int, float],
           inserts: dict[int, list[tuple[int, float]]]) -> bytes:
    """按下标改写值行，并在指定位置插入新标签。

    `edits` 用**下标**而不是组码：HATCH 的边界点、LWPOLYLINE 的顶点都是
    重复组码，按组码整体替换会把所有点改成同一个坐标。

    `inserts[after_index]` 是「紧跟在第 after_index 个标签之后插入」的
    ``(组码, 值)`` 列表。
    """
    out: list[bytes] = []
    for i, (code, cline, vline) in enumerate(tags):
        v = edits.get(i)
        out.append(cline)
        out.append(_fmt(v) + b"\r\n" if v is not None else vline)
        for icode, ival in inserts.get(i, ()):
            out.append(b"%3d\r\n" % icode)
            out.append(_fmt(ival) + b"\r\n")
    return b"".join(out)


def _pairs(tags, xcode: int, ycode: int) -> list[tuple[int, int]]:
    """找出所有 (x 下标, y 下标) 相邻点对。"""
    out: list[tuple[int, int]] = []
    for i, (code, _c, _v) in enumerate(tags):
        if code != xcode:
            continue
        for j in range(i + 1, min(i + 3, len(tags))):
            if tags[j][0] == ycode:
                out.append((i, j))
                break
    return out


def _find(tags, code: int) -> list[int]:
    return [i for i, (c, _c, _v) in enumerate(tags) if c == code]


def _pt(tags, ix: int, iy: int, fn, edits: dict[int, float]) -> None:
    ax, ay = _num(tags[ix][2]), _num(tags[iy][2])
    if ax is None or ay is None:
        return
    edits[ix], edits[iy] = fn(ax, ay)


def _delta(tags, code: int, d: float, edits: dict[int, float]) -> None:
    for i in _find(tags, code):
        n = _num(tags[i][2])
        if n is not None:
            edits[i] = n + d


def _mul(tags, code: int, k: float, edits: dict[int, float]) -> None:
    for i in _find(tags, code):
        n = _num(tags[i][2])
        if n is not None:
            edits[i] = n * k


def _num_of(tags, code: int, default: float) -> float:
    for i in _find(tags, code):
        n = _num(tags[i][2])
        if n is not None:
            return n
    return default


# --------------------------------------------------------------- INSERT

def _insert_after_index(tags) -> int:
    """INSERT 的 30 之后是放 41/42/43/50 的位置（与 ezdxf 写出顺序一致）。"""
    for i in _find(tags, 30):
        return i
    for i in _find(tags, 20):
        return i
    return len(tags) - 1


def _xform_insert(tags, fn, linear, *, angle: float, k: float) -> bytes:
    edits: dict[int, float] = {}
    inserts: dict[int, list[tuple[int, float]]] = {}
    for ix, iy in _pairs(tags, 10, 20):
        _pt(tags, ix, iy, fn, edits)

    at = _insert_after_index(tags)
    add: list[tuple[int, float]] = []

    def bump(code: int, default: float, fn) -> None:
        """已有该组码就**改写**，没有才**插入**。

        ═══ 重复组码会让 ezdxf 静默取错值 ═══
        早先这里无条件 `add.append((41, ...))`：「插入」而不看是否已存在。
        对**已经缩放过**的 INSERT（源文件里本来就有 41/42）会写出两个
        41 —— ezdxf 读到第一个（旧值），AutoCAD 里显示的还是原大小，
        而 audit 不报错（重复组码在 DXF 里合法但语义未定义）。必须分开。
        """
        idxs = _find(tags, code)
        if not idxs:
            add.append((code, fn(default)))
            return
        for i in idxs:
            n = _num(tags[i][2])
            edits[i] = fn(default if n is None else n)

    if k != 1.0:
        # 41/42/43 缺省为 1（不写即不缩放）。
        bump(41, 1.0, lambda v: v * k)
        bump(42, 1.0, lambda v: v * k)
        if _find(tags, 43):
            bump(43, 1.0, lambda v: v * k)
    if angle != 0.0:
        # 50 缺省为 0（旋转角，逆时针为正）。
        bump(50, 0.0, lambda v: v + angle)
    if add:
        inserts[at] = add
    # 阵列间距 44/45（列/行间距）是长度，等比缩放时跟着走。
    if k != 1.0:
        _mul(tags, 44, k, edits)
        _mul(tags, 45, k, edits)
    return _apply(tags, edits, inserts)


# --------------------------------------------------------------- HATCH

def _xform_hatch(tags, fn, linear, *, angle: float, k: float) -> bytes:
    edits: dict[int, float] = {}
    # 第一条 10/20/30 是 **标高**（不是边界点），不能变换。
    pairs = _pairs(tags, 10, 20)
    for ix, iy in pairs[1:]:
        _pt(tags, ix, iy, fn, edits)

    if angle != 0.0:
        # 52 = 图案整体角度；53 = 单条图案线角度。两者都叠加。
        _delta(tags, 52, angle, edits)
        _delta(tags, 53, angle, edits)
    if k != 1.0:
        # 41 = 图案缩放。43/44 是图案线基点，45/46 是偏移向量，
        # 49 是虚线长度 —— 全部是「世界长度」，等比缩放时跟 k 走。
        _mul(tags, 41, k, edits)
        for code in (43, 44, 45, 46, 49):
            _mul(tags, code, k, edits)
    return _apply(tags, edits, {})


# --------------------------------------------------------------- SPLINE

def _xform_spline(tags, fn, linear, *, angle: float, k: float) -> bytes:
    edits: dict[int, float] = {}
    # 10/20 = 控制点，11/21 = 拟合点：都是世界坐标，按点变换。
    for xcode, ycode in ((10, 20), (11, 21)):
        for ix, iy in _pairs(tags, xcode, ycode):
            _pt(tags, ix, iy, fn, edits)
    # 12/22 = 起点切线，13/23 = 终点切线：是**向量**，只能按线性部分
    # 变换（旋转/缩放下有方向，平移下不变）。
    for xcode, ycode in ((12, 22), (13, 23)):
        for ix, iy in _pairs(tags, xcode, ycode):
            _pt(tags, ix, iy, linear, edits)
    # 节点矢量（40）、权重（41）、阶数（71）、各类计数（72/73/74）
    # 都是**无量纲**参数，绝不能动 —— 动了曲线形状就崩。
    return _apply(tags, edits, {})


_HANDLERS = {
    "INSERT": _xform_insert,
    "HATCH": _xform_hatch,
    "SPLINE": _xform_spline,
}


def supports(typ: str) -> bool:
    return str(typ).upper().strip("\0 ") in _HANDLERS


def transform_entity(block: bytes, typ: str, *, angle: float = 0.0,
                     factor: float = 1.0, cx: float = 0.0,
                     cy: float = 0.0) -> bytes:
    """绕 (cx, cy) 旋转 `angle` 度并等比缩放 `factor` 倍。

    顺序与 `modify._xform_point` 一致：先缩放、后旋转、最后平移中心补偿。
    """
    t = str(typ).upper().strip("\0 ")
    fn_xform = _HANDLERS.get(t)
    if fn_xform is None or (angle == 0.0 and factor == 1.0):
        return block
    tags = split_tags(block)
    th = math.radians(float(angle))
    c, s = math.cos(th), math.sin(th)
    k = float(factor)

    def fn(x, y):
        dx, dy = (x - cx) * k, (y - cy) * k
        return (cx + dx * c - dy * s, cy + dx * s + dy * c)

    def linear(x, y):
        return (x * k * c - y * k * s, x * k * s + y * k * c)

    return fn_xform(tags, fn, linear, angle=float(angle), k=k)

