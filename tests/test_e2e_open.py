"""端到端验收：生成 200k 实体 DXF → 保存 → 快速打开 → 渲染。

验证：
    P1  打开 200k 实体 DXF ≤ 8s（快速路径：解析 + 建索引 + 瓦片构建）
    中文 TEXT/MTEXT 无损往返（快速路径可读，ezdxf 补齐后仍可读）
    渲染管线在真实文件上工作正常（首帧 P4、平移帧率）

对比基准：同文件用 ezdxf 路径打开（`Document.open`）的耗时。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app import config
from app.io.dxf_codec import save_document
from app.kernel.document import Document
from app.render.camera import Camera
from app.render.pipeline import RenderPipeline

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_big.dxf")
VW, VH = 1600, 900
N_ENT = 200_000

print("=" * 76)
print(f"1. 生成 {N_ENT:,} 实体图纸并保存")
print("=" * 76)

t0 = time.perf_counter()
doc = Document.new()
m = doc.modelspace()
for i in range(N_ENT):
    x = (i % 800) * 50.0
    y = (i // 800) * 50.0
    k = i % 4
    if k == 0:
        m.add_line((x, y), (x + 40, y + 40))
    elif k == 1:
        m.add_circle((x + 20, y + 20), 15)
    elif k == 2:
        m.add_arc((x + 20, y + 20), 14, 20, 250)
    else:
        m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                         format="xyb")

m.add_text("图纸标题：综合楼平面图",
           dxfattribs={"height": 60, "insert": (100, -300)})
m.add_mtext("说明\\P1. 尺寸单位：毫米\\P2. 未注倒角 C2",
            dxfattribs={"char_height": 40, "insert": (100, -500)})
doc.rebuild_index()
gen_ms = (time.perf_counter() - t0) * 1000
print(f"  生成 {N_ENT + 2:,} 实体      {gen_ms:8.0f} ms")

t0 = time.perf_counter()
save_document(doc.doc, OUT)
save_ms = (time.perf_counter() - t0) * 1000
print(f"  保存 DXF                 {save_ms:8.0f} ms   "
      f"{OUT.stat().st_size / 1e6:.1f} MB")

print()
print("=" * 76)
print("2. P1：快速打开 200k 实体 DXF")
print("=" * 76)

t0 = time.perf_counter()
doc2 = Document.open_fast(OUT)
open_ms = (time.perf_counter() - t0) * 1000
n2 = len(doc2.registry)
print(f"  解析 + 建索引            {open_ms:8.0f} ms   实体 {n2:,}")

pipe = RenderPipeline()
t0 = time.perf_counter()
pipe.ensure_built(doc2)
tile_ms = (time.perf_counter() - t0) * 1000
print(f"  瓦片构建                 {tile_ms:8.0f} ms   {len(pipe.grid)} 瓦片")

total_open = open_ms + tile_ms
print(f"  ── 打开总计              {total_open:8.0f} ms   "
      f"{'达标' if total_open <= 8000 else '超标'}（P1 ≤ 8000ms）")
print(f"  ezdxf 对象                {'未加载（惰性）' if not doc2.has_ezdxf else '已加载'}")

print()
print("=" * 76)
print("3. 中文文本无损往返")
print("=" * 76)

# 快速路径的文本列（不需要 ezdxf）
F = doc2.fast
raw_texts = [t for t in F.text.tolist() if t]
ok = True
found_title = any("图纸标题：综合楼平面图" in t for t in raw_texts)
print(f"  [{'OK  ' if found_title else 'FAIL'}] 快速路径 TEXT  "
      f"（共 {len(raw_texts)} 条文本）")
ok = ok and found_title
mtext_found = any("尺寸单位：毫米" in t and "未注倒角 C2" in t for t in raw_texts)
print(f"  [{'OK  ' if mtext_found else 'FAIL'}] 快速路径 MTEXT 含中文与 \\P 分段")
ok = ok and mtext_found

# ezdxf 补齐后仍能读到（保存前必须走这条路）
t0 = time.perf_counter()
doc2.ensure_ezdxf()
ez_load_ms = (time.perf_counter() - t0) * 1000
texts = []
for h in doc2.registry._handles:
    ent = doc2.doc.entitydb.get(h)
    if ent is None:
        continue
    t = ent.dxftype()
    if t == "TEXT":
        texts.append(ent.dxf.text)
    elif t == "MTEXT":
        texts.append(ent.text)
ez_ok = (any("图纸标题：综合楼平面图" in t for t in texts)
         and any("尺寸单位：毫米" in t and "未注倒角 C2" in t for t in texts))
print(f"  [{'OK  ' if ez_ok else 'FAIL'}] ezdxf 补齐后 TEXT/MTEXT 一致"
      f"   （惰性加载 {ez_load_ms:.0f} ms，仅在需要完整语义时付出）")
ok = ok and ez_ok

print()
print("=" * 76)
print("4. 渲染真实文件")
print("=" * 76)

im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
cam = Camera()
cam.fit(*doc2.bounds(), VW, VH)


def draw():
    im.fill(QColor(*config.BG_COLOR))
    p = QPainter(im)
    t = time.perf_counter()
    st = pipe.render(p, doc2, cam, VW, VH)
    ms = (time.perf_counter() - t) * 1000
    p.end()
    return ms, st


first_ms, st = draw()
print(f"  首帧                     {first_ms:8.1f} ms   "
      f"可见 {st.visible_entities:,}  光栅 {pipe.rasters.count} 块")

# 冷启动受 FRAME_BUDGET_MS 限制，跑到收敛再量平移
for _ in range(10):
    if pipe.last_cold == 0:
        break
    draw()

times = []
for _ in range(30):
    cam.pan_pixels(11.0, 7.0)
    ms, _st = draw()
    times.append(ms)
times.sort()
med = times[len(times) // 2]
print(f"  平移                    中位 {med:6.2f} ms  →  {1000 / med:5.0f} fps")

a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
    VH, im.bytesPerLine() // 4, 4)[:VH, :VW]
ink = int((a[:, :, :3].max(axis=2) > config.BG_COLOR[0] + 10).sum())
print(f"  非背景像素               {ink:,}")
print(f"  [{'OK  ' if ink > 10000 else 'FAIL'}] 画面有内容")
ink_ok = ink > 10000

print()
print("=" * 76)
print("5. 对照：ezdxf 路径打开同一文件")
print("=" * 76)

t0 = time.perf_counter()
d_slow = Document.open(OUT)          # 解析 + 建索引
slow_open_ms = (time.perf_counter() - t0) * 1000
p_slow = RenderPipeline()
t0 = time.perf_counter()
p_slow.ensure_built(d_slow)
slow_tile_ms = (time.perf_counter() - t0) * 1000
print(f"  ezdxf 打开总计           {slow_open_ms + slow_tile_ms:8.0f} ms"
      f"（解析建索引 {slow_open_ms:.0f} + 瓦片 {slow_tile_ms:.0f}）")
print(f"  快速路径                 {total_open:8.0f} ms")
print(f"  → 加速 {((slow_open_ms + slow_tile_ms) / total_open):.2f}×")

OUT.unlink(missing_ok=True)
print()
print("=" * 76)
print("6. 验收结论")
print("=" * 76)

checks = [
    ("中文 TEXT 无损往返（快速路径）", found_title),
    ("中文 MTEXT 无损往返（快速路径）", mtext_found),
    ("ezdxf 补齐后文本一致", ez_ok),
    ("渲染真实文件有内容", ink_ok),
    ("P1 打开 200k DXF ≤ 8s", total_open <= 8000),
]
for name, passed in checks:
    print(f"  [{'OK  ' if passed else 'FAIL'}] {name}")

print()
if all(p for _, p in checks):
    print(f"全部通过。P1 = {total_open:.0f} ms（{n2:,} 实体，"
          f"目标 ≤ 8000 ms，余量 {8000 - total_open:.0f} ms）")
else:
    print("有失败项")
