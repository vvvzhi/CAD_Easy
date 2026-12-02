"""原型：绕过 ezdxf 对象构造，用 numpy 直接从 DXF 标签流读出实体。

背景（tests/_probe_ezdxf_profile.py 实测 50k 实体）：
    ezdxf.readfile 的 7.4s 几乎全花在通用标签机制上：
        tag_compiler        33%
        ExtendedTags 切子类  16%
        Tag 对象构造         数百万次
    没有可通过调参绕过的热点。

本原型只做「打开后立刻需要的东西」：
    句柄 / 类型 / 图层 / 颜色 / 线型 / 线宽 / 几何参数 / 包围盒
不做：块展开、XData、代理图形、样式表（仍由 ezdxf 按需处理）。

验收标准：与 ezdxf 的 AABB **逐字段一致**，然后量快多少。
"""
from __future__ import annotations

import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

import ezdxf
from app.kernel.aabb import arc_bbox

TAU = math.tau
OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_fast.dxf")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000


# ══════════════════════════════════════════════════════════════════
# 词法：一次扫出所有行边界
# ══════════════════════════════════════════════════════════════════

def tokenize(path: Path):
    raw = np.fromfile(path, dtype=np.uint8)
    nl = np.flatnonzero(raw == 0x0A)
    starts = np.empty(nl.size + 1, dtype=np.int64)
    starts[0] = 0
    starts[1:] = nl + 1
    lens = np.empty_like(starts)
    lens[:-1] = nl - starts[:-1]      # 行长 = 换行位置 - 行首（含可能的 \r）
    lens[-1] = raw.size - starts[-1]
    last = np.clip(starts + lens - 1, 0, raw.size - 1)
    has_cr = (lens > 0) & (raw[last] == 0x0D)
    lens = np.where(has_cr, lens - 1, lens)
    np.maximum(lens, 0, out=lens)
    n_pairs = starts.size // 2
    return (raw,
            starts[0:2 * n_pairs:2], lens[0:2 * n_pairs:2],
            starts[1:2 * n_pairs:2], lens[1:2 * n_pairs:2])


