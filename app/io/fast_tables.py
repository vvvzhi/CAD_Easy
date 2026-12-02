"""TABLES 段的图层表解析（标量，只几十条记录）。

═══ 为什么必须读 ═══
不读 TABLES 时图层颜色只能退回默认，实测会导致整张图的颜色错：
    样图里「轮廓」层是红色（ACI 1）、「中心线」是绿色（ACI 3），
    不读则全部按 ACI 7 画成白色 → 渲染 MAE 28.2、105 万像素差异。

图层/线型记录数量是「十位到百位」，与实体数无关，
因此标量解析即可（<1ms），不值得为它做向量化。

═══ 结构 ═══
    TABLE / 2=LAYER ... / 70=记录数
      LAYER / 5=句柄 / 100=AcDbLayerTableRecord / 2=名字 / 70=标志
            / 62=颜色(负=关闭) / 6=线型 / 370=线宽 / 420=真彩色
      ...
    ENDTAB

标志 70 的位：1=冻结，2=冻结（旧版），4=锁定
颜色 62 为负表示图层关闭（取绝对值才是颜色）
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class LayerRec:
    name: str
    color: int = 7
    linetype: str = "Continuous"
    lineweight: int = -3
    on: bool = True
    frozen: bool = False
    locked: bool = False
    true_color: tuple[int, int, int] | None = None


@dataclass(slots=True)
class LayerTableData:
    layers: dict[str, LayerRec] = field(default_factory=dict)
    current: str = "0"


#: HEADER 里的 `$CLAYER`（组码 8 跟一个图层名）。
#: 写成 ``\$`` 才是字面美元符；写成 ``\\$`` 会变成「反斜杠 + 行尾锚点」，
#: 永远匹配不到且不报错 —— 这个坑已经在 `fast_layers` 里踩过一次。
_CLAYER_RE = __import__("re").compile(
    rb"\$CLAYER\r?\n\s*8\r?\n([^\r\n]*)")


def parse_layers(raw) -> LayerTableData:
    """从原始字节里扫出 TABLES/LAYER 记录。

    `raw` 是 np.uint8 数组。用 Python 逐行扫描整份文件太慢（15MB），
    因此只扫 TABLES 段：先按字节找 b"AcDbLayerTableRecord"，
    再在其附近回溯取名、向后取属性。
    """
    buf = raw.tobytes()
    out = LayerTableData()

    # 只在 TABLE 段范围内工作：定位最后一个 LAYER 表
    key = b"AcDbLayerTableRecord"
    pos = 0
    starts = []
    while True:
        i = buf.find(key, pos)
        if i < 0:
            break
        starts.append(i)
        pos = i + 1
    if not starts:
        return out

    def tags_after(idx: int, span: int = 900) -> list[tuple[int, str]]:
        """解析 idx 之后 span 字节内的标签（直到下一条 0 组码）。"""
        chunk = buf[idx:idx + span]
        lines = chunk.split(b"\n")
        vals: list[tuple[int, str]] = []
        k = 0
        while k + 1 < len(lines):
            code_s = lines[k].strip()
            try:
                code = int(code_s)
            except ValueError:
                k += 1
                continue
            v = lines[k + 1].rstrip(b"\r")
            vals.append((code, v.decode("utf-8", "replace")))
            if code == 0:
                break                       # 到下一记录即止
            k += 2
        return vals

    # `$CLAYER`（当前图层）在 HEADER 段，不在这里的 LAYER 记录里。
    # ═══ 为什么必须读 ═══
    # 不读时重新打开文件一律显示「当前图层 = 0」—— 用户明明把当前图层
    # 切到了「标注」，保存、重开又回到 0，下一条线画错图层。文件本身
    # 是对的（`$CLAYER` 已写出），只是读侧漏了，所以问题只在「保存后
    # 立刻重开」时暴露。
    m = _CLAYER_RE.search(buf)
    if m is not None:
        out.current = m.group(1).decode("utf-8", "replace").strip()

    for st in starts:
        # AcDbLayerTableRecord 之后的组码依次是：
        #   2=名字  70=标志  62=颜色  6=线型  370=线宽  390/347=句柄  420=真彩色
        # 必须先取名再取属性，且不能越过后面的 0 组码（否则读到下一个图层）。
        rec = LayerRec(name="")
        for code, val in tags_after(st, 600):
            if code == 0:
                break
            if code == 2 and not rec.name:
                rec.name = val
            elif code == 62:
                try:
                    c = int(val)
                except ValueError:
                    continue
                # 62 为负表示图层关闭；颜色取绝对值
                if c < 0:
                    rec.on = False
                    c = -c
                rec.color = c
            elif code == 6:
                rec.linetype = val
            elif code == 370:
                try:
                    rec.lineweight = int(val)
                except ValueError:
                    pass
            elif code == 420:
                try:
                    tc = int(val)
                    rec.true_color = ((tc >> 16) & 255, (tc >> 8) & 255, tc & 255)
                except ValueError:
                    pass
            elif code == 70:
                try:
                    f = int(val)
                except ValueError:
                    continue
                rec.frozen = bool(f & 3)
                rec.locked = bool(f & 4)
        if not rec.name:
            continue
        out.layers[rec.name] = rec

    return out
