"""校准：ezdxf 默认字体下每个字符的宽度 / 字高。

目的：为快速 AABB 提供逐字符宽度表，保证估算包围盒**包含**真实字形，
     同时不过度膨胀（膨胀会让 zoom-extents 偏差大）。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ezdxf
from ezdxf import bbox as eb

H = 10.0
doc = ezdxf.new("R2018", setup=True)
msp = doc.modelspace()


def width(s):
    e = msp.add_text(s, height=H, dxfattribs={"insert": (0, 0)})
    b = eb.extents([e])
    if not b.has_data:
        return None
    w = b.extmax.x - b.extmin.x
    msp.delete_entity(e)
    return w / H       # 归一化为「相对字高的宽度」


print("单字符宽度（相对字高 h）")
print("=" * 62)
rows = []
for code in range(32, 127):
    ch = chr(code)
    w = width(ch)
    if w is None:
        continue
    rows.append((ch, w))
    print(f"  {ch!r:<6} {w:.3f}", end="")
    if (code - 31) % 5 == 0:
        print()
print()

print()
print("CJK 与特殊字符")
print("=" * 62)
for ch in "中文测试绘图単位〇・　─":
    w = width(ch)
    print(f"  {ch!r:<6} {w if w is None else round(w, 3)}")

print()
print("=" * 62)
print("可加性检验：width(s) 是否 ≈ Σ width(char)")
print("=" * 62)
tests = ["Hello", "AAAAA", "iii", "中文测试", "W", "测试文本 ABC",
         "The quick brown fox", "0123456789", "WWWWW", "mmmmm",
         "（括号）测试", "A1-B2_C3", "iiiiiiiiii"]
for s in tests:
    total = width(s)
    summed = sum(width(c) or 0 for c in s)
    print(f"  {s!r:<24} 整体 {total:.3f}  Σ字符 {summed:.3f}  "
          f"比值 {total/max(summed,1e-9):.4f}")

print()
print("=" * 62)
print("纵向范围（相对 insert 点，单位 h）")
print("=" * 62)
for s in ("Hello", "中文测试", "iii", "W"):
    e = msp.add_text(s, height=H, dxfattribs={"insert": (0, 0)})
    b = eb.extents([e])
    print(f"  {s!r:<14} 下 {(b.extmin.y)/H:+.3f}h  上 {(b.extmax.y)/H:+.3f}h")
    msp.delete_entity(e)

print()
print("=" * 62)
print("MTEXT 与对齐方式的影响（LEFT / CENTER / FIT）")
print("=" * 62)
for align in (0, 1, 2, 3, 4, 5):
    e = msp.add_text("Hello", height=H,
                     dxfattribs={"insert": (0, 0), "halign": align})
    b = eb.extents([e])
    if b.has_data:
        print(f"  halign={align}  x [{b.extmin.x/H:+.3f}h, {b.extmax.x/H:+.3f}h]")
    msp.delete_entity(e)

print()
print("=" * 62)
print("旋转文字的实际包围盒（验证外接圆是否足够保守）")
print("=" * 62)
import math
for rot in (0, 30, 45, 90, 135):
    e = msp.add_text("Hello", height=H,
                     dxfattribs={"insert": (0, 0), "rotation": rot})
    b = eb.extents([e])
    if not b.has_data:
        continue
    w = b.extmax.x - b.extmin.x
    h = b.extmax.y - b.extmin.y
    diag = math.hypot(b.extmax.x - b.extmin.x, b.extmax.y - b.extmin.y)
    print(f"  rot={rot:>3}  宽 {w/H:.3f}h  高 {h/H:.3f}h  对角 {diag/H:.3f}h")
    msp.delete_entity(e)
