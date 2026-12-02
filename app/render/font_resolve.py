"""DXF 字体文件名 → Qt 字体族。

═══ 设计原则 ═══

1. **默认零变化**：`txt.shx`（AutoCAD 默认西文字体）必须解析成当前
   渲染用的 Segoe UI。否则所有既有逐像素审计（test_text / G1）都会
   因为字形变化而失败 —— 那不是 bug，是「换了字体」。

2. **只认文件名的 stem**：DXF 组码 3 可能是 `txt.shx`、`txt`、`arial.ttf`
  、`SimHei.ttf`、`C:\\Windows\\Fonts\\simhei.ttf`。统一取 basename 再
   去扩展名、转小写做匹配。

3. **Qt 字体库是真相**：映射候选按优先级试探，只有系统里真装了的字体
   才采用。查询在首次调用时做一次（约几毫秒），缓存结果 —— 不能放在
   启动路径上（P10 冷启动 ≤1.5s）。

4. **中文大字体**：组码 4（bigfont）常用 `hztxt.shx` / `bigfont.shx` /
   `gbenor.shx` / `gbeitc.shx`。SHX 大字体是 CAD 专用轮廓字体，Windows
   上没有等价物；映射到最接近的中文字体（宋体/黑体），让中文至少能
   显示成方块以外的字形。
"""

from __future__ import annotations

import os
from pathlib import PurePath

from .. import config

#: 兜底字体（当前渲染默认，保持逐像素一致）
FALLBACK = config.FONT_FALLBACK

#: 主字体 stem → 候选 Qt 字体族（按优先级）
_FONT_MAP: dict[str, tuple[str, ...]] = {
    # AutoCAD 默认西文字体 —— 必须映射到 Segoe UI
    "txt": (FALLBACK,),
    "monotxt": ("Courier New", "Consolas", FALLBACK),
    "simplex": (FALLBACK,),
    "complex": (FALLBACK,),
    "romans": ("Times New Roman", FALLBACK),
    "romand": ("Times New Roman", FALLBACK),
    "italic": ("Times New Roman", FALLBACK),
    "scriptc": ("Segoe Script", FALLBACK),
    "scripts": ("Segoe Script", FALLBACK),
    "arial": ("Arial", FALLBACK),
    "arialn": ("Arial", FALLBACK),
    "helvetica": ("Arial", FALLBACK),
    "times": ("Times New Roman", FALLBACK),
    "courier": ("Courier New", FALLBACK),
    "verdana": ("Verdana", FALLBACK),
    "tahoma": ("Tahoma", FALLBACK),
    "calibri": ("Calibri", FALLBACK),
    "segoeui": (FALLBACK,),
    # 中文 TTF（文件 stem → Qt 字体族）
    "simsun": ("SimSun", "NSimSun", "Microsoft YaHei", FALLBACK),
    "simhei": ("SimHei", "Microsoft YaHei", FALLBACK),
    "simkai": ("KaiTi", FALLBACK),
    "kaiti": ("KaiTi", FALLBACK),
    "fangsong": ("FangSong", FALLBACK),
    "msyh": ("Microsoft YaHei", "SimHei", FALLBACK),
    "msyhbd": ("Microsoft YaHei", "SimHei", FALLBACK),
    "dengxian": ("DengXian", FALLBACK),
    "nsimsun": ("NSimSun", "SimSun", FALLBACK),
    # 中文 SHX 大字体 —— 没有等价轮廓，退到最接近的系统字体
    "hztxt": ("SimHei", "Microsoft YaHei", FALLBACK),
    "hzfs": ("FangSong", FALLBACK),
    "bigfont": ("SimHei", "Microsoft YaHei", FALLBACK),
    "gbenor": ("SimSun", "Microsoft YaHei", FALLBACK),
    "gbeitc": ("SimSun", "Microsoft YaHei", FALLBACK),
    "gbcbig": ("SimSun", "Microsoft YaHei", FALLBACK),
}

#: 已经解析过的文件名 → 字体族
_CACHE: dict[str, str] = {}
#: 系统字体族集合（懒加载）
_FAMILIES: set[str] | None = None


def _families() -> set[str]:
    global _FAMILIES
    if _FAMILIES is None:
        try:
            from PySide6.QtGui import QFontDatabase

            _FAMILIES = {str(f).lower() for f in QFontDatabase.families()}
        except Exception:
            _FAMILIES = set()
    return _FAMILIES


def _stem(name: str) -> str:
    """`C:\\Windows\\Fonts\\SimHei.ttf` → `simhei`。"""
    s = str(name or "").strip().replace("\\", "/")
    s = PurePath(s).name
    s = os.path.splitext(s)[0]
    return s.lower()


def resolve_family(primary: str = "", bigfont: str = "") -> str:
    """按 DXF 字体文件名返回可用的 Qt 字体族。

    大字体只在主字体是 SHX 且没有明确映射时才参与：多数中文图纸主字体
    写 `txt.shx`、大字体写 `hztxt.shx`，此时应按大字体选黑体。
    """
    key = (_stem(primary), _stem(bigfont))
    ck = f"{key[0]}|{key[1]}"
    hit = _CACHE.get(ck)
    if hit is not None:
        return hit

    fams = _families()
    candidates: list[str] = []
    p = _FONT_MAP.get(key[0])
    if p:
        candidates.extend(p)
    # 主字体没映射，或主字体是默认 SHX（中文靠 bigfont）时才看 bigfont
    if key[1] and (not p or key[0] in ("txt", "monotxt", "")):
        candidates.extend(_FONT_MAP.get(key[1], ()))
    # 文件名本身就是系统字体族名（如 Calibri）
    if not candidates:
        for raw in (primary, bigfont):
            st = _stem(raw)
            if st in fams:
                candidates.append(st)
    candidates.append(FALLBACK)

    chosen = next((c for c in candidates if c.lower() in fams), FALLBACK)
    _CACHE[ck] = chosen
    return chosen


def reset_cache() -> None:
    """字体安装变化后重建缓存（测试用）。"""
    global _FAMILIES
    _CACHE.clear()
    _FAMILIES = None


def family_for_doc(doc, handle: str = "") -> str:
    """从 Document 的 STYLE 表解析这个实体该用的字体族。

    只查已解析好的两个只读字典：``doc.style_of_handle[handle]`` 给出
    样式名，``doc.styles.styles[name]`` 给出字体文件名。没写组码 7 的
    实体走文档的当前样式（HEADER $TEXTSTYLE）。
    """
    styles = getattr(doc, "styles", None)
    if styles is None:
        return FALLBACK
    name = ""
    if handle:
        name = getattr(doc, "style_of_handle", {}).get(handle, "")
    if not name:
        name = getattr(styles, "current", "Standard") or "Standard"
    rec = styles.styles.get(name)
    if rec is None:
        rec = styles.styles.get("Standard")
    if rec is None:
        return FALLBACK
    return resolve_family(rec.font, rec.bigfont)