def gather(raw, starts, lens, width: int, dtype):
    """变长字节切片 → 定宽数组 → 一次性数值转换。

    numpy 能直接 astype 带前导空格的定宽 bytes（_probe_numpy_prims 已验证），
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


def gather_str(raw, starts, lens, width: int):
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
# 语法：定位 ENTITIES，切实体边界
# ══════════════════════════════════════════════════════════════════

def parse_section(path: Path):
    T = {}
    t0 = time.perf_counter()
    raw, cpos, clen, vpos, vlen = tokenize(path)
    T["tokenize"] = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    codes = gather(raw, cpos, clen, 6, np.int32)
    T["codes"] = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    sec = np.flatnonzero(codes == 0)
    nm_rows = sec + 1
    ok = nm_rows < codes.size
    sec, nm_rows = sec[ok], nm_rows[ok]
    keep = codes[nm_rows] == 2
    sec, nm_rows = sec[keep], nm_rows[keep]
    names = gather_str(raw, vpos[nm_rows], vlen[nm_rows], 10)
    pick = np.flatnonzero(names == b"ENTITIES")
    if pick.size == 0:
        raise ValueError("没有 ENTITIES 段")
    s = int(sec[pick[-1]]) + 2
    # 段尾：从 s 起找第一条 "0 / ENDSEC"。不能用「下一个组码 0」——
    # ENTITIES 段内第一个组码 0 就是第一个实体本身，会切出空段。
    tail = np.flatnonzero(codes[s:] == 0)
    e = int(codes.size)
    if tail.size:
        cand = s + tail
        vals = gather_str(raw, vpos[cand], vlen[cand], 10)
        ends = np.flatnonzero(vals == b"ENDSEC")
        if ends.size:
            e = int(cand[ends[0]])
    T["section"] = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    sc = codes[s:e]
    zero = sc == 0
    ent_id = np.cumsum(zero) - 1
    n_ent = int(ent_id[-1]) + 1 if ent_id.size else 0
    first = np.flatnonzero(zero)
    typ = gather_str(raw, vpos[s + first], vlen[s + first], 16)
    T["split"] = (time.perf_counter() - t0) * 1000

    return dict(raw=raw, codes=sc, vpos=vpos[s:e], vlen=vlen[s:e],
                ent_id=ent_id, n_ent=n_ent, typ=typ, T=T)


# ══════════════════════════════════════════════════════════════════
# 属性：按 (组码, 实体) 聚集
# ══════════════════════════════════════════════════════════════════

def attr(P, code: int, width: int, dtype, mask=None):
    """取某个组码的值，按 ent_id 散列到 (n_ent,) 数组。"""
    codes, ent_id = P["codes"], P["ent_id"]
    rows = np.flatnonzero(codes == code)
    if mask is not None:
        rows = rows[mask[ent_id[rows]]]
    out = np.zeros(P["n_ent"], dtype=dtype)
    if rows.size:
        out[ent_id[rows]] = gather(P["raw"], P["vpos"][rows],
                                   P["vlen"][rows], width, dtype)
    return out


def attr_repeat(P, code: int, width: int, dtype, mask):
    """有重复的组码（LWPOLYLINE 顶点）：返回 (值, 所属实体, 实体内序号)。"""
    codes, ent_id = P["codes"], P["ent_id"]
    rows = np.flatnonzero(codes == code)
    rows = rows[mask[ent_id[rows]]]
    if rows.size == 0:
        return np.zeros(0, dtype), np.zeros(0, np.int64), np.zeros(0, np.int64)
    eids = ent_id[rows]
    vals = gather(P["raw"], P["vpos"][rows], P["vlen"][rows], width, dtype)
    # 实体内序号：按实体切段后累计
    _, first, counts = np.unique(eids, return_index=True, return_counts=True)
    seq = np.arange(rows.size, dtype=np.int64) - np.repeat(first, counts)
    return vals, eids, seq


# ══════════════════════════════════════════════════════════════════
# 主流程
# ══════════════════════════════════════════════════════════════════

def build_file(n: int) -> Path:
    if OUT.exists() and int(OUT.stat().st_size) > 0:
        return OUT
    print(f"生成 {n:,} 实体 DXF ...")
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    for i in range(n):
        x = (i % 400) * 50.0
        y = (i // 400) * 50.0
        k = i % 4
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40))
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15)
        elif k == 2:
            m.add_arc((x + 20, y + 20), 14, 20, 250)
        else:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb")
    m.add_text("图纸标题：综合楼平面图", dxfattribs={"height": 60, "insert": (100, -300)})
    doc.saveas(str(OUT), encoding="utf-8")
    return OUT


def read_entities(P):
    """向量化读出 LINE/CIRCLE/ARC/POINT 的 AABB 与公共属性。"""
    n = P["n_ent"]
    typ = P["typ"]

    is_line = typ == b"LINE"
    is_circ = typ == b"CIRCLE"
    is_arc = typ == b"ARC"
    is_pt = typ == b"POINT"

    # ---- 公共属性（全实体） ----
    handle = attr(P, 5, 24, np.int64) if False else None
    # 句柄是十六进制字符串，保留为文本
    codes, ent_id = P["codes"], P["ent_id"]
    rows5 = np.flatnonzero(codes == 5)
    handles = np.zeros(n, dtype="S24")
    if rows5.size:
        handles[ent_id[rows5]] = gather_str(P["raw"], P["vpos"][rows5],
                                            P["vlen"][rows5], 24)
    layer = np.full(n, b"0", dtype="S32")
    rows8 = np.flatnonzero(codes == 8)
    if rows8.size:
        layer[ent_id[rows8]] = gather_str(P["raw"], P["vpos"][rows8],
                                          P["vlen"][rows8], 32)
    color = attr(P, 62, 5, np.int32)
    color[color == 0] = 256                     # 缺省 = BYLAYER
    ltype = np.zeros(n, dtype="S32")
    rows6 = np.flatnonzero(codes == 6)
    if rows6.size:
        ltype[ent_id[rows6]] = gather_str(P["raw"], P["vpos"][rows6],
                                          P["vlen"][rows6], 32)
    lw = attr(P, 370, 5, np.int32)
    lw[lw == 0] = -1

    # ---- 坐标 ----
    x10 = attr(P, 10, 26, np.float64)
    y20 = attr(P, 20, 26, np.float64)
    x11 = attr(P, 11, 26, np.float64)
    y21 = attr(P, 21, 26, np.float64)
    r40 = attr(P, 40, 26, np.float64)

    aabb = np.zeros((n, 4), dtype=np.float64)

    # LINE
    if is_line.any():
        aabb[is_line, 0] = np.minimum(x10[is_line], x11[is_line])
        aabb[is_line, 1] = np.minimum(y20[is_line], y21[is_line])
        aabb[is_line, 2] = np.maximum(x10[is_line], x11[is_line])
        aabb[is_line, 3] = np.maximum(y20[is_line], y21[is_line])

    # CIRCLE
    if is_circ.any():
        aabb[is_circ, 0] = x10[is_circ] - r40[is_circ]
        aabb[is_circ, 1] = y20[is_circ] - r40[is_circ]
        aabb[is_circ, 2] = x10[is_circ] + r40[is_circ]
        aabb[is_circ, 3] = y20[is_circ] + r40[is_circ]

    # POINT
    if is_pt.any():
        aabb[is_pt, 0] = aabb[is_pt, 2] = x10[is_pt]
        aabb[is_pt, 1] = aabb[is_pt, 3] = y20[is_pt]

    # ARC（组码 50/51 = 起止角）
    if is_arc.any():
        a0 = attr(P, 50, 26, np.float64)[is_arc]
        a1 = attr(P, 51, 26, np.float64)[is_arc]
        cx, cy, rr = x10[is_arc], y20[is_arc], r40[is_arc]
        r0 = np.radians(a0)
        r1 = np.radians(a1)
        span = (r1 - r0) % TAU
        span = np.where(span < 1e-12, TAU, span)
        xs = [cx + rr * np.cos(r0), cx + rr * np.cos(r0 + span)]
        ys = [cy + rr * np.sin(r0), cy + rr * np.sin(r0 + span)]
        for k in range(4):
            qa = k * math.pi / 2
            inside = ((qa - r0) % TAU) <= span
            xs.append(np.where(inside, cx + rr * math.cos(qa), -np.inf))
            ys.append(np.where(inside, cy + rr * math.sin(qa), np.inf))
        # 两个端点始终有效，用它们兜底
        X = np.stack(xs, axis=1)
        Y = np.stack(ys, axis=1)
        aabb[is_arc, 0] = X[:, :2].min(axis=1)
        aabb[is_arc, 2] = X[:, :2].max(axis=1)
        aabb[is_arc, 1] = Y[:, :2].min(axis=1)
        aabb[is_arc, 3] = Y[:, :2].max(axis=1)
        for k in range(4):
            qa = k * math.pi / 2
            inside = ((qa - r0) % TAU) <= span
            qx = cx + rr * math.cos(qa)
            qy = cy + rr * math.sin(qa)
            aabb[is_arc, 0] = np.where(inside, np.minimum(aabb[is_arc, 0], qx),
                                       aabb[is_arc, 0])
            aabb[is_arc, 2] = np.where(inside, np.maximum(aabb[is_arc, 2], qx),
                                       aabb[is_arc, 2])
            aabb[is_arc, 1] = np.where(inside, np.minimum(aabb[is_arc, 1], qy),
                                       aabb[is_arc, 1])
            aabb[is_arc, 3] = np.where(inside, np.maximum(aabb[is_arc, 3], qy),
                                       aabb[is_arc, 3])

    return dict(handles=handles, layer=layer, color=color, ltype=ltype, lw=lw,
                aabb=aabb, typ=typ)


def lwpoly_bbox(P, aabb):
    """LWPOLYLINE 包围盒：顶点 + 每段凸度圆弧的象限极值（向量化）。"""
    is_lwp = P["typ"] == b"LWPOLYLINE"
    if not is_lwp.any():
        return 0
    codes, ent_id = P["codes"], P["ent_id"]
    lwp_row = np.zeros(P["n_ent"], dtype=bool)
    lwp_row[np.flatnonzero(is_lwp)] = True

    # 顶点：组码 10 / 20 成对出现，按行序对应
    rows10 = np.flatnonzero((codes == 10) & lwp_row[ent_id])
    rows20 = np.flatnonzero((codes == 20) & lwp_row[ent_id])
    if rows10.size != rows20.size or rows10.size == 0:
        return -1
    xs = gather(P["raw"], P["vpos"][rows10], P["vlen"][rows10], 26, np.float64)
    ys = gather(P["raw"], P["vpos"][rows20], P["vlen"][rows20], 26, np.float64)
    vx_ent = ent_id[rows10]

    # 凸度：组码 42 属于「它前面最近的组码 10」所在顶点
    rows42 = np.flatnonzero((codes == 42) & lwp_row[ent_id])
    bulge = np.zeros(xs.size, dtype=np.float64)
    if rows42.size:
        bval = gather(P["raw"], P["vpos"][rows42], P["vlen"][rows42], 26, np.float64)
        pos = np.searchsorted(rows10, rows42, side="left") - 1
        ok = pos >= 0
        pos = pos[ok]
        bval = bval[ok]
        # 必须属于同一实体，否则说明该 42 出现在任何顶点之前（异常文件）
        same = ent_id[rows10[pos]] == ent_id[rows42[ok]]
        bulge[pos[same]] = bval[same]

    # 每实体的顶点段
    _, first, counts = np.unique(vx_ent, return_index=True, return_counts=True)
    vert_ent = vx_ent[first]
    n_vert = counts

    for e, fi, c in zip(vert_ent.tolist(), first.tolist(), counts.tolist()):
        sl = slice(fi, fi + c)
        aabb[e, 0] = xs[sl].min()
        aabb[e, 2] = xs[sl].max()
        aabb[e, 1] = ys[sl].min()
        aabb[e, 3] = ys[sl].max()

    # 段：每实体 n_vert 段（闭合）或 n_vert-1 段
    flags = attr(P, 70, 5, np.int32)[np.flatnonzero(lwp_row)]
    closed = (flags & 1).astype(bool)
    counts_seg = np.where(closed, n_vert, np.maximum(n_vert - 1, 0))
    total_seg = int(counts_seg.sum())
    if total_seg == 0:
        return int(n_vert.size)

    seg_owner = np.repeat(np.arange(n_vert.size), counts_seg)
    offs = np.cumsum(counts_seg) - counts_seg
    local = np.arange(total_seg) - np.repeat(offs, counts_seg)
    seg_start = first[seg_owner] + local
    seg_end = first[seg_owner] + (local + 1) % n_vert[seg_owner]
    b = bulge[seg_start]
    active = np.abs(b) >= 1e-12
    if not active.any():
        return int(n_vert.size)

    si, ei = seg_start[active], seg_end[active]
    bb, owner = b[active], seg_owner[active]
    x0, y0 = xs[si], ys[si]
    x1, y1 = xs[ei], ys[ei]
    dx, dy = x1 - x0, y1 - y0
    chord = np.hypot(dx, dy)
    ok = chord >= 1e-12
    if not ok.all():
        si, ei, bb, owner = si[ok], ei[ok], bb[ok], owner[ok]
        x0, y0, x1, y1 = x0[ok], y0[ok], x1[ok], y1[ok]
        dx, dy, chord = dx[ok], dy[ok], chord[ok]
    if bb.size == 0:
        return int(n_vert.size)

    ab = np.abs(bb)
    r = chord * (1.0 + bb * bb) / (4.0 * ab)
    offset = chord * (1.0 - bb * bb) / (4.0 * bb)
    nx, ny = -dy / chord, dx / chord
    cx = (x0 + x1) * 0.5 + nx * offset
    cy = (y0 + y1) * 0.5 + ny * offset
    a0 = np.arctan2(y0 - cy, x0 - cx)
    a1 = np.arctan2(y1 - cy, x1 - cx)
    pos = bb > 0
    span = np.where(pos, (a1 - a0) % TAU, -((a0 - a1) % TAU))
    span = np.where(np.abs(span) < 1e-12, np.where(pos, TAU, -TAU), span)
    aspan = np.abs(span)

    bx0 = np.minimum(x0, x1)
    bx1 = np.maximum(x0, x1)
    by0 = np.minimum(y0, y1)
    by1 = np.maximum(y0, y1)

    for k in range(4):
        qa = k * math.pi / 2
        d = np.where(pos, (qa - a0) % TAU, (a0 - qa) % TAU)
        inside = d <= aspan
        qx = cx + r * math.cos(qa)
        qy = cy + r * math.sin(qa)
        bx0 = np.where(inside, np.minimum(bx0, qx), bx0)
        bx1 = np.where(inside, np.maximum(bx1, qx), bx1)
        by0 = np.where(inside, np.minimum(by0, qy), by0)
        by1 = np.where(inside, np.maximum(by1, qy), by1)

    # 按实体归并（np.minimum.at 处理一个实体多段）
    # owner 是"唯一实体列表中的位置"，必须映射回全局实体号再写入
    owner_global = vert_ent[owner]
    np.minimum.at(aabb[:, 0], owner_global, bx0)
    np.minimum.at(aabb[:, 1], owner_global, by0)
    np.maximum.at(aabb[:, 2], owner_global, bx1)
    np.maximum.at(aabb[:, 3], owner_global, by1)
    return int(n_vert.size)


def text_bbox_pass(P, aabb):
    """TEXT / MTEXT / ATTRIB 包围盒。

    文本在真实图纸里占极少（本图 100k 里 1 个），因此走
    `app.kernel.aabb` 的标量实现即可，不为它做向量化：
    向量化复杂度远高于收益，且中文宽度表极易算错。
    即使 10k 文本的图，约 50ms，仍可接受。
    """
    from app.kernel.aabb import text_bbox, mtext_bbox

    is_txt = P["typ"] == b"TEXT"
    is_mtxt = P["typ"] == b"MTEXT"
    is_attr = P["typ"] == b"ATTRIB"
    sel = is_txt | is_mtxt | is_attr
    if not sel.any():
        return 0

    codes, ent_id = P["codes"], P["ent_id"]
    row_sel = np.zeros(P["n_ent"], dtype=bool)
    row_sel[np.flatnonzero(sel)] = True

    # 文本内容：TEXT/ATTRIB 用组码 1，MTEXT 用 1 与 3（分段）
    rows_v = np.flatnonzero(row_sel[ent_id] & np.isin(codes, (1, 3)))
    texts: dict[int, str] = {}
    if rows_v.size:
        vals = gather_str(P["raw"], P["vpos"][rows_v], P["vlen"][rows_v], 512)
        for e, v in zip(ent_id[rows_v].tolist(), vals.tolist()):
            s = v.decode("utf-8", "replace")
            texts[e] = texts.get(e, "") + s

    h40 = attr(P, 40, 26, np.float64)
    h41 = attr(P, 41, 26, np.float64)
    ix = attr(P, 10, 26, np.float64)
    iy = attr(P, 20, 26, np.float64)
    rot = attr(P, 50, 26, np.float64)
    halign = attr(P, 72, 5, np.int32)
    valign = attr(P, 73, 5, np.int32)
    attach = attr(P, 71, 5, np.int32)

    n = 0
    for e in np.flatnonzero(sel).tolist():
        s = texts.get(e, "")
        ins = (ix[e], iy[e])
        if is_txt[e] or is_attr[e]:
            h = abs(h40[e]) if h40[e] else 2.5
            box = text_bbox(s, ins, h, rot[e], int(halign[e]), int(valign[e]))
        else:
            h = abs(h41[e]) if h41[e] else (abs(h40[e]) if h40[e] else 2.5)
            a = int(attach[e])
            box = mtext_bbox(s, ins, h, rot[e], a if 1 <= a <= 9 else 1)
        aabb[e] = box
        n += 1
    return n


if __name__ == "__main__":
    print("=" * 78)
    build_file(N)
    print(f"文件 {OUT.stat().st_size/1e6:.1f} MB")
    print("=" * 78)

    t0 = time.perf_counter()
    P = parse_section(OUT)
    t_parse = (time.perf_counter() - t0) * 1000
    print(f"词法+语法              {t_parse:8.0f} ms   实体 {P['n_ent']:,}")
    for k, v in P["T"].items():
        print(f"    {k:12s} {v:8.0f} ms")

    t0 = time.perf_counter()
    R = read_entities(P)
    t_read = (time.perf_counter() - t0) * 1000
    print(f"属性 + AABB（向量化）   {t_read:8.0f} ms")

    t0 = time.perf_counter()
    nl = lwpoly_bbox(P, R["aabb"])
    t_lwp = (time.perf_counter() - t0) * 1000
    print(f"LWPOLYLINE 包围盒       {t_lwp:8.0f} ms   {nl:,} 个")

    t0 = time.perf_counter()
    nt = text_bbox_pass(P, R["aabb"])
    t_txt = (time.perf_counter() - t0) * 1000
    print(f"文字包围盒             {t_txt:8.0f} ms   {nt:,} 个")

    print(f"\n自研合计                {t_parse+t_read+t_lwp+t_txt:8.0f} ms")

    # ---------------- 与 ezdxf 对照 ----------------
    print()
    print("=" * 78)
    print("与 ezdxf 逐实体对照")
    print("=" * 78)
    t0 = time.perf_counter()
    doc = ezdxf.readfile(str(OUT))
    print(f"ezdxf.readfile          {(time.perf_counter()-t0)*1000:8.0f} ms")

    from app.kernel.aabb import aabb_with_fallback
    msp = doc.modelspace()
    ref = []
    for ent in msp:
        b = aabb_with_fallback(ent) if hasattr(__import__("app.kernel.aabb", fromlist=["x"]), "aabb_with_fallback") else None
        ref.append(b)

    from app.kernel.aabb import aabb_with_fallback as ab
    ref = [ab(e) for e in msp]
    refa = np.array([(np.nan,) * 4 if b is None else b for b in ref], dtype=np.float64)

    # 对齐：ezdxf 与自研的实体顺序一致（都按文件顺序）
    n_cmp = min(len(refa), R["aabb"].shape[0])
    mine = R["aabb"][:n_cmp]
    theirs = refa[:n_cmp]
    both = np.isfinite(theirs).all(axis=1) & np.isfinite(mine).all(axis=1)
    diff = np.abs(mine[both] - theirs[both])
    print(f"可比实体 {int(both.sum()):,}")
    print(f"最大绝对误差 {diff.max():.6g}   平均 {diff.mean():.6g}")
    bad = np.flatnonzero((diff > 1e-6).any(axis=1))
    print(f"超差实体 {bad.size:,}")
    if bad.size:
        idx = int(bad[0])
        e = msp[int(np.flatnonzero(both)[idx])]
        print(f"  首个超差：{e.dxftype()}  自研 {mine[both][idx]}  ezdxf {theirs[both][idx]}")

    # 类型一致
    types_match = (R["typ"][:n_cmp].astype(str) == np.array([e.dxftype() for e in msp][:n_cmp])).sum()
    print(f"类型一致 {types_match:,}/{n_cmp:,}")

    OUT.unlink(missing_ok=True)
