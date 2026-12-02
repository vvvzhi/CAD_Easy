"""生成 CAD_Easy 程序图标（无外部素材，纯 Pillow 绘制）。

用法：
    python tools/make_icon.py

产物：assets/app.ico（多尺寸 16/24/32/48/64/128/256）。
图标语义：深色画布 + 白色直角线框 + 青色圆 + 捕捉十字，对应软件主色。
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "app.ico"
SIZES = (16, 24, 32, 48, 64, 128, 256)


def draw(size: int) -> Image.Image:
    # 高分辨率画布再缩小，避免小尺寸锯齿
    s = 256
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    # 圆角深色底
    d.rounded_rectangle((8, 8, s - 8, s - 8), radius=44,
                        fill=(30, 30, 30, 255), outline=(70, 74, 82, 255),
                        width=5)

    # 白色直角线框（象征 CAD 图纸）
    w = 12
    d.line([(52, 190), (52, 74), (190, 74)], fill=(230, 230, 230, 255), width=w)
    d.line([(52, 190), (150, 190)], fill=(230, 230, 230, 255), width=w)

    # 青色圆（CAD 绘图元素）
    d.ellipse((96, 106, 200, 210), outline=(0, 180, 255, 255), width=w)

    # 捕捉十字
    cx, cy, r = 148, 158, 26
    d.line([(cx - r, cy), (cx + r, cy)], fill=(0, 255, 128, 255), width=6)
    d.line([(cx, cy - r), (cx, cy + r)], fill=(0, 255, 128, 255), width=6)

    if size != s:
        im = im.resize((size, size), Image.Resampling.LANCZOS)
    return im


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    # 只给最大尺寸，让 Pillow 按 sizes 自动缩放。
    # 直接传多张图时 ICO 插件对顺序很敏感，实测只保住 16×16。
    draw(256).save(OUT, format="ICO", sizes=[(n, n) for n in SIZES])
    print(f"生成 {OUT}（{', '.join(str(n) for n in SIZES)}）")


if __name__ == "__main__":
    main()
