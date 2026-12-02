"""图层表的**字节级**增量写出（增量保存用）。

═══ 为什么图层修改必须在这里单独处理 ═══

增量保存（`fast_write.save_dxf`）只重写 ENTITIES 段的实体字节 ——
小小改动只做组码替换，未涉及的字节零拷贝。图层表在 `TABLES` 段，
根本不在它的视野里。于是「在图层管理器里关掉一个图层 → 保存 → 重开」
会得到原始状态：屏幕上变了、文件没变，而且保存全程无报错。

这是本项目第三次遇到同一类失败（前两次：块基点、空 ENTITIES 段）。
共同点是「UI 改了某个不在增量路径上的东西」，所以修法也必须落在
**字节层**：按 LAYER 记录的字节区间做组码替换，其余字节照旧拷贝。

═══ 三个必须处理的位置 ═══

    ① LAYER 记录本体（`0 LAYER … 2 名字 … 62 颜色 … 70 标志`）
    ② `$CLAYER` 头变量（当前图层；`3DVIEW` 之外唯一的全局图层状态）
    ③ 新增图层：往 LAYER 表的 `ENDTAB` 之前插一条完整记录

`< 图层的 `390` 句柄指向 `<ACAD_LAYERSTATES>` 之类的对象，这些东西
一律不动 —— 我们只改「用户能看见并操作的那几个组码」。
"""

from __future__ import annotations

import re

import numpy as np

from .fast_write import WriteError, _code_row_start, patch_tags

#: `LAYER` 表里 `AcDbLayerTableRecord` 之后能出现、且我们需要改的组码：
#:   2   图层名
#:   62  ACI 颜色（负 = 图层关闭）
#:   70  标志（1/2 = 冻结，4 = 锁定）
#:   6   线型
#:   370 线宽
#:   420 真彩色（32 位 0xRRGGBB）
_EDITABLE = {2, 62, 70, 6, 370, 420}

_KEY = b"AcDbLayerTableRecord"
_TABLE = b"  0\r\nTABLE\r\n  2\r\nLAYER"
_TABLE_LF = b"\n  0\nTABLE\n  2\nLAYER"


def _find_all(buf: bytes, needle: bytes) -> list[int]:
    out = []
    pos = 0
    while True:
        i = buf.find(needle, pos)
        if i < 0:
            return out
        out.append(i)
        pos = i + 1


def _layer_records(buf: bytes) -> dict[str, tuple[int, int]]:
    """名字 → (记录起, 记录止)。跨度含开头的 ``0 / LAYER`` 两行。

    ═══ 为什么从 `AcDbLayerTableRecord` 往回退 ═══
    图层记录只有唯一一次 ``0`` 组码（`0 / LAYER`），但**块记录**的
    `BLOCK` 也有 `AcDbLayerTableRecord` 之外的 `100` 组 —— 直接按
    ``0`` 数会误伤。以 `AcDbLayerTableRecord` 为锚点，往回找最近的
    ``0`` 组码行，才是最稳的定位方式。
    """
    out: dict[str, tuple[int, int]] = {}
    starts = _find_all(buf, _KEY)
    for k, at in enumerate(starts):
        rec0 = buf.rfind(b"\r\n  0\r\n", 0, at)
        step = 7
        if rec0 < 0:
            rec0 = buf.rfind(b"\n  0\n", 0, at)
            step = 5
        if rec0 < 0:
            continue
        rec0 += step - 5                     # 指向 "  0\r\n" 的 ' ' 处
        end = (starts[k + 1] if k + 1 < len(starts) else len(buf))
        nxt = buf.find(b"\r\n  0\r\n", at, end)
        if nxt < 0:
            nxt = buf.find(b"\n  0\n", at, end)
        rec1 = nxt if nxt >= 0 else end
        block = buf[rec0:rec1]
        name = _name_of(block)
        if name is None:
            continue
        out[name] = (rec0, rec1)
    return out


