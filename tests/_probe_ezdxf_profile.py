"""剖析 ezdxf.readfile 的真实热点。

目的：在「重写解析器」之前，确认 7.4s 里是否有可以廉价摘掉的热点
（例如某个 O(n²) 的容器、某个可关闭的校验、某个可向量化的循环）。
若有，可能不用重写就能拿回 2–3×。
"""
import cProfile
import pstats
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ezdxf

OUT = Path(r"D:\opencode\CAD_Easy\tests\_out_prof.dxf")
N = 50_000


def build_file():
    if OUT.exists():
        return
    print(f"生成 {N:,} 实体 ...")
    doc = ezdxf.new("R2018")
    m = doc.modelspace()
    for i in range(N):
        x = (i % 400) * 50.0
        y = (i // 400) * 50.0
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
    doc.saveas(str(OUT), encoding="utf-8")


build_file()
print(f"文件 {OUT.stat().st_size/1e6:.1f} MB   {N:,} 实体")
print("=" * 74)

# 线性度检验
for n_test in (12_500, 25_000, 50_000):
    sub = Path(str(OUT).replace(".dxf", f"_{n_test}.dxf"))
    if not sub.exists():
        d = ezdxf.readfile(str(OUT))
        msp = d.modelspace()
        # 从大文件里裁出前 n_test 个实体
        d2 = ezdxf.new("R2018")
        m2 = d2.modelspace()
        for i, e in enumerate(msp):
            if i >= n_test:
                break
            e2 = e.copy()
            m2.add_entity(e2)
        d2.saveas(str(sub), encoding="utf-8")
        d = d2 = None

    t0 = time.perf_counter()
    dd = ezdxf.readfile(str(sub))
    ms = (time.perf_counter() - t0) * 1000
    cnt = len(dd.modelspace())
    print(f"  {cnt:7,} 实体  {ms:8.0f} ms   {ms*1000/max(cnt,1):5.1f} µs/实体")
    dd = None
    sub.unlink(missing_ok=True)

print()
print("=" * 74)
print("cProfile：50k 实体")
print("=" * 74)

pr = cProfile.Profile()
pr.enable()
doc = ezdxf.readfile(str(OUT))
pr.disable()

st = pstats.Stats(pr)
st.sort_stats("cumulative")
print("\n--- 按累计时间前 25 ---")
st.print_stats(25)

print("\n--- 按自身时间前 20 ---")
st.sort_stats("tottime")
st.print_stats(20)

OUT.unlink(missing_ok=True)
