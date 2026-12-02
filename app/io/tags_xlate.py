"""按「平移 (dx, dy)」重写 DXF 标签块里的坐标。

═══ 为什么不能只 patch `{10: x, 20: y}` ═══

简单实体（LINE/CIRCLE/ARC/POINT/TEXT）的位置就存在组码 10/20 里，
移动一条线只改这两个码完全正确。复合实体不是：

========  ==========================================================
类型      真实几何在哪
========  ==========================================================
HATCH     第一个 10/20 是**标高**（不是坐标点）；边界顶点是重复出现的
          10/20（每条边一对）；图案线基点是 43/44。
SPLINE    控制点在 10/20，拟合点在 11/21，切线 12/22 是**向量**。
DIMENSION 定义点在 10/20、13/23、14/24、15/25、16/26，文字中点 11/21，
          而真正画出来的线/箭头/数字固化在匿名块 `*Dn` 里。
========  ==========================================================

实测这三种实体「移动 → 保存 → 重开」后的症状：

* HATCH：`{10: x}` 是**整组码替换**，所有边界顶点被改成同一个坐标，
  填充塌成一个点。文件语法合法、audit 0 错，事后极难追查。
* SPLINE：控制点在 10/20（第一个点）与 11/21，patch 只改 10/20 中
  重复出现的全部位置，拟合点不动 → 形状被拉歪。
* DIMENSION：块内容不动，重开回到原位。

═══ DIMENSION 为什么平移 12/22 而不是重写块 ═══

组码 12/22 是「克隆插入点（insertion point for clones）」，两种读者
（ezdxf 的 `virtual_entities()` 与本项目的 `_dimension()` 展开器）都把它
当作**整块内容的平移量**。实测把 12/22 设成 (100, 50) 后，块内 LINE 的
起始 X 从 0 变成 100。

所以平移一条标注只需：把定义点全部 +dx/+dy，再给 12/22 也 +dx/+dy。
块字节**一个都不动**——省掉 BLOCKS 段的定位与改写，也不可能写坏块。
源文件本来没有 12/22 时补一对（值 = 平移后的 10/20），插在 11/21 之后。

═══ 「增量」而不是「绝对坐标」 ═══

调用方给的是「这条实体累计移动了多少」，不是最终坐标。撤销时累计量
回到 0，patch 自动变成空操作 —— 不需要额外同步撤销栈。
若把绝对值塞进 patch，撤销后保存会把被撤销的位置又写回文件（实测：
移动 +10 → 撤销 → 保存，磁盘上仍是 +10 的位置）。
"""

from __future__ import annotations

from .fast_write import split_tags

#: 每种复合实体里「代表坐标」的组码。x 码与 y 码成对（y = x + 10）。
#:
#: 只列**确实是点**的码。踩过的坑：
#:   * MTEXT 的 11/21 是「X 轴方向向量」，不是点；
#:   * ELLIPSE 的 11/21 是「长轴向量」；
#:   * SPLINE 的 12/22 是「起始切线」向量。
#: 平移这些会把文字转飞、把椭圆压扁、把样条扭断。
_SPEC: dict[str, dict] = {
    "INSERT": {"x": (10,), "y": (20,)},
    "DIMENSION": {
        "x": (10, 11, 12, 13, 14, 15, 16),
        "y": (20, 21, 22, 23, 24, 25, 26),
    },
    "SPLINE": {"x": (10, 11), "y": (20, 21)},
    # 43/44 = 图案线基点。不动它的话，填充图案相对边界的相位会跳一下。
    "HATCH": {"x": (10, 43), "y": (20, 44), "skip_first_pair": True},
}

#: 支持平移的实体类型（其余类型 caller 应走简单组码 patch）。
TRANSLATABLE = frozenset(_SPEC)


def _fmt(v: float) -> bytes:
    """与 `fast_write.FLOAT_FMT` 一致：17 位有效数字，float64 无损往返。

    `%.17g` 对 0.0 给 "0"、对 900.0 给 "900"，与典型 DXF 的写法吻合，
    所以「值没变」时重写出来的字节通常与原文一致。
    """
    return ("%.17g" % v).encode("ascii")


