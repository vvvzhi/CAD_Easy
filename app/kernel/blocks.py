"""块定义管理：列出块、统计引用次数、按块名重算展开几何。

═══ 与 `fast_blocks` 的分工 ═══

`io/fast_blocks.parse_blocks()` 只做「BLOCKS 段 → 块定义流」这一件事，
是解析期的内部工具。本模块是**命令层/界面层**用的门面：

    block_table(doc)          块表（按文档缓存，避免重复扫描）
    block_infos(doc)          界面列表用的摘要（名字/基点/实体数/引用数）
    insert_refs(doc, name)    哪些行引用了这个块
    expand_block(doc, name)   单块按 INSERT 参数展开成子图元

═══ 为什么必须缓存 ═══

`parse_blocks()` 内部会从头 `tokenize()` 整个文件（200k 约 1.1s）。
「点一下插入块」就卡 1 秒是不能接受的，而块表在一次会话里不会变。
这里按 `(doc, raw 身份)` 缓存：同一文档只扫一次；`F.raw` 被替换
（重开文件）时自动失效。

═══ 引用计数怎么算 ═══

INSERT 的块名存在组码 2，而列式数组里**没有**块名列（没有几何可以从
块名推出来）。所以引用计数只能回原文扫 ENTITIES 段。为了不为此再付
一次全文件 `tokenize`，这里复用 `F.raw`（打开文件时已经在内存里，
30MB）做内存分词，并和块表共用同一次分词结果。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..io.fast_blocks import parse_block_table


@dataclass(slots=True)
class BlockInfo:
    """界面列表的一项。"""

    name: str
    base_x: float
    base_y: float
    flags: int
    n_entities: int
    n_refs: int

    @property
    def is_anonymous(self) -> bool:
        """匿名 / 内部块。界面默认不列出。

        AutoCAD 的两种内部命名约定：
            `*D1` / `*U5`   真·匿名块（标注几何、填充边界），名字带 `*`
            `_ARCHTICK`     标注箭头等内部块，名字带 `_`

        后者的名字**不**带 `*`，但同样不该出现在「插入块」列表里 ——
        它由标注样式引用，手工插入只会得到一支孤立的箭头。两者一并
        归入「内部块」，`block_infos(anonymous=True)` 时才列。
        """
        return self.name.startswith("*") or self.name.startswith("_")

    @property
    def label(self) -> str:
        return f"{self.name}（{self.n_entities} 图元，引用 {self.n_refs}）"


#: 文档级缓存：`("blocks", id(doc))` / `("ents", id(doc))` → (raw_id, 对象)。
#:
#: 用 `id(raw)` 做版本标记而不是「文档修改计数」：`F.raw` 只在重新解析
#: 文件时被换掉（`doc.rebuild_index()` / 重开），块定义与 ENTITIES 段
#: 的块名引用也只在那时才可能变。用修改计数会在每次画线时让缓存失效，
#: 等于每画一条线重扫一遍 30MB。
_CACHE: dict[tuple, tuple[int, object]] = {}


def block_table(doc):
    """取（并缓存）该文档的块表。

    返回 `fast_blocks.BlockTable`（`blocks: dict[名, BlockDef]`）。
    没有 BLOCKS 段时返回空表，不抛异常 —— 纯图元图纸很常见。
    """
    F = getattr(doc, "fast", None)
    raw = getattr(F, "raw", None) if F is not None else None
    key = ("blocks", id(doc))
    if raw is not None:
        hit = _CACHE.get(key)
        if hit is not None and hit[0] == id(raw):
            return hit[1]

    path = getattr(doc, "dxf_path", None) or getattr(doc, "path", None)
    if path is None:
        from ..io.fast_blocks import BlockTable

        tbl = BlockTable()
    else:
        tbl = parse_block_table(Path(path), raw=raw)

    if raw is not None:
        _CACHE[key] = (id(raw), tbl)
    return tbl


def clear_cache(doc=None) -> None:
    """丢弃缓存。文档重新解析后调用（或 `doc=None` 清全部）。"""
    if doc is None:
        _CACHE.clear()
    else:
        for kind in ("blocks", "ents"):
            _CACHE.pop((kind, id(doc)), None)


# ---------------------------------------------------------------- 引用计数

def _entity_stream(doc):
    """ENTITIES 段的 TagStream（内存分词，按文档缓存）。

    只用它取 INSERT 的组码 2（块名），不参与几何。
    """
    F = getattr(doc, "fast", None)
    raw = getattr(F, "raw", None) if F is not None else None
    if raw is None:
        return None
    key = ("ents", id(doc))
    hit = _CACHE.get(key)
    if hit is not None and hit[0] == id(raw):
        return hit[1]
    from ..io.fast_dxf import ent_stream_from_raw

    try:
        ts = ent_stream_from_raw(raw)
    except Exception:
        return None
    _CACHE[key] = (id(raw), ts)
    return ts


def insert_refs(doc, name: str) -> list[int]:
    """引用了块 `name` 的行号（升序）。

    ═══ 为什么要排除块内嵌套 ═══
    块 A 里引用块 B 时，B 的「引用」存在 BLOCKS 段里，不在 ENTITIES 段。
    本函数只统计模型空间的直接引用 —— 删除块时的判据就应该只看这一层：
    嵌套引用由外层的 A 带着走，A 没人引用时 B 才能一起删。
    """
    out: list[int] = []
    for r, nm in _insert_rows(doc):
        if nm == name:
            out.append(r)
    return out


def _insert_names(doc) -> dict[int, str]:
    """本次会话**新插入**的行号 → 块名。

    源文件里的 INSERT 可以从 ENTITIES 段读块名；新增的那些没有源字节，
    块名只存在于 `_clone_payloads`（现造的标签）里。这里解析一次并缓存
    在文档上，供 `block_infos` / `insert_refs` 使用 —— 否则「插入一个块
    之后，引用数还是 1」，界面筛选「未引用的块」就会把正在用的块列进去。
    """
    # ═══ 不能缓存 ═══
    # `_clone_payloads` 随每次插入/撤销增删。缓存一份就会过期，症状是
    # 「撤销掉插入的块，引用数还是 2」。这个循环只走本次会话新增的
    # 那几行（通常 0–几十条），每次重算的成本可以忽略。
    store = getattr(doc, "_clone_payloads", None) or {}
    out: dict[int, str] = {}
    for r, blob in store.items():
        nm = _tags_block_name(blob)
        if nm:
            out[int(r)] = nm
    return out


def _tags_block_name(blob: bytes) -> str:
    """从 INSERT 标签里取组码 2 的值（块名）。

    ═══ 逐对读，不要「记一个 pending」 ═══
    早先的写法在读到组码 2 时置 `pending`，**下一轮**才返回值 —— 那返回
    的是下一个组码（`10` 的插入点 X）的值。实测插入点 (1000,300) 时
    这里读出 "1000"，于是引用计数把块名记成 "1000"，`PART` 永远显示
    0 次引用。每组码值必须与它**自己**那一对配对返回。
    """
    pos = 0
    n = len(blob)
    while pos < n:
        e1 = blob.find(b"\n", pos)
        if e1 < 0:
            return ""
        e2 = blob.find(b"\n", e1 + 1)
        if e2 < 0:
            return ""
        try:
            code = int(blob[pos:e1].strip())
        except ValueError:
            return ""
        if code == 2:
            return blob[e1 + 1:e2].strip().decode("utf-8", "replace")
        pos = e2 + 1
    return ""


def _insert_rows(doc):
    """(行号, 块名) 列表：模型空间里全部 INSERT。

    ═══ 为什么不能只扫 ENTITIES 段 ═══
    `F.raw` 是打开文件时的字节快照，本次会话新插入的实体**不在里面**。
    只扫源字节的话，刚插入的块在「引用次数」里完全不可见 —— 用户插入
    一个块、打开块列表，看到引用数还是 1，会以为没插上。
    所以分两步：源行从 ENTITIES 段读块名，新增行从 `_clone_payloads` 读。
    """
    F = getattr(doc, "fast", None)
    if F is None or F.types is None:
        return []
    rows = np.flatnonzero(F.types == b"INSERT").tolist()
    if not rows:
        return []

    new_names = _insert_names(doc)
    ts = _entity_stream(doc)
    out: list[tuple[int, str]] = []
    for r in rows:
        nm = new_names.get(int(r))
        if nm is None and ts is not None and r < ts.n_ent:
            nm = _code2(ts, r)
        if nm:
            out.append((int(r), nm))
    return out


def _code2(ts, r: int) -> str:
    """实体 r 的组码 2 值（块名）。"""
    s = int(ts.first_row[r])
    e = (int(ts.first_row[r + 1]) if r + 1 < ts.n_ent
         else int(ts.codes.size))
    hit = np.flatnonzero(ts.codes[s:e] == 2)
    if hit.size == 0:
        return ""
    i = s + int(hit[0])
    b0 = int(ts.vpos[i])
    b1 = b0 + int(ts.vlen[i])
    return bytes(ts.raw[b0:b1]).strip().decode("utf-8", "replace")


def block_infos(doc, *, anonymous: bool = False) -> list[BlockInfo]:
    """块表摘要，按名字排序。

    `anonymous=False`（默认）不列内部块：标注块 `*D1`、填充边界块 `*U3`
    一次标注就一个，列出来会把界面刷成一屏乱码；`_ARCHTICK` 这类箭头块
    同理（名字不带 `*`，但也是内部使用的）。
    """
    tbl = block_table(doc)
    refs: dict[str, int] = {}
    for _r, nm in _insert_rows(doc):
        refs[nm] = refs.get(nm, 0) + 1

    out: list[BlockInfo] = []
    for nm, blk in tbl.blocks.items():
        info = BlockInfo(
            name=nm,
            base_x=float(blk.base_x),
            base_y=float(blk.base_y),
            flags=int(blk.flags),
            n_entities=(int(blk.ts.n_ent) if blk.ts is not None else 0),
            n_refs=refs.get(nm, 0))
        if not anonymous and info.is_anonymous:
            continue
        out.append(info)
    out.sort(key=lambda b: b.name)
    return out


# ---------------------------------------------------------------- 展开

def expand_block(doc, name: str, insert=(0.0, 0.0), scale_x: float = 1.0,
                 scale_y: float = 1.0, rotation_deg: float = 0.0):
    """按 INSERT 参数把块展开成 (子图元表, 包围盒)。

    变换顺序与 `fast_expand._insert_affine` **完全一致**：
        减去块基点 → X/Y 缩放 → 旋转 → 平移到插入点

    ═══ 为什么复用 `Expander._expand_block` 而不是自己遍历 ═══
    块内可以嵌套 INSERT、可以有 DIMENSION（几何在匿名块里）、可以有
    HATCH（图案线要按预算生成）。自己写一遍必然漏掉其中几种，症状是
    「插入的块缺了标注/填充」，而代码看起来「写全了」。
    `_expand_block` 已经是全项目唯一处理这些的路径，直接复用。

    返回 `(SubGeom | None, aabb | None)`；块不存在或展开后没有几何时
    返回 `(None, None)`。
    """
    import math

    from ..io.fast_expand import Expander
    from ..render.fast_sub import SubBuilder

    tbl = block_table(doc)
    blk = tbl.get(name)
    if blk is None or blk.ts is None:
        return None, None

    ins_x, ins_y = float(insert[0]), float(insert[1])
    sx = float(scale_x)
    sy = float(scale_y)
    th = math.radians(float(rotation_deg))
    cos_r, sin_r = math.cos(th), math.sin(th)

    # 与 `_insert_affine` 逐项对齐（那里的局部变量名 c 是「a 矩阵的
    # 第三分量」，不是余弦，容易看错——这里用 a/b/c/d 的矩阵记号）。
    a = sx * cos_r
    b = -sy * sin_r
    c = sx * sin_r
    d = sy * cos_r
    bx, by = float(blk.base_x), float(blk.base_y)
    tx = ins_x - (a * bx + b * by)
    ty = ins_y - (c * bx + d * by)

    from ..render.fast_sub import Affine

    A = Affine(a=a, b=b, c=c, d=d, tx=tx, ty=ty)

    ex = Expander(tbl)
    ex.b = SubBuilder()
    ex._dim_txt = []
    ex._expand_block(blk, A, 0, set())
    if not ex.b.kind:
        return None, None
    off = np.array([0, len(ex.b)], dtype=np.int64)
    S = ex.b.build(1, off)
    if S is None:
        return None, None
    box = S.row_bounds(0)
    return S, box
