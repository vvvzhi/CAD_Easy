"""GUI 端到端：真实文件走快速路径打开 → 平移缩放 → 保存 → 重开。

覆盖 UI 实际使用的调用链：
    MainWindow._open  → Document.open_fast + Canvas.prepare
    MainWindow._save  → Document.save（含 ensure_ezdxf 惰性加载）

判据：
    打开后画面有内容、帧时间达标
    保存后重新打开内容一致（实体数 + AABB）
    DWG 保存一次往返（有 ODA 时）
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication(sys.argv)

from app import config
from app.io.dwg import available
from app.io.dxf_codec import save_document
from app.kernel.document import Document
from app.ui.canvas import Canvas

VAR = Path(__file__).resolve().parent
SRC = VAR / "_out_gui_fast.dxf"
DST = VAR / "_out_gui_saved.dxf"


def ink_count(cv):
    im = cv.grab().toImage()
    w, h = im.width(), im.height()
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        h, im.bytesPerLine() // 4, 4)[:h, :w]
    return int((a[:, :, :3].max(axis=2) > config.BG_COLOR[0] + 10).sum())


ok = True


def check(name, cond, extra=""):
    global ok
    print(f"  [{'OK  ' if cond else 'FAIL'}] {name}"
          + (f"   {extra}" if extra else ""))
    ok = ok and cond


print("=" * 76)
print("1. 准备源文件")
print("=" * 76)
N = 30_000
d0 = Document.new()
m = d0.modelspace()
for i in range(N):
    x = (i % 200) * 60.0
    y = (i // 200) * 60.0
    k = i % 3
    if k == 0:
        m.add_line((x, y), (x + 50, y + 45))
    elif k == 1:
        m.add_circle((x + 25, y + 25), 18)
    else:
        m.add_arc((x + 30, y + 30), 16, 20, 250)
m.add_text("快速路径 GUI 测试", dxfattribs={"height": 80, "insert": (60, -200)})
d0.rebuild_index()
save_document(d0.doc, SRC)
print(f"  {N + 1:,} 实体   {SRC.stat().st_size / 1e6:.2f} MB")

print()
print("=" * 76)
print("2. 快速打开（UI 路径）")
print("=" * 76)
cv = Canvas()
cv.resize(1000, 700)

t0 = time.perf_counter()
doc = Document.open_fast(SRC)
open_ms = (time.perf_counter() - t0) * 1000
cv.set_document(doc)
t0 = time.perf_counter()
build_ms = cv.prepare()
print(f"  open_fast  {open_ms:8.0f} ms   实体 {len(doc.registry):,}")
print(f"  prepare    {build_ms:8.0f} ms   瓦片 {len(cv.pipeline.grid)}")
cv.zoom_extents()
cv.show()
app.processEvents()

n0 = ink_count(cv)
check("打开后画面有内容", n0 > 5000, f"{n0:,} 非背景像素")
check("ezdxf 未加载（惰性）", not doc.has_ezdxf)

print()
print("=" * 76)
print("3. 平移 / 缩放")
print("=" * 76)
times = []
for _ in range(20):
    cv.camera.pan_pixels(9.0, 6.0)
    t0 = time.perf_counter()
    cv.repaint()
    app.processEvents()
    times.append((time.perf_counter() - t0) * 1000)
times.sort()
med = times[len(times) // 2]
print(f"  平移 中位 {med:6.2f} ms → {1000 / max(med, 0.01):5.0f} fps")
check("平移 ≥ 55 fps", 1000 / max(med, 0.01) >= 55, f"{1000 / max(med, 0.01):.0f}")

for mult in (2.5, 0.4):
    cv.camera.zoom_at(mult, cv.width() / 2, cv.height() / 2,
                      cv.width(), cv.height())
    cv.repaint()
    app.processEvents()
    n = ink_count(cv)
    print(f"  缩放 ×{mult}: 非背景 {n:,}  光栅 {cv.pipeline.rasters.count} 块")
    check(f"缩放 ×{mult} 有内容", n > 3000, f"{n:,}")

cv.zoom_extents()
cv.repaint()
app.processEvents()

print()
print("=" * 76)
print("4. 保存（G2 后走增量路径，不再触发惰性 ezdxf）")
print("=" * 76)
t0 = time.perf_counter()
saved = doc.save(DST)
save_ms = (time.perf_counter() - t0) * 1000
print(f"  save       {save_ms:8.0f} ms → {saved.name}")
# G2 起，未修改的图纸保存复用源字节，**不需要**加载 ezdxf。
# 旧断言（"保存后 ezdxf 必须已加载"）记录的是 33.5s 的旧链路，已过时。
check("保存未触发 ezdxf 全量解析", not doc.has_ezdxf)
check("保存文件非空", saved.is_file() and saved.stat().st_size > 0,
      f"{saved.stat().st_size / 1e6:.2f} MB" if saved.is_file() else "缺失")

print()
print("=" * 76)
print("5. 重开保存的文件")
print("=" * 76)
d2 = Document.open_fast(saved)
check("实体数一致", len(d2.registry) == len(doc.registry),
      f"{len(d2.registry):,} vs {len(doc.registry):,}")
a1, a2 = doc.registry.aabb, d2.registry.aabb
nn = min(len(a1), len(a2))
err = float(np.abs(a1[:nn] - a2[:nn]).max()) if nn else 9e9
check("AABB 一致", err < 1e-6, f"最大误差 {err:.3e}")
texts = [t for t in d2.fast.text.tolist() if t]
check("中文文本保留", any("快速路径 GUI 测试" in t for t in texts), str(texts[:2]))

print()
print("=" * 76)
print("6. DWG 保存往返")
print("=" * 76)
if available():
    dwg = VAR / "_out_gui_saved.dwg"
    t0 = time.perf_counter()
    doc.save(dwg)
    print(f"  save(DWG)  {(time.perf_counter() - t0) * 1000:8.0f} ms"
          f"   {dwg.stat().st_size / 1e6:.2f} MB")
    check("DWG 魔数正确", dwg.read_bytes()[:6] == b"AC1032",
          repr(dwg.read_bytes()[:6]))
    d3 = Document.open_fast(dwg)
    check("DWG 重开实体数一致", len(d3.registry) == len(doc.registry),
          f"{len(d3.registry):,}")
    d3.close()
    dwg.unlink(missing_ok=True)
else:
    print("  未安装 ODA，跳过")

cv.close()
SRC.unlink(missing_ok=True)
DST.unlink(missing_ok=True)

print()
print("=" * 76)
print("全部通过" if ok else "有失败项")
print("=" * 76)
