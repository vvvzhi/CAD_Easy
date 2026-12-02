"""原型：绕过 ezdxf 对象构造，用 numpy 直接从 DXF 标签流读出实体。

背景（tests/_probe_ezdxf_profile.py 实测 50k 实体）：
    ezdxf.readfile 的时间 100% 花在通用标签机制上：
        tag_compiler      33%
        ExtendedTags 切子类 16%
        Tag 对象构造       数百万次
    这些都不是可调参绕过的热点。

本原型只做「打开后立刻需要的东西」：
    句柄 / 类型 / 图层 / 颜色 / 线型 / 线宽 / 几何参数 / 包围盒

不做：块展开、XData、代理图形、样式表（仍交给 ezdxf 按需处理）。

判定标准：**与 ezdxf 结果逐字段一致**，然后看快多少。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

import ezdxf
from app.kernel.aabb import arc_bbox, lwpolyline_bbox, text_bbox

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_fast.dxf")
N = int(sys.argv[1]) if len(sys.argv) > 1 else 100_000


# ══════════════════════════════════════════════════════════════════
# 词法层：一次扫出所有行的边界
# ══════════════════════════════════════════════════════════════════

def tokenize(path: Path):
    raw = np.fromfile(path, dtype=np.uint8)
    nl = np.flatnonzero(raw == 0x0A)
    if nl.size == 0:
        raise ValueError("不是 ASCII DXF")
    starts = np.empty(nl.size + 1, dtype=np.int64)
    starts[0] = 0
    starts[1:] = nl + 1
    lens = np.empty_like(starts)
    lens[:-1] = nl
    lens[-1] = raw.size
    # 去掉行尾 \r
    cr = (lens > 0) & (starts < raw.size)
    last = np.clip(starts + lens - 1, 0, raw.size - 1)
    has_cr = cr & (raw[last] == 0x0D)
    lens = np.where(has_cr, lens - 1, lens)
    lens[-1] = max(0, lens[-1])
    # 结构上 DXF 是严格的 (码行, 值行) 对
    n_pairs = (starts.size - 1) // 2
    code_pos = starts[0:2 * n_pairs:2]
    code_len = lens[0:2 * n_pairs:2]
    val_pos = starts[1:2 * n_pairs:2]
    val_len = lens[1:2 * n_pairs:2]
    return raw, code_pos, code_len, val_pos, val_len


def gather_fixed(raw, starts, lens, width: int, dtype):
    """把变长字节切片汇总成定宽数组再一次性转换（核心原语）。"""
    n = starts.size
    buf = np.full((n, width), 0x20, dtype=np.uint8)
    if n:
        cols = np.arange(width, dtype=np.int64)[None, :]
        idx = starts[:, None] + cols
        np.clip(idx, 0, raw.size - 1, out=idx)
        valid = cols < lens[:, None]
        np.copyto(buf, np.where(valid, raw[idx], 0x20))
    s = np.frombuffer(buf.tobytes(), dtype=f"S{width}")
    return s.astype(dtype)


def gather_text(raw, starts, lens, width: int) -> np.ndarray:
    n = starts.size
    buf = np.full((n, width), 0x20, dtype=np.uint8)
    if n:
        cols = np.arange(width, dtype=np.int64)[None, :]
        idx = starts[:, None] + cols
        np.clip(idx, 0, raw.size - 1, out=idx)
        valid = cols < lens[:, None]
        np.copyto(buf, np.where(valid, raw[idx], 0x20))
    return np.frombuffer(buf.tobytes(), dtype=f"S{width}").copy()


# ══════════════════════════════════════════════════════════════════
# 语法层：定位 ENTITIES 段，切出实体边界
# ══════════════════════════════════════════════════════════════════

def parse(path: Path):
    t = {}
    t0 = time.perf_counter()
    raw, cpos, clen, vpos, vlen = tokenize(path)
    t["tokenize"] = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    codes = gather_fixed(raw, cpos, clen, 6, np.int32)
    t["codes"] = (time.perf_counter() - t0) * 1000

    # 找 ENTITIES 段：code 0 == SECTION 的下一条 code 2 == 'ENTITIES'
    t0 = time.perf_counter()
    sec = np.flatnonzero(codes == 0)
    names_at = sec + 1
    names_at = names_at[names_at < codes.size]
    is_sec = codes[names_at] == 2
    sec = sec[is_sec]
    names_at = names_at[is_sec]
    if sec.size == 0:
        raise ValueError("没有 SECTION")
    # ENTITIES 值只有几个字符，定宽 10 足够（不会越过行尾）
    nm = gather_text(raw, vpos[names_at], vlen[names_at], 10)
    nm = np.char.strip(nm)
    pick = np.flatnonzero(nm == b"ENTITIES")
    if pick.size == 0:
        raise ValueError("没有 ENTITIES 段")
    s = int(sec[pick[-1]]) + 2
    # 段尾：下一条 code 0 == ENDSEC
    tail = np.flatnonzero(codes[s:] == 0)
    e = s + int(tail[0]) if tail.size else int(codes.size)
    t["section"] = (time.perf_counter() - t0) * 1000

    t0 = time.perf_counter()
    sc = codes[s:e]
    is_zero = sc == 0
    ent_id = np.cumsum(is_zero) - 1          # 每个标签行属于第几个实体
    n_ent = int(ent_id[-1]) + 1 if ent_id.size else 0
    first_rows = s + np.flatnonzero(is_zero)
    typ = gather_text(raw, vpos[first_rows], vlen[first_rows], 16)
    typ = np.char.strip(typ)
    t["split"] = (time.perf_counter() - t0) * 1000

    return dict(raw=raw, codes=sc, cpos=cpos[s:e], vpos=vpos[s:e],
                vlen=vlen[s:e], ent_id=ent_id, n_ent=n_ent, typ=typ,
                timing=t)


def col(raw, vpos, vlen, rows, width, dtype):
    return gather_fixed(raw, vpos[rows], vlen[rows], width, dtype)


def tcol(raw, vpos, vlen, rows, width=64):
    return np.char.strip(gather_text(raw, vpos[rows], vlen[rows], width))


def parse_entities(P):
    t0 = time.perf_counter()
    raw, codes, vpos, vlen = P["raw"], P["codes"], P["vpos"], P["vlen"]
    ent_id, typ, n = P["ent_id"], P["typ"], P["n_ent"]

    is_line = typ == b"LINE"
    is_circ = typ == b"CIRCLE"
    is_arc = typ == b"ARC"
    is_pt = typ == b"POINT"
    is_lwp = typ == b"LWPOLYLINE"
    is_txt = typ == b"TEXT"

    # ---- 公共属性 ----
    out = {}
    out["handle"] = tcol(raw, vpos, vlen, np.flatnonzero(codes == 5), 24)
    raise RuntimeError("占位：下面换成带 owner 的聚集")

if __name__ == "__main__":
    print("该文件为分步原型，见 _probe_fastreader2.py")