def _name_of(block: bytes) -> str | None:
    """从记录字节里取组码 2（图层名）。"""
    lines = block.splitlines()
    for i in range(0, len(lines) - 1):
        try:
            code = int(lines[i].strip())
        except ValueError:
            continue
        if code == 2:
            return lines[i + 1].decode("utf-8", "replace").strip()
    return None


def _layer_record_bytes(rec, handle: int) -> bytes:
    """构造一条新的 LAYER 记录文本（R2000+ 完整版）。

    ═══ 为什么写全 `100` 子类标记 ═══
    与 INSERT 的历史教训同源：ODA 对缺失的 `100` 标记不报错，而是
    静默改写或丢弃。LAYER 表条目在所有 R2000+ 文件里都带
    `AcDbSymbolTableRecord` + `AcDbLayerTableRecord`，照抄即可。
    """
    color = int(getattr(rec, "color", 7) or 7)
    if color <= 0:
        color = 7
    if not getattr(rec, "on", True):
        color = -color
    flags = 0
    if getattr(rec, "frozen", False):
        flags |= 1
    if getattr(rec, "locked", False):
        flags |= 4
    ltype = getattr(rec, "linetype", None) or "Continuous"
    lw = int(getattr(rec, "lineweight", -3))
    parts = [
        b"  0\r\nLAYER\r\n",
        b"  5\r\n%X\r\n" % handle,
        b"330\r\n1\r\n",
        b"100\r\nAcDbSymbolTableRecord\r\n",
        b"100\r\nAcDbLayerTableRecord\r\n",
        b"  2\r\n" + str(rec.name).encode("utf-8") + b"\r\n",
        b" 70\r\n%d\r\n" % flags,
        b" 62\r\n%d\r\n" % color,
        b"  6\r\n" + str(ltype).encode("utf-8") + b"\r\n",
        b"370\r\n%d\r\n" % lw,
    ]
    tc = getattr(rec, "true_color", None)
    if tc:
        parts.append(b"420\r\n%d\r\n" % ((tc[0] << 16) | (tc[1] << 8) | tc[2]))
    return b"".join(parts)


def _existing_values(block: bytes) -> dict:
    """读出一条既有 LAYER 记录里我们关心的组码当前值。"""
    from .fast_write import split_tags

    out: dict = {}
    for code, _cline, vline in split_tags(block):
        if code not in _EDITABLE:
            continue
        text = vline.decode("utf-8", "replace").strip()
        if code in (2, 6):
            out[code] = text
        else:
            try:
                out[code] = int(text)
            except ValueError:
                continue
    # 62 的负号表达「关闭」，与 70 的冻结位分开存；比较时也要按同一口径
    return out


def _values_for(rec) -> dict:
    """把 `LayerState` 折成 patch_tags 的键值（只含**需要改**的组码）。"""
    color = int(getattr(rec, "color", 7) or 7)
    if color <= 0:
        color = 7
    if not getattr(rec, "on", True):
        color = -color
    flags = 0
    if getattr(rec, "frozen", False):
        flags |= 1
    if getattr(rec, "locked", False):
        flags |= 4
    vals: dict = {62: color, 70: flags}
    ltype = getattr(rec, "linetype", None)
    if ltype:
        vals[6] = str(ltype)
    lw = getattr(rec, "lineweight", None)
    if lw is not None:
        vals[370] = int(lw)
    tc = getattr(rec, "true_color", None)
    if tc:
        vals[420] = (tc[0] << 16) | (tc[1] << 8) | tc[2]
    return vals


