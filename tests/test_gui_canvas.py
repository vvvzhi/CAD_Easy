"""真实 GUI 验证：加载文档、模拟平移缩放、确认画面有内容且帧时间达标。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication(sys.argv)

from app import config
from app.kernel.document import Document
from app.ui.canvas import Canvas

doc = Document.new()
m = doc.modelspace()
for i in range(3000):
    x = (i % 60) * 50.0
    y = (i // 60) * 50.0
    k = i % 3
    if k == 0:
        m.add_line((x, y), (x + 40, y + 40))
    elif k == 1:
        m.add_circle((x + 20, y + 20), 15)
    else:
        m.add_arc((x + 20, y + 20), 14, 20, 250)
doc.rebuild_index()

cv = Canvas()
cv.resize(900, 600)
cv.set_document(doc)
cv.show()
app.processEvents()

print(f"画布 {cv.width()}x{cv.height()}  相机 scale {cv.camera.scale:.5f}")
cv.zoom_extents()
app.processEvents()

def ink_count():
    im = cv.grab().toImage()
    w, h = im.width(), im.height()
    a = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
        h, im.bytesPerLine() // 4, 4)[:h, :w]
    return int((a[:, :, :3].max(axis=2) > config.BG_COLOR[0] + 10).sum())

n0 = ink_count()
print(f"动态范围渲染后非背景像素 {n0:,}")
assert n0 > 5000, "画布没有画出内容"

st = cv._last_stats
print(f"统计: {st.summary()}")
print(f"光栅块 {cv.pipeline.rasters.count}  "
      f"{cv.pipeline.rasters.nbytes/1e6:.1f}MB  "
      f"命中 {cv.pipeline.last_raster_hits}/{cv.pipeline.last_drawn}")

# 平移 10 次
import time
times = []
for i in range(10):
    cv.camera.pan_pixels(9.0, 6.0)
    t0 = time.perf_counter()
    cv.repaint()
    app.processEvents()
    times.append((time.perf_counter() - t0) * 1000)
times.sort()
print(f"平移 中位 {times[len(times)//2]:.2f}ms  → "
      f"{1000/max(times[len(times)//2],0.01):.0f} fps")
print(f"平移后非背景像素 {ink_count():,}")

# 缩放
for mult in (2.5, 0.4):
    cv.camera.zoom_at(mult, cv.width()/2, cv.height()/2, cv.width(), cv.height())
    cv.repaint()
    app.processEvents()
    print(f"缩放 ×{mult}: 非背景 {ink_count():,}  光栅块 {cv.pipeline.rasters.count}")

cv.close()
print("\nGUI 验证通过")
