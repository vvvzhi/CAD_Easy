"""线宽换算。

DXF 线宽以 1/100 毫米为单位存储（枚举值 0..211）。
ezdxf 的 `lineweight` 属性也是这个整数编码。

本模块把它规范化为"毫米"，供渲染层按 9 档量化。
"""

from __future__ import annotations

#: DXF 标准线宽枚举（单位 1/100 mm）→ 毫米
_LW_ENUM_TO_MM = {
    0: 0.00, 5: 0.05, 9: 0.09, 13: 0.13, 15: 0.15, 18: 0.18, 20: 0.20,
    25: 0.25, 30: 0.30, 35: 0.35, 40: 0.40, 50: 0.50, 53: 0.53, 60: 0.60,
    70: 0.70, 80: 0.80, 90: 0.90, 100: 1.00, 106: 1.06, 120: 1.20,
    140: 1.40, 158: 1.58, 200: 2.00, 211: 2.11,
}

#: 渲染用的 9 档，避免为每条线创建 QPen
_BUCKETS = (0.0, 0.13, 0.18, 0.25, 0.35, 0.50, 0.70, 1.00, 1.40, 2.00)


def normalize_lineweight(lw: int | float) -> float:
    """把 DXF 线宽编码转成毫米。未知值按最近档处理。"""
    try:
        v = int(round(float(lw)))
    except (TypeError, ValueError):
        return 0.0
    if v in _LW_ENUM_TO_MM:
        return _LW_ENUM_TO_MM[v]
    if v <= 0:
        return 0.0
    # 非标准值：按 1/100 mm 直接换算，再吸附到档位
    mm = v / 100.0
    return _snap(mm)


def _snap(mm: float) -> float:
    best = min(_BUCKETS, key=lambda b: abs(b - mm))
    return best


def lw_to_px(mm: float, px_per_mm: float = 96.0 / 25.4) -> float:
    """毫米 → 屏幕像素。0 表示"细线"，用默认 1px。"""
    if mm <= 0:
        return 1.0
    return max(1.0, mm * px_per_mm)


def bucket_index(mm: float) -> int:
    """线宽档位索引，用于批次分组。"""
    return _BUCKETS.index(_snap(mm)) if mm > 0 else 0