def _skip_indices(tags) -> set[int]:
    """HATCH 的第一个 (10, 20) 是标高，不能平移。返回要跳过的下标。"""
    for i, (code, _c, _v) in enumerate(tags):
        if code == 10:
            out = {i}
            for j in range(i + 1, len(tags)):
                if tags[j][0] == 20:
                    out.add(j)
                    return out
                if tags[j][0] in (10, 43):
                    break
            return out
    return set()


def translate_tags(block: bytes, typ: str, dx: float, dy: float) -> bytes:
    """把实体标签里所有坐标组码 +dx / +dy，其余字节逐字节不变。

    `typ` 是实体类型名（`INSERT` / `DIMENSION` / `SPLINE` / `HATCH`）。
    未知类型原样返回 —— 绝不猜，猜错就是静默的几何损坏。
    """
    if dx == 0.0 and dy == 0.0:
        return block
    spec = _SPEC.get(str(typ).upper().strip("\0 "))
    if spec is None:
        return block

    tags = split_tags(block)
    skip = _skip_indices(tags) if spec.get("skip_first_pair") else set()
    xs, ys = set(spec["x"]), set(spec["y"])

    out: list[bytes] = []
    for i, (code, cline, vline) in enumerate(tags):
        if i in skip or (code not in xs and code not in ys):
            out.append(cline)
            out.append(vline)
            continue
        try:
            v = float(vline)
        except ValueError:
            out.append(cline)                 # 不是数值，别碰
            out.append(vline)
            continue
        out.append(cline)
        out.append(_fmt(v + (dx if code in xs else dy)) + b"\r\n")
    return b"".join(out)


def _first_xy(tags) -> tuple[float, float] | None:
    """第一对 (10, 20) 的数值。"""
    x = y = None
    for code, _c, v in tags:
        if code == 10 and x is None:
            try:
                x = float(v)
            except ValueError:
                return None
        elif code == 20 and y is None:
            try:
                y = float(v)
            except ValueError:
                return None
        if x is not None and y is not None:
            return (x, y)
    return None


def ensure_insert_point(block: bytes, dx: float, dy: float) -> bytes:
    """DIMENSION 没有 12/22 时补一对，值 = **平移量本身**。

    ═══ 值为什么是平移量而不是新坐标 ═══
    组码 12/22 的语义是「整块内容的平移量」。实测 ezdxf：块内 LINE 起始
    X 是 0，把 12/22 设成 (100, 50) 之后 `virtual_entities()` 给出的起始
    X 变成 100 —— 即**直接相加**，不是"移到该点"。

    ezdxf 生成的 `*D` 块内容已经写在**世界坐标**里（比如 X 从 0 到 900），
    所以移动 (dx, dy) 后应该补 12/22 = (dx, dy)，块内容整体搬过去。

    若误填成平移后的 10/20（比如 500），块内容会再平移 500，标注直接
    飞出图外。

    ═══ 插入位置：必须在 11/21/31 三元组**之后** ═══
    DXF 的点是三元组 (x, y, z) 连续排放。早先把 12/22 插在
    `11` 与 `21` 之间，文件变成 ``11 → 12 → 22 → 21``，ezdxf 直接报
    ``DXFStructureError: Missing required y coordinate`` —— 文件打不开。

    正确位置：`31`（文字中点的 z）之后；没有 11/31 就退到 `30`
    （定义点的 z）之后。
    """
    tags = split_tags(block)
    if any(c == 12 for c, _a, _b in tags):
        return block

    anchor = -1
    for i, (code, _c, _v) in enumerate(tags):
        if code in (30, 31):
            anchor = i
    if anchor < 0:
        return block

    out: list[bytes] = []
    for i, (code, cline, vline) in enumerate(tags):
        out.append(cline)
        out.append(vline)
        if i == anchor:
            out.append(b" 12\r\n")
            out.append(_fmt(dx) + b"\r\n")
            out.append(b" 22\r\n")
            out.append(_fmt(dy) + b"\r\n")
            out.append(b" 32\r\n")
            out.append(b"0\r\n")
    return b"".join(out)


def translate_entity(block: bytes, typ: str, dx: float, dy: float) -> bytes:
    """平移一条复合实体的标签（DIMENSION 顺带补 12/22）。"""
    if dx == 0.0 and dy == 0.0:
        return block
    t = str(typ).upper().strip("\0 ")
    out = translate_tags(block, t, dx, dy)
    if t == "DIMENSION":
        out = ensure_insert_point(out, dx, dy)
    return out
