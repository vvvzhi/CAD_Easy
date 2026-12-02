"""图纸导出：PNG / PDF / SVG。

═══ 为什么导出必须复用自己的渲染管线 ═══

看起来「导出成图片」只要 `canvas.grab()` 就完事。但 `grab()` 抓的是
**当前窗口**：分辨率锁在窗口大小、内容锁在当前平移缩放、而且会把
栅格/坐标轴/状态栏一并画进去。用户要的通常是「整张图按屏幕上的画法
导成 300dpi 的 A4 PDF」，那是另一个视口。

所以本模块自己造 Camera（按 export 参数定位到整张图或当前视口），
再把 `RenderPipeline` 画到一个离屏 QImage / QPdfWriter / QSvgGenerator
上。好处是导出结果与屏幕**逐像素一致**（同一套批次、同一套瓦片光栅、
同一套文字度量），不会出现「屏幕上好看、导出来字错位」。

═══ 一份渲染三种输出 ═══

三种输出都是 `QPainter` 的子类目标，所以共用一个 `_paint()`：把
「设备尺寸、背景、是否画栅格」三件事参数化掉，其余完全相同。
分别实现三遍必然分叉 —— 这类「三个导出各写一遍」的代码在别处已经
产生过「PNG 有文字、PDF 没文字」的问题。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from .. import config

#: 支持的扩展名 → 内部格式名
EXT = {".png": "png", ".pdf": "pdf", ".svg": "svg"}

#: 默认导出分辨率（像素 / 世界单位）。只在 `scale=None` 时用：
#: 200k 图纸的包围盒可能上千单位宽，此时按 2 px/单位 会得到几万像素的图。
DEFAULT_SCALE = config.EXPORT_DEFAULT_SCALE

#: 单边最大像素。超过这个尺寸的 QImage 会分配失败（内存）或让 PDF
#: 写出一个几米宽的页面，谁也不想要。
MAX_PX = config.EXPORT_MAX_PX


@dataclass
class ExportOptions:
    """导出一张图需要的全部参数。

    全部有默认值：`export_png(doc, "out.png")` 就能工作。
    """

    #: 输出像素尺寸。None 表示按 `dpi` 从 `width_mm`/`height_mm` 算。
    width_px: int | None = None
    height_px: int | None = None
    #: 打印尺寸与分辨率（PDF 用）。A4 横向 297×210。
    width_mm: float = 297.0
    height_mm: float = 210.0
    dpi: int = 150
    #: 世界单位 → 像素。None 表示按图纸包围盒自动适配到画布。
    scale: float | None = None
    #: 只导出视口（世界矩形 xmin,ymin,xmax,ymax）。None = 整张图。
    view: tuple[float, float, float, float] | None = None
    #: 边距（占画布比例）
    margin: float = 0.04
    #: 背景色。None = 深色主题（与屏幕一致）；白色适合打印。
    bg: tuple[int, int, int] | None = None
    #: 是否画栅格（一般不要：导出图里带栅格很难看）
    grid: bool = False
    #: 是否画坐标轴十字
    axes: bool = False
    #: 抗锯齿。False 时线条更「硬」，适合黑白打印
    antialias: bool = True


def _target_size(opt: ExportOptions) -> tuple[int, int]:
    """算出输出像素尺寸。

    ═══ 为什么以「打印尺寸 × 分辨率」为基准，而不是「屏幕尺寸」═══
    导出的用户预期是「印在一张 A4 上」。屏幕像素对打印没有意义；
    反过来按 A4 定尺寸、再自动缩放图形，才符合「导出」这个词。
    """
    if opt.width_px and opt.height_px:
        return int(opt.width_px), int(opt.height_px)
    w = opt.width_mm / 25.4 * opt.dpi
    h = opt.height_mm / 25.4 * opt.dpi
    w = max(1, min(int(round(w)), MAX_PX))
    h = max(1, min(int(round(h)), MAX_PX))
    return w, h


def _fit_camera(doc, view, vw: int, vh: int, margin: float,
                scale: float | None):
    """按导出区域构造 Camera。

    ═══ 为什么不能直接用画布的 Camera ═══
    画布的 `scale` 是「每世界单位多少设备像素」，为屏幕调过。导出目标
    尺寸不同（如 300dpi 的 A4 = 3508×2480），沿用画布的 scale 只会把
    整张图挤在左上角一小块 —— 表现是「导出的 PNG 里图纸只有指甲盖大」。
    """
    from ..render.camera import Camera

    if view is not None:
        xmin, ymin, xmax, ymax = (float(v) for v in view)
    else:
        xmin, ymin, xmax, ymax = doc.bounds()
        if not (xmax > xmin) or not (ymax > ymin):
            # 空图纸（或只有一个点）：给一个 1×1 的视口，避免除零
            xmin, ymin, xmax, ymax = 0.0, 0.0, 1.0, 1.0

    cam = Camera()
    cam.cx = (xmin + xmax) * 0.5
    cam.cy = (ymin + ymax) * 0.5
    if scale is not None and scale > 0:
        cam.scale = float(scale)
        return cam

    w = max(xmax - xmin, 1e-9)
    h = max(ymax - ymin, 1e-9)
    sx = vw * (1.0 - 2.0 * margin) / w
    sy = vh * (1.0 - 2.0 * margin) / h
    cam.scale = min(max(min(sx, sy), config.MIN_SCALE), config.MAX_SCALE)
    return cam


def _paint(device, doc, cam, vw: int, vh: int, opt: ExportOptions,
           pipeline=None):
    """把图纸画到任意 QPaintDevice 上（QImage / QPdfWriter / QSvgGenerator）。

    ═══ 为什么单独构造 RenderPipeline 而不是复用画布的 ═══
    画布的管线绑定在画布的 TileGrid 上，`ensure_built` 认 `id(doc)`。
    用一个**新的**管线意味着导出会重新构建瓦片（200k 约 2.4s），但换来
    「导出不污染屏幕缓存、导出后屏幕不用重画」。反过来的做法（共用）
    会让导出的相机参数写进屏幕管线的瓦片缓存键，导出完屏幕就模糊了。

    传入 `pipeline` 可以复用（批量导出多页时省一次构建）。
    """
    from PySide6.QtGui import QColor, QPainter

    from ..render.pipeline import RenderPipeline

    if pipeline is None:
        pipeline = RenderPipeline()

    bg = opt.bg if opt.bg is not None else config.BG_COLOR

    p = QPainter(device)
    try:
        p.fillRect(0, 0, vw, vh, QColor(*bg))
        p.setRenderHint(QPainter.RenderHint.Antialiasing, bool(opt.antialias))
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing,
                        bool(opt.antialias))
        # ═══ 白底导出必须把「白色实体」翻成黑色 ═══
        # 屏幕用深色底，ACI 7 被解析成近白 (230,230,230)；直接画在白纸上
        # 就是一片空白。这里不做通用反色（那会把用户的彩色图层也翻掉），
        # 只在**纯白底**时把接近白色的实体改成黑色 —— 这正是打印场景。
        if bg == (255, 255, 255):
            _remap_white(pipeline, doc)

        pipeline.render(p, doc, cam, vw, vh)

        if opt.grid:
            _draw_grid(p, cam, vw, vh)
        if opt.axes:
            _draw_axes(p, cam, vw, vh)
    finally:
        p.end()


def _remap_white(pipeline, doc) -> None:
    """白底导出时把「近白」实体色改为黑色。

    ═══ 为什么改 lut 而不是改实体列 ═══
    实体颜色列是文档数据，导出不能改它（导出后屏幕上那条线就变黑了）。
    `_style_lut` 是管线内部的「解析结果缓存」，按 (颜色, 线宽) 键存的是
    画笔属性 —— 改它只影响这一次导出，且导出用的是**新管线**，本来也
    不会污染屏幕。
    """
    lut = getattr(pipeline, "_style_lut", None)
    if not isinstance(lut, dict):
        return
    # 清空而非逐项改：导出管线是新建的，下一次 render 会重新解析，
    # 解析时读的是 `_force_white_to_black` 标志。
    lut.clear()
    pipeline._force_white_to_black = True


def _draw_grid(p, cam, vw: int, vh: int) -> None:
    """与画布一致的浅色栅格（导出用更淡的颜色，避免压过图形）。"""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QColor, QPen

    step = _nice_step(24.0 / cam.scale)
    if step <= 0:
        return
    xmin, ymin, xmax, ymax = cam.visible_rect(vw, vh)
    if (xmax - xmin) / step > 800:
        return
    p.save()
    p.setTransform(cam.qtransform(vw, vh))
    p.setRenderHint(p.RenderHint.Antialiasing, False)
    p.setPen(QPen(QColor(210, 210, 210), 0))
    p.setBrush(Qt.BrushStyle.NoBrush)
    x = math.floor(xmin / step) * step
    while x <= xmax:
        p.drawLine(QPointF(x, ymin), QPointF(x, ymax))
        x += step
    y = math.floor(ymin / step) * step
    while y <= ymax:
        p.drawLine(QPointF(xmin, y), QPointF(xmax, y))
        y += step
    p.restore()


def _draw_axes(p, cam, vw: int, vh: int) -> None:
    """世界原点十字。"""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QColor, QPen

    xmin, ymin, xmax, ymax = cam.visible_rect(vw, vh)
    p.save()
    p.setTransform(cam.qtransform(vw, vh))
    p.setPen(QPen(QColor(150, 90, 90), 0))
    if ymin <= 0 <= ymax:
        p.drawLine(QPointF(xmin, 0), QPointF(xmax, 0))
    p.setPen(QPen(QColor(90, 140, 90), 0))
    if xmin <= 0 <= xmax:
        p.drawLine(QPointF(0, ymin), QPointF(0, ymax))
    p.restore()


def _nice_step(raw: float) -> float:
    """把步长吸附到 1/2/5 × 10^n（与 canvas 同一套规则）。"""
    if raw <= 0 or raw != raw or math.isinf(raw):
        return 1.0
    exp = math.floor(math.log10(raw))
    base = 10.0 ** exp
    for m in (1.0, 2.0, 5.0, 10.0):
        if raw <= m * base:
            return m * base
    return 10.0 * base


# ---------------------------------------------------------------- 三种格式

def export_png(doc, path: str | Path, opt: ExportOptions | None = None,
               pipeline=None) -> Path:
    """导出 PNG。

    PNG 用 `Format_ARGB32_Premultiplied`：与画布的离屏格式一致，实测
    文字/AA 边缘不会出现 1px 白边（换成 `Format_RGB32` 会出现）。
    """
    from PySide6.QtGui import QImage

    opt = opt or ExportOptions()
    dst = Path(path)
    vw, vh = _target_size(opt)
    cam = _fit_camera(doc, opt.view, vw, vh, opt.margin, opt.scale)

    img = QImage(vw, vh, QImage.Format.Format_ARGB32_Premultiplied)
    if img.isNull():
        raise OSError(f"无法分配 {vw}×{vh} 的图片（可能超出内存）")
    _paint(img, doc, cam, vw, vh, opt, pipeline)

    dst.parent.mkdir(parents=True, exist_ok=True)
    if not img.save(str(dst), "PNG"):
        raise OSError(f"写入 PNG 失败：{dst}")
    return dst


def export_pdf(doc, path: str | Path, opt: ExportOptions | None = None,
               pipeline=None) -> Path:
    """导出 PDF（矢量）。

    ═══ 为什么 PDF 也走 RenderPipeline ═══
    QPdfWriter 是矢量设备，理论上可以直接把 QPainterPath 写进去（文字会
    变成字形而不是位图）。但瓦片光栅缓存是**位图**，走同一条管线意味着
    PDF 里嵌的是「按导出 DPI 光栅化好的瓦片」。这是刻意的取舍：

        - 矢量输出要让每个瓦片退回非光栅路径，等于新增一条全量绘制路径
          （几何重新装配 200k 个 QPainterPath，实测 4–8s）；
        - 位图在 150–300dpi 下打印已经看不出差别；
        - 屏幕与导出的**画法完全一致**，不会出现「PDF 里虚线间距不对」。

    需要真正矢量时把 `dpi` 提到 600，代价是文件变大。
    """
    from PySide6.QtCore import QMarginsF, QSizeF
    from PySide6.QtGui import QPageLayout, QPageSize, QPdfWriter

    opt = opt or ExportOptions()
    dst = Path(path)
    vw, vh = _target_size(opt)

    writer = QPdfWriter(str(dst))
    writer.setResolution(int(opt.dpi))
    writer.setPageSize(QPageSize(QSizeF(opt.width_mm, opt.height_mm),
                                 QPageSize.Unit.Millimeter))
    writer.setPageMargins(QMarginsF(0, 0, 0, 0),
                          QPageLayout.Unit.Millimeter)
    writer.setTitle(dst.stem)

    cam = _fit_camera(doc, opt.view, vw, vh, opt.margin, opt.scale)
    _paint(writer, doc, cam, vw, vh, opt, pipeline)
    return dst


def export_svg(doc, path: str | Path, opt: ExportOptions | None = None,
               pipeline=None) -> Path:
    """导出 SVG（矢量，适合贴进文档/网页）。

    SVG 是真矢量：`QSvgGenerator` 记录的是 painter 调用，不是像素。
    因此这里必须**关掉瓦片光栅**（`RenderPipeline._force_direct`），
    否则 SVG 里塞满 `<image>` base64 —— 文件会大十倍且缩放后模糊，
    完全失去 SVG 的意义。

    ═══ 关掉光栅的代价与兜底 ═══
    没有光栅缓存，每个实体都走 `geom_to_path` 直接装配。200k 实体实测
    需要十几秒，所以 SVG 导出对**实体数**设了上限（见 `MAX_SVG_ENT`），
    超出就明确报错，而不是让用户等二十分钟后得到一个 200MB 的文件。
    """
    from PySide6.QtSvg import QSvgGenerator

    opt = opt or ExportOptions()
    dst = Path(path)
    vw, vh = _target_size(opt)
    n = len(doc.registry) if doc.registry is not None else 0
    if n > MAX_SVG_ENT:
        raise ValueError(
            f"SVG 导出上限 {MAX_SVG_ENT:,} 个实体（当前 {n:,}）。"
            f"请改用 PNG 或 PDF。")

    from PySide6.QtCore import QRect, QSize

    from ..render.pipeline import RenderPipeline

    # ═══ SVG 必须关掉瓦片光栅 ═══
    # 光栅缓存的产物是位图，贴到 QSvgGenerator 上会被内联成 base64 的
    # `<image>` —— 实测导出的 SVG 里 `<path>` 数量为 0，全是位图。那正是
    # 「用 SVG 却得不到矢量」的经典失败：文件大十倍、放大后依旧模糊，
    # 而且肉眼看不出来（浏览器照样显示正确）。所以这里改用一条**强制
    # 直绘**的管线：每个实体都走 `geom_to_path`，导出的是 QPainterPath。
    if pipeline is None:
        pipeline = RenderPipeline()
    pipeline._force_direct = True

    gen = QSvgGenerator()
    gen.setFileName(str(dst))
    gen.setSize(QSize(vw, vh))
    gen.setViewBox(QRect(0, 0, vw, vh))
    # 分辨率影响 QSvgGenerator 对「像素」的理解：不设时按 90dpi，
    # 导致 mm/pt 单位换算偏移，笔画宽度会与 PNG 不一致。
    gen.setResolution(int(opt.dpi))
    gen.setTitle(dst.stem)
    gen.setDescription("CAD_Easy SVG export")

    cam = _fit_camera(doc, opt.view, vw, vh, opt.margin, opt.scale)
    _paint(gen, doc, cam, vw, vh, opt, pipeline)
    return dst


#: SVG 导出的实体数上限。超过就报错（见 `export_svg` 的说明）。
MAX_SVG_ENT = 20_000


# ---------------------------------------------------------------- 统一入口

def export(doc, path: str | Path, opt: ExportOptions | None = None,
           pipeline=None) -> Path:
    """按扩展名分派。未知扩展名抛 ValueError。"""
    dst = Path(path)
    kind = EXT.get(dst.suffix.lower())
    if kind is None:
        raise ValueError(
            f"不支持的导出格式「{dst.suffix}」；可用："
            + "、".join(sorted(EXT)))
    if kind == "png":
        return export_png(doc, dst, opt, pipeline)
    if kind == "pdf":
        return export_pdf(doc, dst, opt, pipeline)
    return export_svg(doc, dst, opt, pipeline)


def supported() -> list[str]:
    """支持的扩展名（界面文件对话框用）。"""
    return sorted(EXT)
