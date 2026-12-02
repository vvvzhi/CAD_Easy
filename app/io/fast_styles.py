"""从原始 DXF 字节解析 STYLE（文字样式）表。

═══ 为什么必须读 ═══

TEXT/MTEXT 的组码 7 指向一个 STYLE，STYLE 的组码 3/4 指定主字体与
大字体文件。不读它就没法按图纸指定的字体渲染 —— 当前所有文字一律
用 Segoe UI，中文图纸里的宋体/黑体/仿宋全部丢失字形特征。

═══ 为什么标量解析 ═══

STYLE 记录数量是「个位到十位」，与实体数无关。与 `fast_layers` 一样
只扫 `AcDbTextStyleTableRecord` 标记附近，<1ms，不值得向量化。

═══ 结构 ═══
    TABLE / 2=STYLE ...
      STYLE / 5=句柄 / 100=AcDbTextStyleTableRecord
            / 2=名字 / 70=标志 / 40=固定字高 / 41=宽度比例
            / 50=倾斜角 / 71=方向 / 42=最后字高 / 3=主字体 / 4=大字体
      ...
    ENDTAB
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass(slots=True)
class StyleRec:
    name: str
    font: str = ""          # 组码 3：主字体（含扩展名）
    bigfont: str = ""       # 组码 4：大字体（CJK）
    fixed_height: float = 0.0
    width_factor: float = 1.0
    oblique: float = 0.0


@dataclass(slots=True)
class StyleTableData:
    styles: dict[str, StyleRec] = field(default_factory=dict)
    current: str = "Standard"   # HEADER $TEXTSTYLE


#: HEADER 里的 `$TEXTSTYLE`（组码 7 跟样式名）
_TEXTSTYLE_RE = __import__("re").compile(
    rb"\$TEXTSTYLE\r?\n\s*7\r?\n([^\r\n]*)")


def parse_styles(raw) -> StyleTableData:
    """从原始字节（np.uint8 数组或 bytes）里扫出 STYLE 表。"""
    buf = raw.tobytes() if hasattr(raw, "tobytes") else bytes(raw)
    out = StyleTableData()

    m = _TEXTSTYLE_RE.search(buf)
    if m is not None:
        out.current = m.group(1).decode("utf-8", "replace").strip()

    key = b"AcDbTextStyleTableRecord"
    pos = 0
    while True:
        i = buf.find(key, pos)
        if i < 0:
            break
        pos = i + len(key)
        # 解析标记之后的标签，直到下一条 0 组码。
        chunk = buf[i:i + 900]
        lines = chunk.split(b"\n")
        rec = StyleRec(name="")
        k = 0
        while k + 1 < len(lines):
            try:
                code = int(lines[k].strip())
            except ValueError:
                k += 1
                continue
            if code == 0:
                break
            val = lines[k + 1].rstrip(b"\r").decode("utf-8", "replace")
            k += 2
            if code == 2 and not rec.name:
                rec.name = val
            elif code == 3:
                rec.font = val
            elif code == 4:
                rec.bigfont = val
            elif code == 40:
                try:
                    rec.fixed_height = float(val)
                except ValueError:
                    pass
            elif code == 41:
                try:
                    rec.width_factor = float(val)
                except ValueError:
                    pass
            elif code == 50:
                try:
                    rec.oblique = float(val)
                except ValueError:
                    pass
        if not rec.name:
            continue
        # 同名 STYLE 只留最后一条（与 ezdxf 的 dict 语义一致）
        out.styles[rec.name] = rec
    return out


def parse_entity_styles(F, raw) -> dict[str, str]:
    """句柄 → 文字样式名（只含写了组码 7 的 TEXT/MTEXT/ATTRIB）。

    ═══ 为什么单独扫而不给 `FastEntities` 加列 ═══

    加一列要同步改 `EditTable._COLUMNS`、`delta._truncate` 的截断清单、
    `_append_rows` 的列拼接、`fast_write` 的追加序列化 —— 四处漏一处
    就是「列长不一致 → 后面所有实体读到别人的属性」。字体解析只是
    渲染的锦上添花，不值得动编辑链路。这里从 `DxfSource.eb0/eb1` 的
    实体区间里扫组码 5/7，得到 `{handle: style}`，只读、不影响任何
    编辑/保存路径。新增的文字实体不在字典里，渲染按默认字体处理
    （与当前行为一致）。

    `raw` 可直接传 `F.raw`（np.uint8），避免二次读盘。
    """
    src = getattr(F, "src", None)
    if src is None or raw is None:
        return {}
    eb0 = src.eb0
    eb1 = src.eb1
    n = min(len(eb0), len(eb1), len(F)) if F is not None else min(len(eb0), len(eb1))
    out: dict[str, str] = {}
    types = getattr(F, "types", None)
    # ═══ 先向量化筛出文字行，再进 Python 循环（P-6） ═══
    # 原先 `for k in range(n)` 对全部 200k 行都 `types[k].decode()` 一次
    # 只为判断「是不是 TEXT」——实测 113ms，其中 96% 花在这 200k 次
    # 单元素解码上。施工图里文字通常只占几个百分点。
    #
    # 用三条直接比较而不是 `np.isin`：`isin` 会先排序/建哈希表，
    # 200k×16 字节实测 20ms，三次 `==` 只要 1.2ms。
    if types is not None and n:
        tt = types[:n]
        txt = (tt == b"TEXT") | (tt == b"MTEXT") | (tt == b"ATTRIB")
        candidates = np.flatnonzero(txt).tolist()
    else:
        candidates = list(range(n))
    if not candidates:
        # 整张图没有文字实体：连 29MB 的 `tobytes()` 都不必付。
        return {}
    buf = raw.tobytes() if hasattr(raw, "tobytes") else bytes(raw)
    for k in candidates:
        block = buf[int(eb0[k]):int(eb1[k])]
        if b"\n  7\n" not in block and b"\r\n  7\r\n" not in block:
            continue
        handle = ""
        style = ""
        lines = block.split(b"\n")
        i = 0
        while i + 1 < len(lines):
            try:
                code = int(lines[i].strip())
            except ValueError:
                i += 1
                continue
            val = lines[i + 1].rstrip(b"\r").decode("utf-8", "replace")
            i += 2
            if code == 5 and not handle:
                handle = val.strip()
            elif code == 7 and not style:
                style = val.strip()
            if handle and style:
                break
        if handle and style:
            out[handle] = style
    return out
