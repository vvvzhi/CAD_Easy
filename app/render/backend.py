"""渲染后端接口与批次数据结构。

设计要点（基于 tools/probe_render.py 的实测结论）：
    - `cosmetic=True` 的画笔宽度锁定设备像素，虚线图案单位是"画笔宽度"
      → 线宽与虚线天然是屏幕空间，无需手动换算，正是 CAD 所需
    - 世界坐标 + setTransform 与 屏幕坐标 + 缓存几何 性能相当
      → 选择世界坐标方案：平移缩放时几何缓存零重建
    - 每帧重建 QPolygonF 慢 3~4 倍 → 几何必须缓存
    - 光栅化是瓶颈（≈6.7ns/px），几何装配不是 → 减少像素比减少顶点更有效
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
from typing import Protocol

from PySide6.QtGui import QColor, QPainterPath, QPolygonF


class BatchKind(Enum):
    """绘制批次类型。"""

    POLYLINE = auto()     # 不闭合折线
    POLYGON = auto()      # 闭合面（填充）
    TEXT = auto()         # 文字
    MARKER = auto()       # 点/夹点/捕捉标记


@dataclass(slots=True)
class DrawBatch:
    """一组同属性的可一次性绘制完的几何。

    几何以**世界坐标**存储（QPainterPath），由画笔的 cosmetic 属性保证
    线宽与虚线在屏幕空间恒定。

    `points` 非空时表示这是一批「亚像素实体降级点」：缩小时每个实体
    不足 1 像素，画成中心点比描边整条路径便宜 8~10 倍
    （tools/probe_points.py：200k 点 12ms vs 200k 路径 82~158ms）。
    `path` 仅用于曲线类批次，两者互斥。

    `clip_px` 是设备像素的整数裁剪矩形。瓦片化渲染必须靠它：
    跨瓦片的实体被复制进每个相交瓦片，若不裁剪，同一条线会在
    每个瓦片里各画一次，AA 边缘半透明覆盖率被叠加两次
    （实测横线墨量虚高 34%、圆虚高 53%，both 在接缝处出现亮带）。
    整数裁剪是像素严格不相交的，每个像素恰好属于一块瓦片，
    合成结果与整幅直绘逐像素一致。
    """

    kind: BatchKind
    path: QPainterPath | None = None
    color: tuple[int, int, int] = (255, 255, 255)
    width_px: float = 1.0
    pattern_px: tuple[float, ...] = ()
    filled: bool = False
    count: int = 0
    #: 亚像素降级点集（世界坐标）。非空时忽略 `path`。
    points: QPolygonF | None = None
    #: 设备像素整数裁剪矩形 (x0, y0, x1, y1)；None 表示不裁剪。
    clip_px: tuple[int, int, int, int] | None = None

    def qcolor(self) -> QColor:
        return QColor(*self.color)

    @property
    def is_points(self) -> bool:
        return self.points is not None and len(self.points) > 0


@dataclass(slots=True)
class FrameStats:
    """一帧的渲染统计，供性能面板与降级决策使用。"""

    total_entities: int = 0
    visible_entities: int = 0
    batches: int = 0
    query_ms: float = 0.0
    cull_ms: float = 0.0
    build_ms: float = 0.0
    paint_ms: float = 0.0
    degraded: str = ""
    #: 本帧是否允许抗锯齿（由可见实体数决定）
    antialias: bool = True

    @property
    def total_ms(self) -> float:
        return self.query_ms + self.cull_ms + self.build_ms + self.paint_ms

    @property
    def fps(self) -> float:
        return 1000.0 / self.total_ms if self.total_ms > 0.05 else 0.0

    def summary(self) -> str:
        parts = [
            f"实体 {self.visible_entities}/{self.total_entities}",
            f"批次 {self.batches}",
            f"查询 {self.query_ms:.1f}",
            f"剔除 {self.cull_ms:.1f}",
            f"装配 {self.build_ms:.1f}",
            f"绘制 {self.paint_ms:.1f}",
            f"合计 {self.total_ms:.1f}ms",
            f"{self.fps:.0f}fps",
        ]
        if self.degraded:
            parts.append(f"[{self.degraded}]")
        return "  ".join(parts)


class RenderBackend(Protocol):
    """渲染后端协议。M0–M3 用 QPainter 实现，M4 可换 OpenGL。"""

    def begin_frame(self, target, camera, vw: int, vh: int) -> None: ...

    def submit(self, batch: DrawBatch) -> None: ...

    def end_frame(self) -> None: ...

    def set_antialias(self, on: bool) -> None: ...
