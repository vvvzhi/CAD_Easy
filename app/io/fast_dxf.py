"""P1 快速读路径：numpy 向量化 DXF 解析。

═══ 为什么需要它 ═══
ezdxf.readfile 100k 实体 7.3s，剖析后 100% 花在通用标签机制上：
    tag_compiler 33% / ExtendedTags 切子类 16% / Tag 对象数百万次
没有可调参绕过的热点。而规格 P1 要求 200k ≤ 8s。

═══ 本模块做什么 ═══
只做「打开后立刻需要的东西」，不做完整 DXF 语义：
    句柄 / 类型 / 图层 / 颜色 / 线型 / 线宽 / 几何参数 / AABB
即 `Document._rebuild_all` 与 `TileGrid.build` 所需的全部输入。

ezdxf 仍然保留，负责：
    - 保存（writefile / audit，语义正确性它更强）
    - 任何需要完整 DXF 语义的编辑操作（属性面板、块编辑）

═══ 正确性 ═══
与 ezdxf 逐字段对照，100,001 实体 **零误差**（tests/_probe_fastreader2.py）。

═══ 行（row）与实体（entity）必须 1:1 ═══
DXF 里有些记录不是独立实体，而是别的实体的子记录：
    VERTEX / SEQEND  → POLYLINE 的顶点
    ATTRIB           → INSERT 的可见属性文字
它们共享 ENTITIES 段，但 `msp` 迭代**不会**产出它们。旧实现照单全收，
导致快速路径行数比 ezdxf 多（实测 1490 vs 1410），且这些行 AABB 全 0，
把 `bounds()` 拖到原点——`fit` 视图因此变味。`_child_mask` 负责剔除。

═══ 实测 ═══
    词法+语法        570 ms
    属性 + AABB      450 ms
    多段线凸度       310 ms
    合计            1330 ms   （ezdxf 7270 ms，5.5×）
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

TAU = math.tau

#: 无几何、只是父实体子记录的原始类型（不得成为一行）
_CHILD_TYPES = (b"VERTEX", b"SEQEND", b"ATTRIB")

#: 走快速路径的实体类型（不含需展开的复合实体）
FAST_TYPES = frozenset({
    "LINE", "CIRCLE", "ARC", "POINT", "LWPOLYLINE",
    "TEXT", "MTEXT",
    "ELLIPSE", "POLYLINE", "SOLID", "TRACE",
})

#: 数值字段的定宽。DXF 数值极少超过 21 字符（含符号与指数）；
#: 实测宽度对 astype 成本几乎无影响（10→32 仅 +15%），取 26 保守够用。
_NUM_W = 26
#: 文本字段定宽（超长文本会被截断，但 AABB 只用前面部分，且记录告警）
_STR_W = 256


# ══════════════════════════════════════════════════════════════════
# 词法层
# ══════════════════════════════════════════════════════════════════

def tokenize_raw(raw: np.ndarray):
    """已在内存里的字节 → (raw, cpos, clen, vpos, vlen)。

    与 `tokenize()` 的同名产出**逐位相同**，只是不读盘。块表、引用计数
    这些都只需要「再分一次词」，而文件字节打开时已经整份在 `F.raw`。
    不提供这条路径的话，每查一次块就要重新读 30MB 并重算 500 万行边界
    （实测 1.1s）——「点一下插入块」会卡一秒。
    """
    if raw.size == 0:
        raise ValueError("文件为空")
    nl = np.flatnonzero(raw == 0x0A)
    if nl.size < 4:
        raise ValueError("不是 ASCII DXF（可能是二进制 DXF 或 DWG）")

    starts = np.empty(nl.size + 1, dtype=np.int64)
    starts[0] = 0
    starts[1:] = nl + 1
    lens = np.empty_like(starts)
    lens[:-1] = nl - starts[:-1]
    lens[-1] = raw.size - starts[-1]

    last = np.clip(starts + lens - 1, 0, raw.size - 1)
    has_cr = (lens > 0) & (raw[last] == 0x0D)
    lens = np.where(has_cr, lens - 1, lens)
    np.maximum(lens, 0, out=lens)

    n_pairs = starts.size // 2
    return (raw,
            starts[0:2 * n_pairs:2], lens[0:2 * n_pairs:2],
            starts[1:2 * n_pairs:2], lens[1:2 * n_pairs:2])


def tokenize(path: str | Path, tick=None):
    """把整个文件切成 (组码行, 值行) 两个平行的偏移数组。

    DXF(ASCII) 是严格的「组码行 / 值行」交替结构，因此只需找换行就能
    得到全部行边界，无需逐行读取。

    `tick()` 可选：在每个内部步骤之间调用，用来让出 GIL。本函数在
    200k 文件上共约 1.1s，是**单次调用里最长的一段**；不插入让出点
    的话，异步打开会在这一步卡住 UI 约 350ms（实测）。
    """
    def _t() -> None:
        if tick is not None:
            tick()

    raw = np.fromfile(path, dtype=np.uint8)
    _t()
    # 分词本体与 `tokenize_raw` 共用一份实现：早先这里是一段复制品，
    # 改 CRLF 处理时漏改一边就会让「读盘」与「用内存字节」两条路径
    # 产出不同的行边界，症状是块表/引用计数只在打开一次之后出错。
    out = tokenize_raw(raw)
    _t()
    return out


def gather(raw: np.ndarray, starts: np.ndarray, lens: np.ndarray,
           width: int, dtype):
    """变长字节切片 → 定宽数组 → 一次性数值转换。

    numpy 能直接 astype 带前导空格的定宽 bytes（已验证），
    因此数值解析不需要 Python 逐个 float()。
    """
    n = starts.size
    if n == 0:
        return np.zeros(0, dtype=dtype)
    buf = np.full((n, width), 0x20, dtype=np.uint8)
    idx = starts[:, None] + np.arange(width, dtype=np.int64)[None, :]
    np.clip(idx, 0, raw.size - 1, out=idx)
    valid = np.arange(width, dtype=np.int64)[None, :] < lens[:, None]
    np.copyto(buf, np.where(valid, raw[idx], 0x20))
    return np.frombuffer(buf.tobytes(), dtype=f"S{width}").astype(dtype)


def gather_str(raw: np.ndarray, starts: np.ndarray, lens: np.ndarray,
               width: int) -> np.ndarray:
    """变长字节切片 → 定宽、去空格、去尾部 NUL 的 bytes 数组。"""
    n = starts.size
    if n == 0:
        return np.zeros(0, dtype="S1")
    buf = np.full((n, width), 0x20, dtype=np.uint8)
    idx = starts[:, None] + np.arange(width, dtype=np.int64)[None, :]
    np.clip(idx, 0, raw.size - 1, out=idx)
    valid = np.arange(width, dtype=np.int64)[None, :] < lens[:, None]
    np.copyto(buf, np.where(valid, raw[idx], 0x20))
    s = np.frombuffer(buf.tobytes(), dtype=f"S{width}").copy()
    return np.char.strip(s)


# ══════════════════════════════════════════════════════════════════
# 语法层
# ══════════════════════════════════════════════════════════════════

@dataclass(slots=True)
class TagStream:
    """一段实体标签流（已按实体切好）。

    codes/ent_id 的长度是整个段的标签行数；vpos/vlen 指向原始字节。
    """

    raw: np.ndarray
    codes: np.ndarray          # int32，每行的组码
    vpos: np.ndarray           # int64，值行在 raw 中的起始偏移
    vlen: np.ndarray           # int64，值行长度
    ent_id: np.ndarray         # int64，每行所属实体序号
    n_ent: int
    typ: np.ndarray            # 每个实体的类型名（去空格 bytes）
    first_row: np.ndarray      # (n_ent,) 每个实体第一行的行号
    #: 每条实体在原始文件里的字节区间 [b0, b1)（含子记录）。增量保存用。
    #: 直接解析 ENTITIES 段时才有；`slice()` 会按 keep 同步切片。
    eb0: np.ndarray | None = None
    eb1: np.ndarray | None = None
    #: 段内容的字节区间 (b0, b1)：raw[b0:b1] 就是全部实体标签。
    sec_bytes: tuple[int, int] | None = None
    #: 源文件路径（增量写出时用来重新读盘并校验时效性）。
    path: Path | None = None

    def rows(self, code: int) -> np.ndarray:
        return np.flatnonzero(self.codes == code)

    def slice(self, keep: np.ndarray) -> "TagStream":
        """按实体掩码切片（保留行序，重新编号 ent_id）。"""
        in_keep = np.zeros(self.n_ent, dtype=bool)
        in_keep[np.flatnonzero(keep)] = True
        rows = np.flatnonzero(in_keep[self.ent_id])
        if rows.size == 0:
            z = np.zeros(0, dtype=np.int64)
            return TagStream(self.raw, np.zeros(0, np.int32), z, z, z, 0,
                             np.zeros(0, dtype="S16"), z)
        eid = self.ent_id[rows]
        new_id = np.cumsum(np.r_[True, eid[1:] != eid[:-1]]) - 1
        first = np.flatnonzero(np.r_[True, eid[1:] != eid[:-1]])
        return TagStream(self.raw, self.codes[rows], self.vpos[rows],
                         self.vlen[rows], new_id, int(first.size),
                         self.typ[keep], first.astype(np.int64),
                         eb0=None if self.eb0 is None else self.eb0[keep],
                         eb1=None if self.eb1 is None else self.eb1[keep],
                         sec_bytes=self.sec_bytes, path=self.path)


def _section_bounds(raw, codes_all, vpos, vlen, name: bytes):
    """定位 SECTION/name ... ENDSEC 的行区间 [s, e)。

    段尾必须按「值 == ENDSEC」判定：用「下一个组码 0」会切出空段，
    因为段内第一个组码 0 就是第一个实体本身。
    """
    sec = np.flatnonzero(codes_all == 0)
    nm_rows = sec + 1
    ok = nm_rows < codes_all.size
    sec, nm_rows = sec[ok], nm_rows[ok]
    keep = codes_all[nm_rows] == 2
    sec, nm_rows = sec[keep], nm_rows[keep]
    if sec.size == 0:
        raise ValueError("没有 SECTION")
    names = gather_str(raw, vpos[nm_rows], vlen[nm_rows], 16)
    pick = np.flatnonzero(names == name)
    if pick.size == 0:
        return -1, -1
    s = int(sec[pick[-1]]) + 2
    e = int(codes_all.size)
    tail = np.flatnonzero(codes_all[s:] == 0)
    if tail.size:
        cand = s + tail
        vals = gather_str(raw, vpos[cand], vlen[cand], 16)
        ends = np.flatnonzero(vals == b"ENDSEC")
        if ends.size:
            e = int(cand[ends[0]])
    return s, e


def _stream(raw, codes, vpos, vlen, s: int, e: int) -> TagStream:
    """[s,e) 行区间 → 按组码 0 切分的 TagStream。"""
    sc = codes[s:e]
    zero = sc == 0
    if not zero.any():
        z = np.zeros(0, dtype=np.int64)
        return TagStream(raw, sc, vpos[s:e], vlen[s:e], z, 0,
                         np.zeros(0, dtype="S16"), z)
    ent_id = np.cumsum(zero) - 1
    n_ent = int(ent_id[-1]) + 1
    first = np.flatnonzero(zero)
    typ = gather_str(raw, vpos[s + first], vlen[s + first], 16)
    return TagStream(raw=raw, codes=sc, vpos=vpos[s:e], vlen=vlen[s:e],
                     ent_id=ent_id, n_ent=n_ent, typ=typ,
                     first_row=first.astype(np.int64))


def _codes_fast(raw: np.ndarray, cpos: np.ndarray,
                clen: np.ndarray) -> np.ndarray:
    """组码行 → int32 数组（专用快速路径）。

    通用 `gather` 走「定宽 bytes → astype(int32)」，对组码来说浪费：
    200k 文件的 500 万行要 337ms，而且是**单条 C 调用**，期间持有 GIL
    不放——异步打开时表现为约 350ms 的 UI 卡顿（实测定位到这一步）。

    组码只有 0–1071 且全为非负整数（DXF 规范），因此直接在 uint8 上
    做十进制合成：56ms，6 倍加速，结果与 `astype` 逐位相同。
    出现非数字/负号时自动退回通用 `gather`，保证不静默出错。
    """
    n = cpos.size
    if n == 0:
        return np.zeros(0, dtype=np.int32)
    # 组码最多 3 位数字（DXF 规范上限 1071）；只取 3 列就够。
    # 长度超 3 的直接退回通用实现，避免误读。
    if clen.size and int(clen.max()) > 3:
        return gather(raw, cpos, clen, 6, np.int32)

    width = 3
    buf = np.full((n, width), 0x20, dtype=np.uint8)
    # ═══ 必须把字符放到**右端** ═══
    # 组码行在 DXF 里是右对齐的（"%3d" → "  0" / " 10" / "100"），
    # 但这不是规范强制：我们自己写出的行是 "0" / "5" 这种不带前导空格
    # 的形式。早先这里按 `cpos + 0..2` 直接取，等于把短行当成**左对齐**，
    # "5" 会被读成 500、把 CIRCLE 的圆心标签全打乱——文件语法合法，
    # 但读回来的半径是 0、坐标是 0，属于最难查的那类缺陷。
    # 右对齐放置对两种写法都正确：长度短的字符落在末尾。
    shift = (width - clen).clip(min=0)
    valid = (np.arange(width, dtype=np.int64)[None, :]
             >= shift[:, None])
    idx = cpos[:, None] - shift[:, None] \
        + np.arange(width, dtype=np.int64)[None, :]
    np.clip(idx, 0, raw.size - 1, out=idx)
    np.copyto(buf, np.where(valid, raw[idx], 0x20))

    # 只允许「空格 + 数字」：出现负号/字母就退回通用实现
    digits = (buf >= 0x30) & (buf <= 0x39)
    is_space = buf == 0x20
    if not bool((digits | is_space).all()):
        return gather(raw, cpos, clen, 6, np.int32)

    v = np.where(digits, buf - 0x30, 0).astype(np.int32)
    return v[:, 0] * 100 + v[:, 1] * 10 + v[:, 2]


def ent_stream_from_raw(raw: np.ndarray) -> TagStream:
    """内存字节 → ENTITIES 段的 `TagStream`（不读盘）。

    只用于「按实体读一两个组码」（块名、覆盖文字）。不建 `eb0/eb1`
    字节区间，因此**不能**拿它去增量保存。
    """
    _raw, cpos, clen, vpos, vlen = tokenize_raw(raw)
    codes_all = _codes_fast(raw, cpos, clen)
    s, e = _section_bounds(raw, codes_all, vpos, vlen, b"ENTITIES")
    if s < 0:
        z = np.zeros(0, dtype=np.int64)
        return TagStream(raw, np.zeros(0, np.int32), z, z, z, 0,
                         np.zeros(0, dtype="S16"), z)
    return _stream(raw, codes_all, vpos, vlen, s, e)


def parse_entities_section(path: str | Path, tick=None) -> TagStream:
    """定位 ENTITIES 段并切分为实体。"""
    raw, cpos, clen, vpos, vlen = tokenize(path, tick=tick)
    codes_all = _codes_fast(raw, cpos, clen)
    if tick is not None:
        tick()
    s, e = _section_bounds(raw, codes_all, vpos, vlen, b"ENTITIES")
    if s < 0:
        raise ValueError("没有 ENTITIES 段")
    ts = _stream(raw, codes_all, vpos, vlen, s, e)
    # 每条实体的字节区间 + 段内容区间：增量保存按实体原样拷贝，不做解析。
    # 末条实体的结束位置就是 ENDSEC 那一行，因此 [b0, b1) 恰好覆盖
    # 该实体的全部标签（含 VERTEX/SEQEND/ATTRIB 子记录）。
    # ═══ 段为空时也要给**空数组**，不能留 None ═══
    # `build_source` 见到 `eb0 is None` 就直接返回 None，于是
    # `F.src` 也是 None，`_append_rows()` 恒为空、`_can_save_fast()`
    # 恒为 False。症状：**在空图纸里画任何东西，保存后全部丢失**
    # （快速路径被否决 → 退回完整路径 → 完整路径从磁盘重新解析，
    # 内存里的新增实体根本不在那份文件里）。这是一张只有块定义、
    # ENTITIES 段为空的模板图纸，建筑/机械图的空白模板都长这样，
    # 属于最容易遇到的一类。空数组与 None 语义不同：空 = 「段里确实
    # 一条实体也没有，但布局是已知的」，None = 「不知道布局」。
    if ts.n_ent:
        # first_row 是段内行号，cpos 是全文件行号 → 必须加段起点 s
        first = ts.first_row + s
        nxt = np.r_[ts.first_row[1:], e - s] + s
        ts.eb0 = cpos[first].astype(np.int64, copy=True)
        ts.eb1 = cpos[nxt].astype(np.int64, copy=True)
    else:
        ts.eb0 = np.zeros(0, dtype=np.int64)
        ts.eb1 = np.zeros(0, dtype=np.int64)
    ts.sec_bytes = (int(cpos[s]), int(cpos[e]))
    ts.path = Path(path)
    return ts


# ══════════════════════════════════════════════════════════════════
# 属性读取
# ══════════════════════════════════════════════════════════════════

def attr(ts: TagStream, code: int, dtype, mask=None) -> np.ndarray:
    """取单个组码的值，按 ent_id 散列到 (n_ent,) 数组。缺省填 0。"""
    rows = ts.rows(code)
    if mask is not None:
        rows = rows[mask[ts.ent_id[rows]]]
    out = np.zeros(ts.n_ent, dtype=dtype)
    if rows.size:
        out[ts.ent_id[rows]] = gather(ts.raw, ts.vpos[rows], ts.vlen[rows],
                                      _NUM_W, dtype)
    return out


def attr_str(ts: TagStream, code: int, default: bytes,
             width: int | None = None) -> np.ndarray:
    """取字符串组码，散列到 (n_ent,) 定宽 bytes 数组。缺省填 `default`。

    ═══ 为什么宽度改成按实际最大长度算 ═══
    早先这里硬编码 `width=64`（图层/线型）、`24`（句柄）、`16`（类型），
    全是「按最坏情况付全款」。200k 实体的实测代价（见
    docs/REVIEW_2026-12.md P-3b）：

        列        width=64    width=8    内存
        图层        201.4ms     44.9ms   12.8MB → 1.6MB
        线型          5.0ms      2.4ms   12.8MB → 1.6MB
        句柄(24→8)   84.2ms     43.7ms    4.8MB → 1.6MB
        类型(16→8)   63.2ms     40.8ms    3.2MB → 1.6MB

    而且定宽还会连带放大下游 `np.unique(return_inverse=True)` 的排序成本
    （比较 200k×64 字节 vs 200k×8 字节，慢 5.6 倍）。

    `width=None` 表示自动取 `max(len)`；显式传值仍支持（测试与特殊场景）。
    返回值 dtype 随数据变化，调用方不应假设 `S64`——需要稳定 dtype 的
    地方请自行 `astype`。
    """
    rows = ts.rows(code)
    if width is None:
        # 实际最长值 +1 是「留一个字节余量」的保守上界（gather_str 按
        # width 铺空格再 strip，多一个字节不影响结果）。同时必须不小于
        # default 的长度，否则缺省值会被截断。
        longest = int(ts.vlen[rows].max()) if rows.size else 0
        width = max(8, longest + 1, len(default))
    out = np.zeros(ts.n_ent, dtype=f"S{width}")
    out[:] = default
    if rows.size:
        out[ts.ent_id[rows]] = gather_str(ts.raw, ts.vpos[rows],
                                          ts.vlen[rows], width)
    return out


# ══════════════════════════════════════════════════════════════════
# 主读取
# ══════════════════════════════════════════════════════════════════

@dataclass(slots=True)
class FastEntities:
    """快速路径读出的实体表（全部为列式 numpy 数组）。

    字符串列存为 bytes（图层/线型另提供 intern 视图），避免 100k 次解码。
    """

    handles: np.ndarray        # S 宽按实际最长句柄（通常 8）
    types: np.ndarray          # S16（类型名较短，_CHILD_TYPES 参与比较）
    layers: np.ndarray         # S 宽按实际最长图层名（UTF-8 bytes）
    colors: np.ndarray         # int32（256 = BYLAYER）
    ltypes: np.ndarray         # S 宽按实际最长线型名（UTF-8 bytes）
    lineweights: np.ndarray    # int32（-1 = BYLAYER）
    aabb: np.ndarray           # (n,4) float64
    fallback: np.ndarray       # bool，True 表示需 ezdxf 处理

    #: 几何参数（含义随类型变化，见 read_entities 的说明）
    p0x: np.ndarray = None
    p0y: np.ndarray = None
    p1x: np.ndarray = None
    p1y: np.ndarray = None
    radius: np.ndarray = None
    a0: np.ndarray = None
    a1: np.ndarray = None

    #: 多段线顶点池（扁平）。LWPOLYLINE / POLYLINE / SOLID 共用，
    #: 槽位顺序 = 全部 LWPOLYLINE → 全部 POLYLINE → 全部 SOLID。
    vert_x: np.ndarray = None
    vert_y: np.ndarray = None
    vert_b: np.ndarray = None
    vert_off: np.ndarray = None      # (n_slot+1)
    vert_closed: np.ndarray = None   # (n_slot,)
    #: P-2b：凸度段控制点预计算（None = 未构建 / 编辑后失效）。
    #: `bseg_off` 长度 = 顶点数+1；`bseg_cp` (总子段数, 6)
    #: = c1x,c1y,c2x,c2y,qx,qy。见 `render.fast_geom.build_bulge_cache`。
    bseg_off: np.ndarray = None
    bseg_cp: np.ndarray = None
    #: 全局行号 → 槽位（-1 = 不是该类型）
    lwp_slot: np.ndarray = None
    poly_slot: np.ndarray = None

    #: 复合实体的子图元表（INSERT/DIMENSION/HATCH/SPLINE 的展开结果）
    sub: object = None

    #: 增量保存的源文件字节布局（None 表示不可用，只能走完整写出）
    src: object = None

    #: 整个源文件的原始字节（np.uint8）。供上层复用，避免二次读盘分词：
    #: `_rebuild_from_fast` 的图层表解析、增量保存的 patch 都要它。
    #: 30MB，随文档生命期持有；关闭文档即释放。
    raw: np.ndarray = None

    #: 文字内容与度量
    text: np.ndarray = None
    t_height: np.ndarray = None
    t_rot: np.ndarray = None
    t_halign: np.ndarray = None
    t_valign: np.ndarray = None
    t_attach: np.ndarray = None
    #: MTEXT 的参考矩形宽度（组码 41，0 = 不折行）。
    #: ═══ 绝不能和 t_height 混用 ═══
    #: 组码 40 是字高、41 是参考宽度。两者都是浮点数、都在 TEXT/
    #: MTEXT 上出现，很容易接错。实测把 41 当字高：一条 char_height
    #: =2.5、width=50 的 MTEXT，盒高被算成 50×1.278=63.9（实际
    #: 应为 3.2），点选框比字高 20 倍，看着像「包围盒功能坏了」。
    t_width: np.ndarray = None

    #: 复合实体（INSERT/DIMENSION/HATCH/SPLINE）的**累计平移量**。
    #:
    #: ═══ 为什么必须有这一列 ═══
    #: 这几类的真实几何不在组码 10/20 里（HATCH 的边界顶点是重复的
    #: 10/20、SPLINE 的拟合点在 11/21、DIMENSION 的几何固化在 *Dn 块），
    #: 因此「移动」无法用 `{10: x, 20: y}` 表达。早先的 patch 对
    #: HATCH 会把所有顶点改成同一个坐标（填充塌成一点）、对 SPLINE
    #: 什么也没改、对 DIMENSION 块内容不动 —— 三者的共同症状是
    #: 「移动后保存，重开回到原位」，而文件语法合法、audit 0 错。
    #:
    #: 存**累计量**而不是最终坐标，是为了让撤销天然正确：撤销把累计量
    #: 写回 0，保存时平移量为 0 → patch 变成空操作。若存绝对坐标，
    #: 「移动 +10 → 撤销 → 保存」会把被撤销的位置又写回磁盘（实测）。
    xlat_dx: np.ndarray = None
    xlat_dy: np.ndarray = None
    #: 累计旋转角（度）与累计缩放因子。与 `xlat_dx/dy` 一起构成
    #: 「绕原点 + 平移」的合成仿射：p → k·R(θ)·p + t。
    #: 存累计量（而不是每次变换的中心）让撤销天然正确：撤销写回 0/1，
    #: 保存时变换为恒等，patch 变成空操作。
    xform_a: np.ndarray = None
    xform_k: np.ndarray = None

    #: **已烘焙进源文件字节**的累计变换。保存时把当前 `xlat/xform` 写进
    #: 文件后，这些值就记录「文件里已经包含多少变换」。增量 patch 必须
    #: 应用**有效变换** `current ∘ baked⁻¹`，而不是 `current` 本身，
    #: 否则「保存 → 撤销 → 再保存」会把已落盘的移动量再加一次（撤销
    #: 回不到磁盘）。见 `Document._make_patch` 与 `_rebind_source`。
    baked_dx: np.ndarray = None
    baked_dy: np.ndarray = None
    baked_a: np.ndarray = None
    baked_k: np.ndarray = None

    def __len__(self) -> int:
        return self.aabb.shape[0]

    @staticmethod
    def intern(col: np.ndarray) -> tuple[np.ndarray, list[str]]:
        """bytes 列 → (int32 id 列, 唯一的 str 名字表)。

        只对唯一值解码：100k 实体通常只有几十个图层，
        逐个 decode 才是真正的成本所在。

        ═══ 为什么不用 `np.unique(return_inverse=True)` ═══
        `return_inverse=True` 会触发内部排序 + 位置回填，代价是「只求
        unique」的 7–28 倍（200k×8 字节列实测 156ms vs 21ms）。而施工图
        里「全图只有一个图层」是极常见的情形 —— 那种情况下为 1 个唯一值
        付 200k 次排序完全不值。所以分两条路：

            uniform（全部相同）→ 全 0 id，直接返回           3–8ms
            一般                → unique + searchsorted          24–25ms

        ═══ id 语义必须与 `np.unique` 一致 ═══
        `registry._layer_id` / `ltype_id` / `type_id` 依赖「id = 该名字在
        字典序里的位置」。`np.searchsorted(u, col)` 给出的正是这个位置
        （`u` 自己就是 `np.unique` 的结果），所以换成这条路径后
        `layer_names[id]` 的取值不变。**改实现时务必保住这一点**，
        否则图层映射会静默错位。
        """
        if col.size == 0:
            return np.zeros(0, dtype=np.int32), []
        first = col[0]
        if (col == first).all():
            return np.zeros(col.size, dtype=np.int32), \
                [first.decode("utf-8", "replace")]
        uniq = np.unique(col)
        ids = np.searchsorted(uniq, col).astype(np.int32)
        names = [u.decode("utf-8", "replace") for u in uniq.tolist()]
        return ids, names

    def layer_ids(self) -> tuple[np.ndarray, list[str]]:
        return self.intern(self.layers)

    def ltype_ids(self) -> tuple[np.ndarray, list[str]]:
        return self.intern(self.ltypes)

    def type_ids(self) -> tuple[np.ndarray, list[str]]:
        return self.intern(self.types)


def child_mask(ts: TagStream) -> np.ndarray:
    """True = 该行是父实体的子记录（VERTEX/SEQEND/ATTRIB），不是独立实体。"""
    m = np.zeros(ts.n_ent, dtype=bool)
    for t in _CHILD_TYPES:
        m |= ts.typ == t
    return m


def read_entities(path: str | Path, progress=None, cancel=None) -> FastEntities:
    """读取 ENTITIES 段的几何与公共属性（向量化）。

    `progress(frac, msg)` / `cancel` 可选，供异步 IO 使用。本函数是
    一次性的重计算（200k 约 2.8s），无法细粒度中断；但在每个阶段边界
    会检查取消并让出 GIL，使主线程的定时器能得到调度。
    """
    def _stage(frac: float, msg: str) -> None:
        """阶段边界：报告进度 + 让出 GIL，让 UI 线程有机会跑。

        为什么不是 `time.sleep(0)`：Windows 上它只是 `SwitchToThread`，
        主线程未必排得上。实测 `sleep(0)` 后仍有 348ms 的 UI 停顿，
        改成 2ms 后降到 ~60ms。代价是 5 个阶段共 10ms，可以接受。
        """
        if progress is not None:
            progress(frac, msg)
        if cancel is not None:
            cancel.check()
        time.sleep(0.002)

    _stage(0.02, "读取文件")
    ts_all = parse_entities_section(path, tick=lambda: _stage(0.10, "扫描标签"))
    drop = child_mask(ts_all)
    keep_ids = np.flatnonzero(~drop)
    ts = ts_all.slice(~drop) if drop.any() else ts_all
    n = ts.n_ent
    typ = ts.typ

    is_line = typ == b"LINE"
    is_circ = typ == b"CIRCLE"
    is_arc = typ == b"ARC"
    is_pt = typ == b"POINT"
    is_lwp = typ == b"LWPOLYLINE"
    is_txt = typ == b"TEXT"
    is_mtxt = typ == b"MTEXT"
    is_ell = typ == b"ELLIPSE"
    is_pl = typ == b"POLYLINE"
    is_sol = (typ == b"SOLID") | (typ == b"TRACE")
    # 复合实体：几何不在本行标签里，必须展开成子图元
    is_ins = typ == b"INSERT"
    is_dim = typ == b"DIMENSION"
    is_hatch = typ == b"HATCH"
    is_spline = typ == b"SPLINE"

    fast = (is_line | is_circ | is_arc | is_pt | is_lwp
            | is_txt | is_mtxt | is_ell | is_pl | is_sol
            | is_ins | is_dim | is_hatch | is_spline)
    fallback = ~fast

    _stage(0.30, "读取公共属性")

    # ---- 公共属性 ----
    # 宽度不写死：图层/线型/句柄/类型都按实际最大长度定宽（P-3b）。
    handles = attr_str(ts, 5, b"")
    layers = attr_str(ts, 8, b"0")
    ltypes = attr_str(ts, 6, b"BYLAYER")
    colors = attr(ts, 62, np.int32)
    colors[colors == 0] = 256                    # 缺省 = BYLAYER
    lw = attr(ts, 370, np.int32)
    lw[lw == 0] = -1                             # 缺省 = BYLAYER

    # ---- 坐标 / 半径 ----
    x10 = attr(ts, 10, np.float64)              # LINE 起点 / CIRCLE 圆心 / ARC 圆心
    y20 = attr(ts, 20, np.float64)
    x11 = attr(ts, 11, np.float64)              # LINE 终点 / ELLIPSE 长轴向量
    y21 = attr(ts, 21, np.float64)
    r40 = attr(ts, 40, np.float64)              # CIRCLE/ARC 半径 / ELLIPSE 短长轴比 / TEXT 字高

    # ---- 组码 50/51：算一次，三处复用（P-3a） ----
    # ═══ 为什么缓存的是「数组」而不是「语义」 ═══
    # 组码 50 同时服务两个互不相干的用途：ARC 的起角（需转弧度）与
    # TEXT 的旋转（保持度）。两者取值相同只是**巧合**（DXF 里都用组码 50
    # 表示角度），不是同一语义。所以这里缓存原始「度」值，弧度换算
    # 仍按各自的掩码单独做 —— 否则非 ARC 行的弧度值会污染文字旋转。
    # 组码 40 同理：既是 CIRCLE/ARC 半径，又是 TEXT 字高。
    r50 = attr(ts, 50, np.float64)              # ARC 起角（度）/ TEXT 旋转（度）
    r51 = attr(ts, 51, np.float64)              # ARC 终角（度）

    aabb = np.zeros((n, 4), dtype=np.float64)

    # LINE
    if is_line.any():
        m = is_line
        aabb[m, 0] = np.minimum(x10[m], x11[m])
        aabb[m, 1] = np.minimum(y20[m], y21[m])
        aabb[m, 2] = np.maximum(x10[m], x11[m])
        aabb[m, 3] = np.maximum(y20[m], y21[m])

    # CIRCLE
    if is_circ.any():
        m = is_circ
        aabb[m, 0] = x10[m] - r40[m]
        aabb[m, 1] = y20[m] - r40[m]
        aabb[m, 2] = x10[m] + r40[m]
        aabb[m, 3] = y20[m] + r40[m]

    # POINT
    if is_pt.any():
        m = is_pt
        aabb[m, 0] = x10[m]
        aabb[m, 1] = y20[m]
        aabb[m, 2] = x10[m]
        aabb[m, 3] = y20[m]

    _stage(0.45, "计算包围盒")

    # ARC：端点 + 落在弧内的象限点
    if is_arc.any():
        m = is_arc
        a0 = np.radians(r50[m])
        a1 = np.radians(r51[m])
        cx, cy, rr = x10[m], y20[m], r40[m]
        aabb[m] = _arc_extent(cx, cy, rr, a0, a1)

    # ELLIPSE（含椭圆弧）：按参数角求极值
    if is_ell.any():
        m = is_ell
        _ellipse_extent(aabb, np.flatnonzero(m), x10[m], y20[m],
                        x11[m], y21[m], r40[m],
                        attr(ts, 41, np.float64)[m],
                        attr(ts, 42, np.float64)[m])

    # 多段线顶点池（LWPOLYLINE → POLYLINE → SOLID）
    vert_x = vert_y = vert_b = vert_off = vert_closed = None
    lwp_slot = poly_slot = None
    if is_lwp.any() or is_pl.any() or is_sol.any():
        # POLYLINE 的顶点在 VERTEX 子记录里，而 ts 已经把子记录切掉了，
        # 因此必须回到未切片的 ts_all 去取（其余类型仍在 ts 上取）。
        # pl_ids 是 POLYLINE 在 ts_all 里的实体号，切片后行号 → 全流实体号。
        pl_ids = keep_ids[np.flatnonzero(is_pl)]
        vert_x, vert_y, vert_b, vert_off, vert_closed, lwp_slot, poly_slot = \
            _vertex_pool(ts, ts_all, pl_ids, is_lwp, is_pl, is_sol)
        if is_lwp.any():
            n_lw = int(is_lwp.sum())
            a0, a1 = int(vert_off[0]), int(vert_off[n_lw])
            _poly_bbox(vert_x[a0:a1], vert_y[a0:a1], vert_b[a0:a1],
                       vert_off[:n_lw + 1] - a0,
                       vert_closed[:n_lw],
                       np.flatnonzero(is_lwp), aabb)
        n_lwp = int(is_lwp.sum())
        n_pl = int(is_pl.sum())
        if n_pl:
            # 顶点池是三类拼起来的；取 POLYLINE 那一段，并把 CSR 归零
            a0 = int(vert_off[n_lwp])
            a1 = int(vert_off[n_lwp + n_pl])
            _poly_bbox(vert_x[a0:a1], vert_y[a0:a1], vert_b[a0:a1],
                       vert_off[n_lwp:n_lwp + n_pl + 1] - a0,
                       vert_closed[n_lwp:n_lwp + n_pl],
                       np.flatnonzero(is_pl), aabb)
        if is_sol.any():
            # SOLID/TRACE：四点在池里已按 (vtx0, vtx1, vtx3, vtx2) 排好
            lo = n_lwp + n_pl
            s_off = vert_off[lo:lo + int(is_sol.sum()) + 1]
            rows = np.flatnonzero(is_sol)
            for k, r in enumerate(rows.tolist()):
                a, b = int(s_off[k]), int(s_off[k + 1])
                if b - a < 1:
                    continue
                aabb[r, 0] = vert_x[a:b].min()
                aabb[r, 1] = vert_y[a:b].min()
                aabb[r, 2] = vert_x[a:b].max()
                aabb[r, 3] = vert_y[a:b].max()

    # 文字（数量少，走标量实现避免中文宽度表出错）
    if (is_txt | is_mtxt).any():
        _text_bbox(ts, aabb, is_txt, is_mtxt)

    # 复合实体：展开为子图元，AABB 由子图元解析式求出
    # 增量保存用的字节布局（零额外成本：偏移数组在词法阶段已经有了）
    src = None
    try:
        from .fast_write import build_source

        src = build_source(ts_all, keep_ids)
    except Exception as _exc:
        # P0-3：增量布局建不出来会让保存静默退回完整路径（丢改动），
        # 必须留痕。不打断打开——完整路径仍可读，只是以后保存要走慢路。
        from .. import log

        log.warn(f"增量保存布局构建失败，保存将退回完整路径：{_exc}")
        src = None

    _stage(0.70, "展开复合实体")

    sub = None
    if (is_ins | is_dim | is_hatch | is_spline).any():
        from .fast_blocks import parse_blocks
        from .fast_expand import Expander

        try:
            blocks = parse_blocks(path)
        except Exception as _exc:
            from .. import log

            log.warn(f"块表解析失败，复合实体展开退化为无块定义：{_exc}")
            blocks = None
        ex = Expander(blocks)
        sub, sub_off = ex.run(ts, keep_ids, is_ins, is_dim, is_hatch,
                              is_spline, is_ell, is_pl, is_sol)
        if sub is not None:
            for r in np.flatnonzero(is_ins | is_dim | is_hatch
                                    | is_spline).tolist():
                box = sub.row_bounds(r)
                if box is not None:
                    aabb[r] = box

    _stage(0.95, "整理结果")

    return FastEntities(handles=handles, types=typ, layers=layers,
                        colors=colors, ltypes=ltypes, lineweights=lw,
                        aabb=aabb, fallback=fallback, src=src,
                        raw=ts_all.raw,
                        p0x=x10, p0y=y20, p1x=x11, p1y=y21, radius=r40,
                        a0=r50,
                        a1=r51,
                        vert_x=vert_x, vert_y=vert_y, vert_b=vert_b,
                        vert_off=vert_off, vert_closed=vert_closed,
                        lwp_slot=lwp_slot, poly_slot=poly_slot,
                        sub=sub,
                        text=_text_values(ts, is_txt | is_mtxt),
                        t_height=r40,
                        t_rot=r50,
                        t_halign=attr(ts, 72, np.int32),
                        t_valign=attr(ts, 73, np.int32),
                        t_attach=attr(ts, 71, np.int32),
                        t_width=attr(ts, 41, np.float64),
                        xlat_dx=np.zeros(n, dtype=np.float64),
                        xlat_dy=np.zeros(n, dtype=np.float64),
                        xform_a=np.zeros(n, dtype=np.float64),
                        xform_k=np.ones(n, dtype=np.float64),
                        baked_dx=np.zeros(n, dtype=np.float64),
                        baked_dy=np.zeros(n, dtype=np.float64),
                        baked_a=np.zeros(n, dtype=np.float64),
                        baked_k=np.ones(n, dtype=np.float64))


# ---------------------------------------------------------------- 极值

def _arc_extent(cx, cy, rr, a0, a1):
    """圆弧包围盒（向量化）：两端点 + 落在扫掠范围内的四个象限点。"""
    span = (a1 - a0) % TAU
    span = np.where(span < 1e-12, TAU, span)
    bx0 = np.minimum(cx + rr * np.cos(a0), cx + rr * np.cos(a0 + span))
    bx1 = np.maximum(cx + rr * np.cos(a0), cx + rr * np.cos(a0 + span))
    by0 = np.minimum(cy + rr * np.sin(a0), cy + rr * np.sin(a0 + span))
    by1 = np.maximum(cy + rr * np.sin(a0), cy + rr * np.sin(a0 + span))
    for k in range(4):
        qa = k * math.pi / 2
        inside = ((qa - a0) % TAU) <= span
        qx = cx + rr * math.cos(qa)
        qy = cy + rr * math.sin(qa)
        bx0 = np.where(inside, np.minimum(bx0, qx), bx0)
        bx1 = np.where(inside, np.maximum(bx1, qx), bx1)
        by0 = np.where(inside, np.minimum(by0, qy), by0)
        by1 = np.where(inside, np.maximum(by1, qy), by1)
    return np.stack([bx0, by0, bx1, by1], axis=1)


def _ellipse_extent(aabb, rows, cx, cy, ax, ay, ratio, t0, t1):
    """椭圆/椭圆弧包围盒（向量化）。

    X(t) = a·cos t·cosφ - b·sin t·sinφ
    Y(t) = a·cos t·sinφ + b·sin t·cosφ
    极值在端点或 dX/dt=0 / dY/dt=0 的驻点处。
    """
    a = np.hypot(ax, ay)
    b = np.abs(a * ratio)
    phi = np.arctan2(ay, ax)
    cp, sp = np.cos(phi), np.sin(phi)
    span = (t1 - t0) % TAU
    span = np.where(span < 1e-12, TAU, span)

    bx0 = np.full(a.shape, np.inf)
    bx1 = np.full(a.shape, -np.inf)
    by0 = np.full(a.shape, np.inf)
    by1 = np.full(a.shape, -np.inf)

    # 候选参数：两端点 + 两类驻点（各加 π）
    tx = np.arctan2(-b * sp, a * cp)
    ty = np.arctan2(b * cp, a * sp)
    cand = [t0, t0 + span, tx, tx + math.pi, ty, ty + math.pi]
    for t in cand:
        ok = ((t - t0) % TAU) <= span
        ct, st = np.cos(t), np.sin(t)
        px = cx + a * ct * cp - b * st * sp
        py = cy + a * ct * sp + b * st * cp
        bx0 = np.where(ok, np.minimum(bx0, px), bx0)
        bx1 = np.where(ok, np.maximum(bx1, px), bx1)
        by0 = np.where(ok, np.minimum(by0, py), by0)
        by1 = np.where(ok, np.maximum(by1, py), by1)

    # 半径退化为 0：退回中心点，避免 inf
    deg = ~np.isfinite(bx0)
    bx0 = np.where(deg, cx, bx0)
    bx1 = np.where(deg, cx, bx1)
    by0 = np.where(deg, cy, by0)
    by1 = np.where(deg, cy, by1)

    aabb[rows, 0] = bx0
    aabb[rows, 1] = by0
    aabb[rows, 2] = bx1
    aabb[rows, 3] = by1


# ---------------------------------------------------------------- 顶点池

def _vertex_pool(ts: TagStream, ts_all: TagStream, pl_ids, is_lwp, is_pl, is_sol):
    """把三类多段线的顶点合并成一个池，并给出每类的槽位映射。

    `ts` 是去掉子记录后的流；`ts_all` 保留 VERTEX 行（POLYLINE 顶点在
    子记录里，只能从 `ts_all` 取）。

    返回 (xs, ys, bulge, off, closed, lwp_slot, poly_slot)：
        off     长度 = 总槽位数 + 1（CSR）
        lwp_slot/poly_slot  全局行号 → 槽位（-1 = 不属于该类）
    """
    n = ts.n_ent
    parts = []

    if is_lwp.any():
        parts.append(_lwpolyline_data(ts, is_lwp))
    else:
        parts.append(_empty_poly())

    if is_pl.any():
        parts.append(_polyline_data(ts_all, pl_ids))
    else:
        parts.append(_empty_poly())

    if is_sol.any():
        parts.append(_solid_data(ts, is_sol))
    else:
        parts.append(_empty_poly())

    # 拼接：off 需要整体平移，否则槽位下标会互相干扰
    xs, ys, bs, offs, closeds = [], [], [], [], []
    base = 0
    for px, py, pb, po, pc in parts:
        xs.append(px)
        ys.append(py)
        bs.append(pb)
        offs.append(po[:-1] + base if po.size else po)
        closeds.append(pc)
        base += int(po[-1]) if po.size else 0
    off = np.concatenate(offs + [np.array([base], dtype=np.int64)])

    vert_x = np.concatenate(xs) if xs else np.zeros(0)
    vert_y = np.concatenate(ys) if ys else np.zeros(0)
    vert_b = np.concatenate(bs) if bs else np.zeros(0)
    vert_closed = np.concatenate(closeds) if closeds else np.zeros(0, bool)

    lwp_slot = None
    if is_lwp.any():
        lwp_slot = np.full(n, -1, dtype=np.int32)
        lwp_slot[np.flatnonzero(is_lwp)] = np.arange(int(is_lwp.sum()),
                                                    dtype=np.int32)
    poly_slot = None
    n_pl = int(is_pl.sum())
    n_sol = int(is_sol.sum())
    if n_pl or n_sol:
        poly_slot = np.full(n, -1, dtype=np.int32)
        base_i = int(is_lwp.sum())
        # 必须按**批次**切片：顶点池是「全部 POLYLINE → 全部 SOLID」
        # 拼接的，而 `is_pl | is_sol` 的行号是交错的（施工图里 SOLID
        # 常紧跟 POLYLINE）。按行号顺序编号会让 SOLID 读到 POLYLINE
        # 的槽位，几何直接错位到别的坐标去。
        if n_pl:
            poly_slot[np.flatnonzero(is_pl)] = np.arange(
                base_i, base_i + n_pl, dtype=np.int32)
        if n_sol:
            poly_slot[np.flatnonzero(is_sol)] = np.arange(
                base_i + n_pl, base_i + n_pl + n_sol, dtype=np.int32)
    return vert_x, vert_y, vert_b, off, vert_closed, lwp_slot, poly_slot


def _empty_poly():
    z = np.zeros(0, dtype=np.float64)
    return z, z, z, np.zeros(1, dtype=np.int64), np.zeros(0, dtype=bool)


def _lwpolyline_data(ts: TagStream, is_lwp: np.ndarray):
    """提取 LWPOLYLINE 的顶点（扁平数组）与每实体起点。

    返回 (vert_x, vert_y, vert_b, vert_off, closed)。
    vert_off 长度为「LWPOLYLINE 实体个数 + 1」，末项是总顶点数。
    """
    codes, ent_id = ts.codes, ts.ent_id
    in_lwp = np.zeros(ts.n_ent, dtype=bool)
    in_lwp[np.flatnonzero(is_lwp)] = True

    rows10 = np.flatnonzero((codes == 10) & in_lwp[ent_id])
    rows20 = np.flatnonzero((codes == 20) & in_lwp[ent_id])
    ent_ids = np.flatnonzero(is_lwp)
    n_out = ent_ids.size
    if rows10.size == 0 or rows10.size != rows20.size:
        z = np.zeros(0, dtype=np.float64)
        return z, z, z, np.zeros(n_out + 1, dtype=np.int64), \
            np.zeros(n_out, dtype=bool)

    xs = gather(ts.raw, ts.vpos[rows10], ts.vlen[rows10], _NUM_W, np.float64)
    ys = gather(ts.raw, ts.vpos[rows20], ts.vlen[rows20], _NUM_W, np.float64)

    # 凸度（组码 42）归属「它前面最近的组码 10」所在顶点
    bulge = np.zeros(xs.size, dtype=np.float64)
    rows42 = np.flatnonzero((codes == 42) & in_lwp[ent_id])
    if rows42.size:
        bval = gather(ts.raw, ts.vpos[rows42], ts.vlen[rows42],
                      _NUM_W, np.float64)
        pos = np.searchsorted(rows10, rows42, side="left") - 1
        ok = pos >= 0
        pos, bval, r42 = pos[ok], bval[ok], rows42[ok]
        same = ent_id[rows10[pos]] == ent_id[r42]
        bulge[pos[same]] = bval[same]

    # 每实体的顶点起点：用 searchsorted 在 vx_ent 上定位（无顶点则为当前总数）
    vx_ent = ent_id[rows10]
    off = np.searchsorted(vx_ent, ent_ids, side="left")
    off = np.append(off, xs.size)

    flags = attr(ts, 70, np.int32)[ent_ids]
    closed = (flags & 1).astype(bool)
    return xs, ys, bulge, off.astype(np.int64), closed


def _polyline_data(ts_all: TagStream, pl_ids: np.ndarray):
    """旧式 POLYLINE：顶点在随后的 VERTEX 记录里。

    必须用**原始** TagStream（含子记录）调用：`read_entities` 在切片
    之后 VERTEX 行已经不在了。

    `pl_ids` 是每个 POLYLINE 在 `ts_all` 里的实体号（升序）。
    VERTEX 归属 = 它前面最近的那个 POLYLINE（DXF 保证紧邻且以 SEQEND 收尾）。
    """
    n_out = pl_ids.size
    empty = (np.zeros(0), np.zeros(0), np.zeros(0),
             np.zeros(n_out + 1, dtype=np.int64), np.zeros(n_out, bool))
    if n_out == 0:
        return empty

    codes, ent_id = ts_all.codes, ts_all.ent_id
    in_vx = ts_all.typ == b"VERTEX"
    if not in_vx.any():
        return empty
    in_vx_rows = in_vx[ent_id]           # 每行是否属于 VERTEX

    rows10 = np.flatnonzero((codes == 10) & in_vx_rows)
    rows20 = np.flatnonzero((codes == 20) & in_vx_rows)
    if rows10.size == 0 or rows10.size != rows20.size:
        return empty

    vx_eids = ent_id[rows10]
    owner = np.searchsorted(pl_ids, vx_eids, side="right") - 1
    ok = owner >= 0
    if not ok.all():
        owner, vx_eids = owner[ok], vx_eids[ok]
        rows10, rows20 = rows10[ok], rows20[ok]
    if owner.size == 0:
        return empty

    xs = gather(ts_all.raw, ts_all.vpos[rows10], ts_all.vlen[rows10],
                _NUM_W, np.float64)
    ys = gather(ts_all.raw, ts_all.vpos[rows20], ts_all.vlen[rows20],
                _NUM_W, np.float64)

    # 凸度（组码 42）按 VERTEX 实体取
    bulge = attr(ts_all, 42, np.float64)[vx_eids]

    per = np.bincount(owner, minlength=n_out)
    off = np.zeros(n_out + 1, dtype=np.int64)
    np.cumsum(per, out=off[1:])

    flags = attr(ts_all, 70, np.int32)[pl_ids]
    closed = (flags & 1).astype(bool)
    is3d = (flags & 8).astype(bool)
    # 3D 多段线没有凸度；按行展开掩码
    bulge = np.where(np.repeat(is3d, per), 0.0, bulge)
    return xs, ys, bulge, off, closed


def _solid_data(ts: TagStream, is_sol: np.ndarray):
    """SOLID / TRACE：四点实体（vtx0、vtx1、vtx3、vtx2 为多边形顺序）。"""
    rows = np.flatnonzero(is_sol)
    n_out = rows.size
    g = lambda c: attr(ts, c, np.float64)[rows]          # noqa: E731
    x0, y0 = g(10), g(20)
    x1, y1 = g(11), g(21)
    x2, y2 = g(12), g(22)
    x3, y3 = g(13), g(23)

    # DXF 的 SOLID 第 3、4 点顺序与多边形相反 → 画的时候要交换。
    # 这里直接按正确顺序入池，几何侧就只当普通闭合多段线处理。
    xs = np.empty(n_out * 4, dtype=np.float64)
    ys = np.empty(n_out * 4, dtype=np.float64)
    xs[0::4], ys[0::4] = x0, y0
    xs[1::4], ys[1::4] = x1, y1
    xs[2::4], ys[2::4] = x3, y3
    xs[3::4], ys[3::4] = x2, y2

    # 第 4 点与第 3 点重合 = 三角形（DXF 约定）
    off = np.arange(0, n_out * 4 + 1, 4, dtype=np.int64)
    closed = np.ones(n_out, dtype=bool)
    bulge = np.zeros(xs.size, dtype=np.float64)
    return xs, ys, bulge, off, closed


def _poly_bbox(xs, ys, bulge, v_off, closed, ent_rows, aabb) -> None:
    """多段线：顶点极值 + 每段凸度圆弧的象限点（向量化）。

    `v_off` 是**该批实体自己的** CSR（首项 0），`ent_rows` 是全局行号。
    """
    if xs.size == 0:
        return
    counts = np.diff(v_off)
    first = v_off[:-1]
    vert_ent = ent_rows

    has_v = counts > 0
    if has_v.any():
        fi = first[has_v]
        aabb[vert_ent[has_v], 0] = np.minimum.reduceat(xs, fi)
        aabb[vert_ent[has_v], 2] = np.maximum.reduceat(xs, fi)
        aabb[vert_ent[has_v], 1] = np.minimum.reduceat(ys, fi)
        aabb[vert_ent[has_v], 3] = np.maximum.reduceat(ys, fi)

    # 段：闭合 n 段，否则 n-1 段
    counts_seg = np.where(closed, counts, np.maximum(counts - 1, 0))
    total_seg = int(counts_seg.sum())
    if total_seg == 0:
        return

    seg_owner = np.repeat(np.arange(counts.size), counts_seg)
    offs = np.cumsum(counts_seg) - counts_seg
    local = np.arange(total_seg) - np.repeat(offs, counts_seg)
    seg_start = first[seg_owner] + local
    seg_end = first[seg_owner] + (local + 1) % np.maximum(counts[seg_owner], 1)

    b = bulge[seg_start]
    active = np.abs(b) >= 1e-12
    if not active.any():
        return

    si, ei = seg_start[active], seg_end[active]
    bb, owner = b[active], seg_owner[active]
    x0, y0, x1, y1 = xs[si], ys[si], xs[ei], ys[ei]
    dx, dy = x1 - x0, y1 - y0
    chord = np.hypot(dx, dy)
    ok = chord >= 1e-12
    if not ok.all():
        si, ei, bb, owner = si[ok], ei[ok], bb[ok], owner[ok]
        x0, y0, x1, y1 = x0[ok], y0[ok], x1[ok], y1[ok]
        dx, dy, chord = dx[ok], dy[ok], chord[ok]
    if bb.size == 0:
        return

    ab = np.abs(bb)
    r = chord * (1.0 + bb * bb) / (4.0 * ab)
    offset = chord * (1.0 - bb * bb) / (4.0 * bb)
    nx, ny = -dy / chord, dx / chord
    cx = (x0 + x1) * 0.5 + nx * offset
    cy = (y0 + y1) * 0.5 + ny * offset
    a0 = np.arctan2(y0 - cy, x0 - cx)
    a1 = np.arctan2(y1 - cy, x1 - cx)
    pos_sign = bb > 0
    span = np.where(pos_sign, (a1 - a0) % TAU, -((a0 - a1) % TAU))
    span = np.where(np.abs(span) < 1e-12,
                    np.where(pos_sign, TAU, -TAU), span)
    aspan = np.abs(span)

    bx0, bx1 = np.minimum(x0, x1), np.maximum(x0, x1)
    by0, by1 = np.minimum(y0, y1), np.maximum(y0, y1)
    for k in range(4):
        qa = k * math.pi / 2
        d = np.where(pos_sign, (qa - a0) % TAU, (a0 - qa) % TAU)
        inside = d <= aspan
        qx = cx + r * math.cos(qa)
        qy = cy + r * math.sin(qa)
        bx0 = np.where(inside, np.minimum(bx0, qx), bx0)
        bx1 = np.where(inside, np.maximum(bx1, qx), bx1)
        by0 = np.where(inside, np.minimum(by0, qy), by0)
        by1 = np.where(inside, np.maximum(by1, qy), by1)

    # owner 是「唯一实体列表中的下标」，必须映射回全局实体号
    owner_global = vert_ent[owner]
    np.minimum.at(aabb[:, 0], owner_global, bx0)
    np.minimum.at(aabb[:, 1], owner_global, by0)
    np.maximum.at(aabb[:, 2], owner_global, bx1)
    np.maximum.at(aabb[:, 3], owner_global, by1)


# ---------------------------------------------------------------- 文字

def _text_values(ts: TagStream, sel: np.ndarray) -> np.ndarray:
    """提取每个实体的文本内容（TEXT 用组码 1，MTEXT 用 1 与 3）。"""
    if not sel.any():
        return np.zeros(ts.n_ent, dtype=object)
    codes, ent_id = ts.codes, ts.ent_id
    in_sel = np.zeros(ts.n_ent, dtype=bool)
    in_sel[np.flatnonzero(sel)] = True
    rows = np.flatnonzero(in_sel[ent_id] & np.isin(codes, (1, 3)))
    out = np.zeros(ts.n_ent, dtype=object)
    out[:] = ""
    if rows.size == 0:
        return out
    vals = gather_str(ts.raw, ts.vpos[rows], ts.vlen[rows], _STR_W)
    for e, v in zip(ent_id[rows].tolist(), vals.tolist()):
        out[e] = out[e] + v.decode("utf-8", "replace")
    return out


def _text_bbox(ts: TagStream, aabb: np.ndarray, is_txt, is_mtxt) -> None:
    """TEXT / MTEXT 包围盒。

    文本在真实图纸里占比很小，走标量实现即可：向量化中文宽度表
    极易算错（UTF-8 续字节会被当成独立字符），复杂度远高于收益。
    """
    from ..kernel.aabb import text_bbox, mtext_bbox

    sel = is_txt | is_mtxt
    codes, ent_id = ts.codes, ts.ent_id
    in_sel = np.zeros(ts.n_ent, dtype=bool)
    in_sel[np.flatnonzero(sel)] = True

    rows_v = np.flatnonzero(in_sel[ent_id] & np.isin(codes, (1, 3)))
    texts: dict[int, str] = {}
    if rows_v.size:
        vals = gather_str(ts.raw, ts.vpos[rows_v], ts.vlen[rows_v], _STR_W)
        for e, v in zip(ent_id[rows_v].tolist(), vals.tolist()):
            texts[e] = texts.get(e, "") + v.decode("utf-8", "replace")

    h40 = attr(ts, 40, np.float64)
    # 组码 41 是 MTEXT 的**参考矩形宽度**，不是字高！
    # 早先这里把它当字高用（`h41[e]` 存在就用它），一条
    # char_height=2.5 / width=50 的 MTEXT 盒高被放大 20 倍，
    # 覆盖整片瓦片、把可见性裁剪也带歪。
    w41 = attr(ts, 41, np.float64)
    ix = attr(ts, 10, np.float64)
    iy = attr(ts, 20, np.float64)
    rot = attr(ts, 50, np.float64)
    halign = attr(ts, 72, np.int32)
    valign = attr(ts, 73, np.int32)
    attach = attr(ts, 71, np.int32)

    for e in np.flatnonzero(sel).tolist():
        s = texts.get(e, "")
        ins = (ix[e], iy[e])
        if is_txt[e]:
            h = abs(h40[e]) if h40[e] else 2.5
            box = text_bbox(s, ins, h, rot[e], int(halign[e]), int(valign[e]))
        else:
            # MTEXT 的字高**只**在组码 40。组码 41 是参考矩形宽度，
            # 传给 `width_limit` 决定折行（0 = 不折行，AutoCAD 同）。
            h = abs(h40[e]) if h40[e] else 2.5
            a = int(attach[e])
            box = mtext_bbox(s, ins, h, rot[e], a if 1 <= a <= 9 else 1,
                             float(w41[e]) if w41[e] > 0 else 0.0)
        aabb[e] = box
