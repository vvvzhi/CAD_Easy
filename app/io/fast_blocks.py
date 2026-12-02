"""BLOCKS 段解析：块定义 → 可直接展开的实体标签流。

═══ 为什么快速路径也必须读 BLOCKS ═══
快速路径不构造 ezdxf 对象，所以 `insert.virtual_entities()` 用不了。
但块引用在施工图里占比极高（门窗、标高、图框、标注箭头全是块），
不展开就是整片空白。因此这里用与 ENTITIES 段完全相同的词法
（`tokenize` + `gather`）把 BLOCKS 段也切成块定义。

═══ 不读什么 ═══
只读「几何」，不读块属性（ATTDEF 的可变属性值在 INSERT 的 ATTRIB 里，
本模块直接跳过 ATTDEF，与 ezdxf `virtual_entities()` 的行为一致）。

═══ 结构 ═══
    0 BLOCK / 2=名字 / 70=标志 / 10,20,30=基点 / 3=名字(重复)
      <块内实体：与 ENTITIES 段同构>
    0 ENDBLK

`*Model_Space` / `*Paper_Space` 也会被解析，但它们只会被布局引用、
不会被 INSERT 点名，留着无害（也便于将来做布局渲染）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .fast_dxf import TagStream, _section_bounds, _stream, attr, gather, gather_str, tokenize


@dataclass(slots=True)
class BlockDef:
    """一个块定义。"""

    name: str
    base_x: float = 0.0
    base_y: float = 0.0
    flags: int = 0
    #: 块内实体（含 ATTDEF，由展开器跳过）
    ts: TagStream | None = None

    @property
    def is_anonymous(self) -> bool:
        return self.name.startswith("*")


@dataclass(slots=True)
class BlockTable:
    blocks: dict[str, BlockDef] = field(default_factory=dict)
    #: 原始字节（块内实体按需解码时要回溯）
    raw: np.ndarray | None = None

    def get(self, name: str) -> BlockDef | None:
        return self.blocks.get(name)

    def __len__(self) -> int:
        return len(self.blocks)


def parse_blocks(path: str | Path) -> BlockTable:
    """解析 BLOCKS 段为「块名 → 块定义」。

    没有 BLOCKS 段时返回空表（纯图元图纸很常见）。
    """
    return parse_block_table(path)


def parse_block_table(path: str | Path, raw=None) -> BlockTable:
    """同 `parse_blocks`，但可以传入**已在内存里的文件字节**。

    `raw` 非空时跳过读盘与分词（`tokenize_raw`），只做组码扫描。
    打开文件时 `F.raw` 已持有整份字节（30MB），块表/引用计数没有理由
    再读一遍盘 —— 实测省掉约 0.5s。
    """
    if raw is None:
        raw, cpos, clen, vpos, vlen = tokenize(path)
    else:
        from .fast_dxf import tokenize_raw

        raw, cpos, clen, vpos, vlen = tokenize_raw(raw)
    codes_all = gather(raw, cpos, clen, 6, np.int32)
    s, e = _section_bounds(raw, codes_all, vpos, vlen, b"BLOCKS")
    out = BlockTable(raw=raw)
    if s < 0:
        return out

    sc = codes_all[s:e]
    zero = np.flatnonzero(sc == 0)
    if zero.size == 0:
        return out

    # 找出所有组码 0 的位置与其值（BLOCK / ENDBLK / 实体类型）
    vals = gather_str(raw, vpos[s + zero], vlen[s + zero], 16)
    is_block = vals == b"BLOCK"
    is_endblk = vals == b"ENDBLK"

    starts = np.flatnonzero(is_block)
    ends = np.flatnonzero(is_endblk)
    if starts.size == 0:
        return out

    # 每个 BLOCK 的实体区间：从它的下一条记录到配对的 ENDBLK
    for k in range(starts.size):
        # 配对 ENDBLK：第一个 > starts[k] 的 ENDBLK
        j = int(np.searchsorted(ends, starts[k], side="right"))
        if j >= ends.size:
            continue
        ent_from = int(zero[int(starts[k]) + 1]) if int(starts[k]) + 1 < zero.size \
            else int(sc.size)
        ent_to = int(zero[int(ends[j])])

        # 头部标签（组码 2 / 10 / 20 / 70）：只解析到第一条实体。
        #
        # ═══ 不能用 `_stream` ═══
        # `_stream` 按组码 0 切实体，而块头**没有任何组码 0 的行** →
        # `n_ent == 0` → `attr()` 返回空数组。早先这里写成
        # `attr(...)[0] if hstream.n_ent else 0.0`，`n_ent == 0` 于是
        # 一路静默取 0.0：**所有块的基点都被读成 (0,0)**。
        # 症状只在「块基点不在原点」时暴露，而且是几何静默偏移
        # （插入的块整体错位），文件本身合法、audit 0 错 —— 最难查
        # 的那一类。这里改为在行区间上直接按组码取值。
        h0 = s + int(zero[int(starts[k])]) + 1
        h1 = s + ent_from
        name = _first_str_rows(raw, codes_all, vpos, vlen, h0, h1, 2)
        if not name:
            continue
        bx = _first_num_rows(raw, codes_all, vpos, vlen, h0, h1, 10, 0.0)
        by = _first_num_rows(raw, codes_all, vpos, vlen, h0, h1, 20, 0.0)
        fl = int(_first_num_rows(raw, codes_all, vpos, vlen, h0, h1, 70, 0.0))

        ts = _stream(raw, codes_all, vpos, vlen, s + ent_from, s + ent_to)
        out.blocks[name] = BlockDef(name=name, base_x=bx, base_y=by,
                                    flags=fl, ts=ts)
    return out


def _first_str(ts: TagStream, code: int) -> str:
    rows = ts.rows(code)
    if rows.size == 0:
        return ""
    v = gather_str(ts.raw, ts.vpos[rows[:1]], ts.vlen[rows[:1]], 64)
    return v[0].decode("utf-8", "replace") if v.size else ""


def _first_row_index(codes_all, h0: int, h1: int, code: int) -> int | None:
    """行区间 [h0, h1) 里第一个组码 `code` 的行号（全局）。"""
    if h1 <= h0:
        return None
    hit = np.flatnonzero(codes_all[h0:h1] == code)
    return None if hit.size == 0 else h0 + int(hit[0])


def _first_str_rows(raw, codes_all, vpos, vlen, h0: int, h1: int,
                    code: int) -> str:
    i = _first_row_index(codes_all, h0, h1, code)
    if i is None:
        return ""
    v = gather_str(raw, vpos[i:i + 1], vlen[i:i + 1], 64)
    return v[0].decode("utf-8", "replace") if v.size else ""


def _first_num_rows(raw, codes_all, vpos, vlen, h0: int, h1: int,
                    code: int, default: float) -> float:
    i = _first_row_index(codes_all, h0, h1, code)
    if i is None:
        return float(default)
    try:
        v = gather(raw, vpos[i:i + 1], vlen[i:i + 1], 40, np.float64)
        return float(v[0])
    except Exception:
        return float(default)
