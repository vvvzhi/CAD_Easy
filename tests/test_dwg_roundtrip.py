"""验收：DWG 原生往返（ODA File Converter）。

流程：
    DXF（含中文）→ ODA 转 DWG → open_fast 打开 → 另存为 DWG → 再打开

判据：
    实体数一致、AABB 一致（容差 1e-6，DWG 内部精度）、
    中文 TEXT/MTEXT 无损、图层颜色保留、渲染有内容
    无 ODA 时整体跳过（不判失败）
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app.io.dwg import available, dxf_to_dwg, find_converter
from app.io.dxf_codec import save_document
from app.kernel.document import Document

OUT = Path(__file__).resolve().parent
DXF = OUT / "_out_dwg_src.dxf"
DWG = OUT / "_out_dwg_mid.dwg"
DWG2 = OUT / "_out_dwg_back.dwg"

print("=" * 76)
print("1. 环境")
print("=" * 76)
print(f"  ODA 可执行文件      {find_converter()}")
if not available():
    print("\n  未安装 ODA File Converter，跳过 DWG 验收。")
    raise SystemExit(0)

print()
print("=" * 76)
print("2. 生成含中文的源 DXF")
print("=" * 76)

doc = Document.new()
m = doc.modelspace()
N = 2000
for i in range(N):
    x = (i % 40) * 100.0
    y = (i // 40) * 100.0
    k = i % 4
    if k == 0:
        m.add_line((x, y), (x + 80, y + 60),
                   dxfattribs={"layer": "轮廓", "color": 1})
    elif k == 1:
        m.add_circle((x + 40, y + 40), 25, dxfattribs={"layer": "中心线"})
    elif k == 2:
        m.add_arc((x + 50, y + 50), 20, 20, 250, dxfattribs={"layer": "0"})
    else:
        m.add_lwpolyline([(x, y, 0), (x + 60, y, 0.3), (x + 60, y + 60, 0)],
                         format="xyb", dxfattribs={"layer": "轮廓"})

TITLE = "图纸标题：综合楼平面图"
MTEXT = "说明\\P1. 尺寸单位：毫米\\P2. 未注倒角 C2"
m.add_text(TITLE, dxfattribs={"height": 80, "insert": (50, -200)})
m.add_mtext(MTEXT, dxfattribs={"char_height": 50, "insert": (50, -400)})

# 确保三个图层存在且有颜色
doc.doc.layers.add("轮廓", color=1)
doc.doc.layers.add("中心线", color=3, linetype="CENTER")
save_document(doc.doc, DXF)
print(f"  实体 {N + 2:,}   文件 {DXF.stat().st_size / 1e6:.2f} MB")

print()
print("=" * 76)
print("3. DXF → DWG")
print("=" * 76)
t0 = time.perf_counter()
dxf_to_dwg(DXF, DWG)
print(f"  转换耗时 {(time.perf_counter() - t0) * 1000:7.0f} ms   "
      f"{DWG.stat().st_size / 1e6:.2f} MB")
print(f"  魔数     {DWG.read_bytes()[:6]!r}")

print()
print("=" * 76)
print("4. open_fast 打开 DWG")
print("=" * 76)
t0 = time.perf_counter()
d = Document.open_fast(DWG)
open_ms = (time.perf_counter() - t0) * 1000
print(f"  打开耗时 {open_ms:7.0f} ms   实体 {len(d.registry):,}")
print(f"  原始路径 {d.path}")
print(f"  转换缓存 {d.dxf_source}")
print(f"  临时 DXF 存在 = {Path(d.dxf_source).is_file()}")

print()
print("=" * 76)
print("5. 内容一致性")
print("=" * 76)
ok = True


def check(name, cond, extra=""):
    global ok
    print(f"  [{'OK  ' if cond else 'FAIL'}] {name}"
          + (f"   {extra}" if extra else ""))
    ok = ok and cond


n_ok = len(d.registry) == N + 2
check("实体数一致", n_ok, f"{len(d.registry)} vs {N + 2}")

# AABB 与源 DXF 对比
d_src = Document.open_fast(DXF)
a1, a2 = d_src.registry.aabb, d.registry.aabb
n = min(len(a1), len(a2))
err = float(np.abs(a1[:n] - a2[:n]).max()) if n else 9e9
check("AABB 一致（<1e-6）", err < 1e-6, f"最大误差 {err:.3e}")

texts = [t for t in d.fast.text.tolist() if t]
check("中文 TEXT 无损", TITLE in texts, repr(TITLE))
check("中文 MTEXT 含 \\P", any(MTEXT.split("\\P")[0] in t for t in texts),
      f"文本 {len(texts)} 条")

names = d.layers.names()
check("图层名保留（中文）", "轮廓" in names and "中心线" in names, str(names))
check("轮廓层颜色 = 红", d.layers.resolve_color("轮廓", 256) == (255, 0, 0),
      str(d.layers.resolve_color("轮廓", 256)))
check("中心线层颜色 = 绿",
      d.layers.resolve_color("中心线", 256) == (0, 255, 0),
      str(d.layers.resolve_color("中心线", 256)))

b = d.bounds()
check("包围盒非退化", b[2] > b[0] and b[3] > b[1], f"{b}")

print()
print("=" * 76)
print("6. 保存回 DWG")
print("=" * 76)
t0 = time.perf_counter()
saved = d.save(DWG2)
save_ms = (time.perf_counter() - t0) * 1000
print(f"  保存耗时 {save_ms:7.0f} ms → {saved}")
check("产出文件非空", saved.is_file() and saved.stat().st_size > 0,
      f"{saved.stat().st_size / 1e6:.2f} MB" if saved.is_file() else "缺失")
check("确为 DWG 魔数", saved.read_bytes()[:6] == b"AC1032",
      repr(saved.read_bytes()[:6]))

print()
print("=" * 76)
print("6b. P1：DWG 目标版本可选")
print("=" * 76)
from app.io.dwg import DWG_VERSION, DWG_VERSIONS, normalize_version

# 版本名规范化：别名、大小写、未知值回退默认
check("默认版本在列表内", DWG_VERSION in DWG_VERSIONS, DWG_VERSION)
check("别名 R2007 → ACAD2007", normalize_version("R2007") == "ACAD2007",
      normalize_version("R2007"))
check("小写可识别", normalize_version("acad2013") == "ACAD2013",
      normalize_version("acad2013"))
check("未知版本回退默认", normalize_version("ACAD9999") == DWG_VERSION,
      normalize_version("ACAD9999"))
check("空值回退默认", normalize_version(None) == DWG_VERSION,
      normalize_version(None))

# 各版本魔数（ODA 输出文件头）。R2007=AC1021, R2010=AC1024,
# R2013=AC1027, R2018=AC1032；这里挑跨代的三档验证参数真的透传到 ODA。
MAGIC = {"ACAD2007": b"AC1021", "ACAD2013": b"AC1027", "ACAD2018": b"AC1032"}
DST = OUT / "_out_dwg_ver_%s.dwg"
for ver, magic in MAGIC.items():
    target = Path(str(DST) % ver)
    t0 = time.perf_counter()
    d.save(target, dwg_version=ver)
    ms = (time.perf_counter() - t0) * 1000
    got = target.read_bytes()[:6]
    check(f"存为 {ver} 文件头正确", got == magic,
          f"{got!r}  {ms:.0f} ms")
    reopened = Document.open_fast(target)
    check(f"存为 {ver} 可重新打开", len(reopened.registry) == N + 2,
          f"{len(reopened.registry):,}")
    reopened.close()
    target.unlink(missing_ok=True)


print()
print("=" * 76)
print("7. 重新打开保存的文件")
print("=" * 76)
d2 = Document.open_fast(saved)
check("二次往返实体数一致", len(d2.registry) == N + 2, str(len(d2.registry)))
a3 = d2.registry.aabb
err2 = float(np.abs(a1[:n] - a3[:n]).max()) if n else 9e9
check("二次往返 AABB 一致", err2 < 1e-6, f"最大误差 {err2:.3e}")
texts2 = [t for t in d2.fast.text.tolist() if t]
check("二次往返中文保留", TITLE in texts2)

print()
print("=" * 76)
print("8. 渲染")
print("=" * 76)
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

app = QGuiApplication.instance() or QGuiApplication(sys.argv)
from app import config
from app.render.camera import Camera
from app.render.pipeline import RenderPipeline

pipe = RenderPipeline()
pipe.ensure_built(d2)
im = QImage(1200, 800, QImage.Format.Format_ARGB32_Premultiplied)
im.fill(QColor(*config.BG_COLOR))
cam = Camera()
cam.fit(*d2.bounds(), 1200, 800)
p = QPainter(im)
for _ in range(12):
    pipe.render(p, d2, cam, 1200, 800)
    if pipe.last_cold == 0:
        break
p.end()
arr = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
    800, im.bytesPerLine() // 4, 4)[:800, :1200, :3]
ink = int((arr.max(axis=2) > config.BG_COLOR[0] + 10).sum())
check("渲染有内容", ink > 10000, f"{ink:,} 非背景像素")

# 清理
for pth in (DXF, DWG, DWG2):
    pth.unlink(missing_ok=True)
d.close()
d2.close()

print()
print("=" * 76)
print("全部通过" if ok else "有失败项")
print("=" * 76)