def patch_layer_table(raw: bytes, layers, *, handle_base: int = 0x7FFE0000,
                      new_layers: dict | None = None,
                      current: str | None = None) -> bytes:
    """按新的图层状态重写 TABLES 段里的 LAYER 记录。

    Args:
        raw:        源文件全部字节
        layers:     `{名字: LayerState}`（**全部**图层，未列出的保持原样）
        new_layers: `{名字: LayerState}` 需要**新增**的图层
        current:    新的当前图层名（写进 `$CLAYER`）

    返回新字节。找不到 LAYER 表就抛 `WriteError` —— 宁可退回完整保存，
    也不写出一个「图层改了但没存」的文件。
    """
    tbl = raw.find(_TABLE)
    if tbl < 0:
        tbl = raw.find(_TABLE_LF)
    if tbl < 0:
        raise WriteError("找不到 LAYER 表，无法写入图层改动")

    out = raw
    recs = _layer_records(out)

    # ---------- ① 既有记录：逐个组码替换 ----------
    # 从后往前替换，偏移才不会被前面的改动挤歪。
    edits: list[tuple[int, int, bytes]] = []
    for name, (b0, b1) in recs.items():
        rec = (layers or {}).get(name)
        if rec is None:
            continue
        block = out[b0:b1]
        cur = _existing_values(block)
        # ═══ 只写真正变了的组码 ═══
        # 无条件把 62/70/6/370 全部重写看起来「更保险」，实际有两个害处：
        #   ① 连没动过的图层也被改字节 → 增量保存退化成「全表重写」，
        #      零拷贝的承诺就没了；
        #   ② 大小写/缺省写法被统一（`Continuous` → `CONTINUOUS`），
        #      对未修改的图层来说是无谓的差异，也让「保存后文件不变」
        #      这类断言失败。
        vals = {c: v for c, v in _values_for(rec).items()
                if _norm(c, cur.get(c, _MISSING)) != _norm(c, v)}
        if not vals:
            continue
        new_block = patch_tags(block, vals)
        if new_block != block:
            edits.append((b0, b1, new_block))
    for b0, b1, nb in sorted(edits, reverse=True):
        out = out[:b0] + nb + out[b1:]

    # 重新定位（上面的替换改了偏移）
    recs = _layer_records(out)

    # ---------- ② 新增图层：插到 ENDTAB 之前 ----------
    if new_layers:
        endtab = _layer_endtab(out, tbl)
        if endtab < 0:
            raise WriteError("找不到 LAYER 表的 ENDTAB，无法新增图层")
        chunks = []
        hb = handle_base
        for i, (nm, rec) in enumerate(sorted(new_layers.items())):
            if nm in recs:
                continue                    # 已存在，不重复定义
            rec.name = nm
            chunks.append(_layer_record_bytes(rec, hb + (i + 1) * 0x10))
        if chunks:
            ins = _code_row_start(out, endtab)
            payload = b"".join(chunks)
            out = out[:ins] + payload + out[ins:]

    # ---------- ③ $CLAYER ----------
    if current:
        out = _patch_clayer(out, current)
    return out


_MISSING = object()


def _norm(code: int, v) -> object:
    """比较用的归一化：文字类忽略大小写，数值统一成 int，缺失单独标记。"""
    if v is _MISSING:
        return _MISSING
    if code in (2, 6):
        return str(v).strip().upper()
    try:
        return int(v)
    except (TypeError, ValueError):
        return v


def _layer_endtab(buf: bytes, tbl_hint: int) -> int:
    """LAYER 表自己的 ENDTAB（不是后面 STYLE 表的）。"""
    i = buf.find(b"  0\r\nENDTAB", tbl_hint if tbl_hint >= 0 else 0)
    if i < 0:
        i = buf.find(b"\n  0\nENDTAB", tbl_hint if tbl_hint >= 0 else 0)
    return i


#: 注意：raw bytes 里写 ``\$`` 才是「字面美元符」。写成 ``\\$`` 会变成
#: 「反斜杠 + 行尾锚点」，永远匹配不到 —— 这个错误不会有任何报错，
#: 只是 `$CLAYER` 静默不生效（实测：新增图层成功，当前图层仍是 0）。
_HEADER_CLAYER = re.compile(rb"(\$CLAYER\r?\n\s*8\r?\n)([^\r\n]*)")


def _patch_clayer(buf: bytes, name: str) -> bytes:
    """改 `$CLAYER`。找不到就**不插** —— 缺这个头变量只会让 AutoCAD
    用缺省图层 0，不会坏文件；而插错位置会破坏 HEADER 段。
    """
    m = _HEADER_CLAYER.search(buf)
    if m is None:
        return buf
    return buf[:m.start(2)] + name.encode("utf-8") + buf[m.end(2):]
