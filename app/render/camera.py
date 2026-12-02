"""相机 / 视口。

坐标系约定：
    - 世界坐标 y 轴向上（CAD 惯例），单位由 $INSUNITS 决定
    - 屏幕坐标 y 轴向下（Qt 惯例）
    - `scale` = 每个世界单位对应多少设备像素

平移缩放只改变 `center` 与 `scale`，不触碰任何几何缓存。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtGui import QTransform

from .. import config


@dataclass
class Camera:
    """二维正交相机。"""

    cx: float = 0.0
    cy: float = 0.0
    scale: float = 1.0          # 像素 / 世界单位

    # ------------------------------------------------------------ 坐标变换

    def world_to_screen(self, x: float, y: float, vw: int, vh: int) -> tuple[float, float]:
        return (
            (x - self.cx) * self.scale + vw * 0.5,
            vh * 0.5 - (y - self.cy) * self.scale,
        )

    def screen_to_world(self, sx: float, sy: float, vw: int, vh: int) -> tuple[float, float]:
        return (
            (sx - vw * 0.5) / self.scale + self.cx,
            (vh * 0.5 - sy) / self.scale + self.cy,
        )

    def qtransform(self, vw: int, vh: int) -> QTransform:
        """世界 → 屏幕的 Qt 变换（含 y 轴翻转）。

        `chain()` 是右结合：先平移到中心，再缩放，再平移 -center。
        """
        t = QTransform()
        t.translate(vw * 0.5, vh * 0.5)
        t.scale(self.scale, -self.scale)
        t.translate(-self.cx, -self.cy)
        return t

    # ------------------------------------------------------------ 视口

    def visible_rect(self, vw: int, vh: int, pad: float = 0.0) -> tuple[float, float, float, float]:
        """返回世界坐标下可见矩形 (xmin, ymin, xmax, ymax)，外扩 pad 比例。"""
        half_w = vw * 0.5 / self.scale
        half_h = vh * 0.5 / self.scale
        ex = half_w * (1.0 + pad)
        ey = half_h * (1.0 + pad)
        return (self.cx - ex, self.cy - ey, self.cx + ex, self.cy + ey)

    def scale_bucket(self) -> int:
        """缩放档位，用于 LOD 缓存键。log2 分桶。"""
        return int(round(math.log2(max(self.scale, config.MIN_SCALE))))

    # ------------------------------------------------------------ 操作

    def pan_pixels(self, dx: float, dy: float) -> None:
        """按屏幕像素平移视图。dx>0 视图右移（内容左移）。"""
        self.cx -= dx / self.scale
        self.cy += dy / self.scale

    def zoom_at(self, factor: float, sx: float, sy: float, vw: int, vh: int) -> None:
        """以屏幕点 (sx, sy) 为锚点缩放。"""
        if factor <= 0:
            return
        new_scale = self.scale * factor
        new_scale = min(max(new_scale, config.MIN_SCALE), config.MAX_SCALE)
        if new_scale == self.scale:
            return
        # 锚点对应的世界坐标在缩放前后必须不变
        wx, wy = self.screen_to_world(sx, sy, vw, vh)
        self.scale = new_scale
        # 由 wx,wy 反推新的 center
        self.cx = wx - (sx - vw * 0.5) / self.scale
        self.cy = wy + (sy - vh * 0.5) / self.scale

    def fit(self, xmin: float, ymin: float, xmax: float, ymax: float,
            vw: int, vh: int, margin: float = 0.05) -> None:
        """缩放至包含给定世界矩形。"""
        w = max(xmax - xmin, 1e-9)
        h = max(ymax - ymin, 1e-9)
        self.cx = (xmin + xmax) * 0.5
        self.cy = (ymin + ymax) * 0.5
        sx = vw * (1.0 - 2 * margin) / w
        sy = vh * (1.0 - 2 * margin) / h
        self.scale = min(max(min(sx, sy), config.MIN_SCALE), config.MAX_SCALE)

    def copy(self) -> "Camera":
        return Camera(self.cx, self.cy, self.scale)
