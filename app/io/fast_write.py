"""G2 增量 DXF 写出：没改过的实体按原始字节零拷贝。

═══ 为什么需要它 ═══
保存链路的旧路径是：
    ensure_ezdxf()  200k → 16–18s   （同一文件被完整解析第二次）
    saveas(DXF)     200k → 16–17s   （逐对象重新格式化成标签）
    合计 33.5s；P9 目标 6s，超标 5.6×。

而那 33 秒换来的产物，**打开后与源文件等价**——因为用户什么都没改。
「保存未修改的图纸」本质是恒等变换，正确做法是复用源文件字节，
只在真正改过的实体上做替换。

═══ 两条路径 ═══
1. **零修改**：不解析、不格式化，直接把源文件拷到目标（30MB 约 20ms）。
   目标与源相同则连拷贝都不需要，直接返回。
2. **部分修改**：按实体字节区间拼接——干净实体原样拷贝，脏实体重写。
   200k 里改 100 个实体，仍然只重写这 100 个。

═══ 字节区间怎么来 ═══
`fast_dxf.parse_entities_section` 在词法阶段就拿到了全文件行偏移，
顺手留下每条实体的 `[eb0, eb1)`（见 `DxfSource`）。

关键细节：**子记录必须并进父实体**。POLYLINE 的 VERTEX/SEQEND、
INSERT 的 ATTRIB 在 `ts` 里各占一行，但它们不是独立实体。做法是
「父实体的区间一直延伸到下一个存活实体的起点」——DXF 保证子记录
紧跟在父实体后面，因此这样切分既不会漏也不会多。

═══ 为什么按组码 patch 而不是整块重写 ═══
整块重写会丢掉我们不认识的标签（XDATA、扩展字典、代理对象），
真实图纸里这些很常见。`patch()` 只替换指定组码的值行，其余字节
原样保留，最安全。整块重建（`rebuild`）留给 G3 新增实体时用。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

import numpy as np


class WriteError(Exception):
    pass


@dataclass(slots=True)
class DxfSource:
    """源 DXF 的字节布局，供增量写出使用。

    只保留偏移数组（200k 实体约 3.2MB），不保留文件内容——写出时
    重新读盘（30MB 约 20ms），换来 P8 常驻内存不被文件体积绑定。
    """

    path: Path
    size: int
    mtime_ns: int
    #: 每条**存活实体**在文件中的字节区间 [eb0[k], eb1[k])，已含子记录
    eb0: np.ndarray
    eb1: np.ndarray
    #: ENTITIES 段内容的字节区间
    sec_bytes: tuple[int, int]
    #: 每条存活实体的类型名（校验用）
    types: np.ndarray
    #: BLOCKS 段 ENDSEC 的组码行首（插入新块定义处）。惰性定位。
    ins_blocks: int | None = None
    #: BLOCK_RECORD 表 ENDTAB 的组码行首
    ins_records: int | None = None
    #: 是否存在 BLOCK_RECORD 表（R12 没有）
    has_block_record: bool = True
    #: 源条目 j → 列式数组行号。`None` 表示恒等映射。
    rows: np.ndarray | None = None

    def row(self, j: int) -> int:
        """源条目 j 对应的列式数组行号。"""
        return int(self.rows[j]) if self.rows is not None else int(j)

    def check_fresh(self) -> None:
        """确认源文件没被外部改动过，否则偏移数组会错位。"""
        st = self.path.stat()
        if st.st_size != self.size or st.st_mtime_ns != self.mtime_ns:
            raise WriteError(
                f"源文件已被外部修改（{self.path.name}），无法增量写出；"
                "请重新打开后再保存")


def _code_row_start(buf: bytes, pos: int) -> int:
    """字节位置 → 所在「组码行」的行首。"""
    i = pos
    while i > 0 and buf[i - 1] not in (0x0A, 0x0D):
        i -= 1
    return i


def locate_insert_points(buf: bytes) -> tuple[int | None, int | None, bool]:
    """定位三处插入点中的两处（第三处 ENTITIES 用 `sec_bytes[1]`）。

    返回 `(ins_blocks, ins_records, has_block_record)`。找不到就返回
    None —— 调用方据此退回完整保存路径，绝不在错位置插字节。
    """
    ent_head = buf.find(b"  2\r\nENTITIES")
    if ent_head < 0:
        ent_head = buf.find(b"\n  2\r\nENTITIES")
    if ent_head < 0:
        return None, None, False
    blk_endsec = buf.rfind(b"  0\r\nENDSEC", 0, ent_head)
    if blk_endsec < 0:
        return None, None, False
    ins_blocks = _code_row_start(buf, blk_endsec)

    rec_tbl = buf.find(b"  2\r\nBLOCK_RECORD")
    if rec_tbl < 0:
        return ins_blocks, None, False
    endtab = buf.find(b"  0\r\nENDTAB", rec_tbl)
    if endtab < 0:
        return ins_blocks, None, False
    return ins_blocks, _code_row_start(buf, endtab), True


def build_source(ts_all, keep_ids: np.ndarray) -> DxfSource | None:
    """从完整标签流 + 存活实体掩码构造 `DxfSource`。"""
    if ts_all.eb0 is None or ts_all.sec_bytes is None:
        return None
    # keep_ids 是「保留哪些源条目」的下标（打开时剔除了 VERTEX/SEQEND
    # 这类子记录）。子记录的字节不会被跳过：eb1 取「下一条存活实体的
    # 起点」，于是 VERTEX/SEQEND/ATTRIB 自然并进父实体的区间。
    if keep_ids.size == 0:
        eb0 = np.zeros(0, dtype=np.int64)
        eb1 = np.zeros(0, dtype=np.int64)
    else:
        eb0 = ts_all.eb0[keep_ids].astype(np.int64, copy=True)
        # 最后一条必须延伸到 ENTITIES 段尾，否则尾部的子记录会漏写。
        eb1 = np.r_[eb0[1:], ts_all.sec_bytes[1]].astype(np.int64)
    p = Path(ts_all.path) if getattr(ts_all, "path", None) else None
    if p is None:
        return None
    st = p.stat()
    return DxfSource(
        path=p, size=st.st_size, mtime_ns=st.st_mtime_ns,
        eb0=eb0, eb1=eb1,
        sec_bytes=(int(ts_all.sec_bytes[0]), int(ts_all.sec_bytes[1])),
        types=ts_all.typ[keep_ids],
    )


def _fill_identity_layout(src: DxfSource, out_layout: dict) -> None:
    """零修改写出：产物偏移与源完全相同。"""
    n = int(src.eb0.size)
    out_layout.update(
        keep=np.arange(n, dtype=np.int64),
        eb0=src.eb0.astype(np.int64, copy=True),
        eb1=src.eb1.astype(np.int64, copy=True),
        append_pos=None,
        sec_bytes=(int(src.sec_bytes[0]), int(src.sec_bytes[1])),
    )


def save_dxf(src: DxfSource, dst: str | Path,
             dirty: np.ndarray | None = None,
             patch=None,
             drop: np.ndarray | None = None,
             append: bytes | None = None,
             append_blocks: bytes | None = None,
             append_records: bytes | None = None,
             raw_transform=None,
             out_layout: dict | None = None) -> Path:
    """把源 DXF 增量写到 `dst`（原子替换）。

    dirty/drop 长度须与 src.eb0 一致。patch(k, block) 对脏实体做组码级
    替换；append/append_blocks/append_records 分别插到 ENTITIES 段尾、
    BLOCKS 段尾、BLOCK_RECORD 表尾。raw_transform 对最终整份字节做变换
    （图层表这类不在 ENTITIES 段的改动）。

    `out_layout` 非 None 时，写出过程中把产物的字节布局填进去（P-1）：
    `keep`（保留下来的源条目下标）、`eb0/eb1`（这些条目在新文件里的
    区间）、`append_pos`（追加字节的起点，没有追加为 None）、`sec_bytes`
    （新 ENTITIES 段区间）。调用方据此重建 `DxfSource`，不必重扫文件。
    `raw_transform` 会改变整份字节长度，布局无法从长度数组推导，此时
    保持为空、由调用方走兜底重扫。
    """
    dst = Path(dst)
    n = src.eb0.size

    has_drop = drop is not None and bool(drop.any())
    has_dirty = dirty is not None and bool(dirty.any())
    has_append = bool(append or append_blocks or append_records)

    if out_layout is not None:
        out_layout.clear()

    # 路径 1：零修改 → 文件拷贝
    if not has_dirty and not has_drop and not has_append and raw_transform is None:
        if out_layout is not None:
            _fill_identity_layout(src, out_layout)
        if dst.exists() and dst.samefile(src.path):
            return dst
        src.check_fresh()
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        shutil.copyfile(src.path, tmp)
        tmp.replace(dst)
        return dst

    if dirty is not None and dirty.shape[0] != n:
        raise WriteError(f"dirty 长度 {dirty.shape[0]} 与实体数 {n} 不一致")
    if drop is not None and drop.shape[0] != n:
        raise WriteError(f"drop 长度 {drop.shape[0]} 与实体数 {n} 不一致")

    # 路径 2：部分修改 → 按原文件偏移一次遍历拼接
    src.check_fresh()
    raw = np.fromfile(src.path, dtype=np.uint8)

    touch = None
    if has_dirty:
        touch = dirty.copy()
    if has_drop:
        touch = drop if touch is None else (touch | drop)

    pieces: list[tuple[int, int, bytes | None]] = []
    # 布局推导（P-1）：源条目 k 在新文件里的长度。未触及的条目长度不变。
    keep = np.ones(n, dtype=bool)
    orig_len = (src.eb1 - src.eb0).astype(np.int64)
    new_len = orig_len.copy()
    pos = 0
    for k in (np.flatnonzero(touch).tolist() if touch is not None else ()):
        b0 = int(src.eb0[k])
        b1 = int(src.eb1[k])
        if b0 > pos:
            pieces.append((pos, b0, raw[pos:b0].tobytes()))
        if has_drop and drop[k]:
            keep[k] = False
            new_len[k] = 0
            pieces.append((b0, b1, None))
        else:
            block = raw[b0:b1].tobytes()
            out = patch(k, block) if patch is not None else block
            new_len[k] = len(out)
            pieces.append((b0, b1, out))
        pos = b1
    if pos < raw.size:
        pieces.append((pos, raw.size, raw[pos:].tobytes()))

    # 多处插入：按原文件偏移统一升序处理
    cuts: dict[int, bytes] = {}
    if append:
        cuts[int(src.sec_bytes[1])] = cuts.get(int(src.sec_bytes[1]), b"") + append
    if append_blocks or append_records:
        if src.ins_blocks is None or src.ins_records is None:
            buf = raw.tobytes()
            b_ins, r_ins, has_br = locate_insert_points(buf)
            if src.ins_blocks is None:
                src.ins_blocks = b_ins
            if src.ins_records is None:
                src.ins_records = r_ins
                src.has_block_record = has_br
        if append_blocks:
            if src.ins_blocks is None:
                raise WriteError("找不到 BLOCKS 段尾，无法写入标注块")
            cuts[src.ins_blocks] = cuts.get(src.ins_blocks, b"") + append_blocks
        if append_records:
            if src.ins_records is None:
                raise WriteError("目标文件没有 BLOCK_RECORD 表，无法写入标注块记录")
            cuts[src.ins_records] = cuts.get(src.ins_records, b"") + append_records

    if out_layout is not None and raw_transform is None:
        # 新偏移 = 原偏移 + 之前所有改动/删除的长度差 + 之前所有插入的长度。
        # 插入点只在实体区间之外（BLOCKS/TABLES/ENTITIES 段边界），因此
        # 用「源条目起点 >= 插入点」一次向量化即可，不需要逐条判断。
        sec0, sec1 = int(src.sec_bytes[0]), int(src.sec_bytes[1])
        ent_shift = np.zeros(n, dtype=np.int64)
        pre_sec0 = 0
        pre_sec1 = 0
        for p, payload in cuts.items():
            ln = len(payload)
            ent_shift += (src.eb0 >= p) * ln
            if p <= sec0:
                pre_sec0 += ln
            if p < sec1:
                pre_sec1 += ln

        delta = (np.cumsum(new_len - orig_len) if n
                 else np.zeros(0, dtype=np.int64))
        total_delta = int(delta[-1]) if n else 0
        shift = (np.r_[np.int64(0), delta[:-1]] if n
                 else np.zeros(0, dtype=np.int64)) + ent_shift
        kept = np.flatnonzero(keep)
        out_eb0 = src.eb0[kept].astype(np.int64) + shift[kept]
        out_eb1 = out_eb0 + new_len[kept]
        sec_end = sec1 + total_delta + pre_sec1
        out_layout.update(
            keep=kept,
            eb0=out_eb0,
            eb1=out_eb1,
            append_pos=sec_end if append else None,
            sec_bytes=(sec0 + pre_sec0,
                       sec_end + (len(append) if append else 0)),
        )

    pending = sorted(cuts.items())
    segments: list[bytes] = []
    idx = 0
    for a, b, data in pieces:
        while idx < len(pending) and pending[idx][0] <= a:
            segments.append(pending[idx][1])
            idx += 1
        cur = a
        rest = data
        while idx < len(pending) and pending[idx][0] < b:
            pos, payload = pending[idx]
            if rest is not None:
                segments.append(rest[:pos - cur])
                rest = rest[pos - cur:]
            segments.append(payload)
            cur = pos
            idx += 1
        if rest is not None:
            segments.append(rest)
    while idx < len(pending):
        segments.append(pending[idx][1])
        idx += 1

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    if raw_transform is not None:
        # ???? ENTITIES ???????????????
        # raw_transform ????????? TABLE / LAYER???????
        blob = b"".join(segments)
        blob = raw_transform(blob)
        with open(tmp, "wb") as f:
            f.write(blob)
    else:
        with open(tmp, "wb") as f:
            for seg in segments:
                f.write(seg)
    if tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise WriteError("增量写出结果为空")
    tmp.replace(dst)
    return dst


# ══════════════════════════════════════════════════════════════════
# 组码级替换
# ══════════════════════════════════════════════════════════════════

def _dxf_version(F) -> str:
    """从 FastEntities 持有的源文件推断 DXF 版本（无源则按 R2018）。

    R12（AC1009）没有 100 子类标记；R2000+ 必须写，否则 ezdxf/ODA
    会拒绝读取 LWPOLYLINE 等实体。
    """
    src = getattr(F, "src", None)
    p = getattr(src, "path", None) if src is not None else None
    if p is None:
        return "R2018"
    try:
        with open(p, "rb") as f:
            head = f.read(4096)
    except OSError:
        return "R2018"
    i = head.find(b"$ACADVER")
    if i < 0:
        return "R2018"
    j = head.find(b"\n", i)
    k = head.find(b"\n", j + 1)
    if j < 0 or k < 0:
        return "R2018"
    val = head[j + 1:k].strip().decode("ascii", "replace")
    return {"AC1009": "R12", "AC1012": "R13", "AC1014": "R14",
            "AC1015": "R2000", "AC1018": "R2004", "AC1021": "R2007",
            "AC1024": "R2010", "AC1027": "R2013"}.get(val, "R2018")


def append_entities_text(F, rows, parts: list | None = None) -> bytes:
    """把 `FastEntities` 中指定的行序列化成 DXF 实体文本。

    追加实体（画线/画圆）只活在列式数组里，源文件里没有它们的字节。
    保存时必须把它们写成标签插进 ENTITIES 段，否则**画的东西全部丢失**。
    R2000+ 必须写 100 子类标记（AcDbEntity + 各自几何子类），否则
    ezdxf/ODA 拒绝读取（实测 LWPOLYLINE 报 missing AcDbPolyline）。

    `parts` 非 None 时按行追加 `(内存行号, 该行字节长度)`，供保存后
    推导新源布局（`append_entities_text` 的输出顺序就是文件里的顺序）。
    """
    out: list[bytes] = []
    row_bytes = 0

    def tag(code: int, value) -> None:
        # 组码按 DXF 惯例右对齐到 3 位（"%3d"），与源文件一致。
        nonlocal row_bytes
        cline = b"%3d\r\n" % code
        vline = _fmt_value(value)
        out.append(cline)
        out.append(vline)
        row_bytes += len(cline) + len(vline)

    for r in rows:
        r = int(r)
        before = row_bytes
        typ = bytes(F.types[r]).decode("ascii", "replace").strip("\0 ")
        handle = bytes(F.handles[r]).decode("ascii", "replace").strip("\0 ")
        layer = bytes(F.layers[r]).decode("utf-8", "replace").strip("\0 ")
        color = int(F.colors[r])
        ltype = bytes(F.ltypes[r]).decode("utf-8", "replace").strip("\0 ")
        version = _dxf_version(F)

        def sub(name: str) -> None:
            if version >= "R2000" and name:
                tag(100, name)

        tag(0, typ)
        tag(5, handle)
        tag(8, layer or "0")
        if version >= "R2000":
            tag(100, "AcDbEntity")
        if ltype and ltype != "BYLAYER":
            tag(6, ltype)
        if color != 256:
            tag(62, color)
        lw = int(F.lineweights[r])
        if lw >= 0:
            tag(370, lw)

        if typ == "LINE":
            sub("AcDbLine")
            tag(10, float(F.p0x[r])); tag(20, float(F.p0y[r])); tag(30, 0.0)
            tag(11, float(F.p1x[r])); tag(21, float(F.p1y[r])); tag(31, 0.0)
        elif typ in ("CIRCLE", "ARC"):
            sub("AcDbCircle")
            tag(10, float(F.p0x[r])); tag(20, float(F.p0y[r])); tag(30, 0.0)
            tag(40, abs(float(F.radius[r])))
            if typ == "ARC":
                if version >= "R2000":
                    tag(100, "AcDbArc")
                tag(50, float(F.a0[r])); tag(51, float(F.a1[r]))
        elif typ == "POINT":
            sub("AcDbPoint")
            tag(10, float(F.p0x[r])); tag(20, float(F.p0y[r])); tag(30, 0.0)
        elif typ in ("SOLID", "TRACE"):
            sub("AcDbTrace")
            s0 = int(F.lwp_slot[r])
            a, b = int(F.vert_off[s0]), int(F.vert_off[s0 + 1])
            pts = [(float(F.vert_x[i]), float(F.vert_y[i]))
                   for i in range(a, min(b, a + 4))]
            while len(pts) < 4 and pts:
                pts.append(pts[-1])
            for i, (x, y) in enumerate(pts[:4]):
                tag(10 + i, x); tag(20 + i, y); tag(30 + i, 0.0)
        elif typ in ("LWPOLYLINE", "POLYLINE"):
            s0 = int(F.lwp_slot[r] if typ == "LWPOLYLINE" else F.poly_slot[r])
            a, b = int(F.vert_off[s0]), int(F.vert_off[s0 + 1])
            if typ == "LWPOLYLINE":
                sub("AcDbPolyline")
                tag(90, b - a)
                tag(70, 1 if bool(F.vert_closed[s0]) else 0)
                for i in range(a, b):
                    tag(10, float(F.vert_x[i])); tag(20, float(F.vert_y[i]))
                    bulge = float(F.vert_b[i]) if F.vert_b is not None else 0.0
                    if bulge:
                        tag(42, bulge)
            else:
                sub("AcDb2dPolyline")
                tag(66, 1)
                tag(70, 1 if bool(F.vert_closed[s0]) else 0)
                if b - a == 0:
                    tag(10, 0.0); tag(20, 0.0); tag(30, 0.0)
                for i in range(a, b):
                    tag(0, "VERTEX")
                    tag(5, format(0x100000 + r * 100 + i, "X"))
                    tag(8, layer or "0")
                    if version >= "R2000":
                        tag(100, "AcDbEntity")
                        tag(100, "AcDbVertex")
                        tag(100, "AcDb2dVertex")
                    tag(10, float(F.vert_x[i]))
                    tag(20, float(F.vert_y[i]))
                    tag(30, 0.0)
                tag(0, "SEQEND")
                tag(5, format(0x200000 + r * 100, "X"))
                tag(8, layer or "0")
                if version >= "R2000":
                    tag(100, "AcDbEntity")
        elif typ in ("TEXT", "MTEXT", "ATTRIB"):
            sub("AcDbMText" if typ == "MTEXT" else "AcDbText")
            text = str(F.text[r]) if F.text is not None else ""
            tag(10, float(F.p0x[r])); tag(20, float(F.p0y[r])); tag(30, 0.0)
            if F.t_height is not None:
                h = float(F.t_height[r])
                if h == h:                       # 非 NaN
                    tag(40, h)
            if typ == "MTEXT":
                tag(1, text)
            else:
                tag(1, text)
                if F.t_rot is not None:
                    rot = float(F.t_rot[r])
                    if rot == rot:
                        tag(50, rot)
        else:
            tag(10, float(F.p0x[r])); tag(20, float(F.p0y[r])); tag(30, 0.0)
        if parts is not None:
            parts.append((r, row_bytes - before))
    return b"".join(out)


def split_tags(block: bytes) -> list[tuple[int, bytes, bytes]]:
    """把实体字节块切成 [(组码, 组码行原文, 值行原文)]。"""
    out: list[tuple[int, bytes, bytes]] = []
    lines = block.splitlines(keepends=True)
    i = 0
    while i + 1 < len(lines):
        cline, vline = lines[i], lines[i + 1]
        try:
            code = int(cline.strip())
        except ValueError:
            break
        out.append((code, cline, vline))
        i += 2
    return out


class InsertCode:
    """「组码不存在时插进去」的补丁值。"""

    __slots__ = ("after", "code", "value")

    def __init__(self, after: int, code: int, value) -> None:
        self.after = int(after)
        self.code = int(code)
        self.value = value


class RemoveCode:
    """「删除该组码」的补丁值。"""

    __slots__ = ("code",)

    def __init__(self, code: int) -> None:
        self.code = int(code)


#: DXF 数值的常见写法。17 位有效数字足以让 float64 无损往返。
FLOAT_FMT = "%.17g"


def _fmt_value(v) -> bytes:
    if isinstance(v, str):
        text = v
    elif isinstance(v, float):
        text = FLOAT_FMT % v
    else:
        text = str(v)
    return text.encode("utf-8") + b"\r\n"


_MISSING = object()


def patch_tags(block: bytes, values: dict) -> bytes:
    """把块内指定组码的值行替换掉，其余字节原样保留。

    `values` 支持 int（全部出现位置）与 (int, k)（第 k 次出现）。
    值为 InsertCode 时不存在就插入到锚点组码之后；RemoveCode 时删除。
    """
    tags = split_tags(block)
    out: list[bytes] = []
    seen: dict[int, int] = {}
    present = {int(code) for code, _c, _v in tags}
    inserts: dict[int, list] = {}
    for v in values.values():
        if isinstance(v, InsertCode) and v.code not in present:
            inserts.setdefault(v.after, []).append(v)
    for code, cline, vline in tags:
        k = seen.get(code, 0)
        seen[code] = k + 1
        v = values.get((code, k), _MISSING)
        if v is _MISSING:
            v = values.get(code, _MISSING)
        if v is _MISSING:
            out.append(cline)
            out.append(vline)
        elif isinstance(v, RemoveCode):
            continue
        else:
            out.append(cline)
            out.append(_fmt_value(v.value if isinstance(v, InsertCode) else v))
        if code in inserts:
            for ins in inserts.pop(code):
                out.append(b"%3d\r\n" % ins.code)
                out.append(_fmt_value(ins.value))
    return b"".join(out)
