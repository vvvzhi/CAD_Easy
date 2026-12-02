"""M3 验收：捕捉引擎（P5 ≤5ms/帧）。

判据（对应 ARCHITECTURE.md §2.1 的 P5 与 §5.6）：
    1. 八种捕捉模式各有精确结果（端点/交点/中点/圆心/象限点/垂足/切点/最近点）
    2. 栅格捕捉只在「栅格可见 + 显式开启」时生效
    3. 所有捕捉点与解析式期望值之差 < 1e-9（不是像素近似）
    4. 优先级裁决：端点 > 交点 > 中点 > 圆心 > 象限点 > 垂足 > 切点 > 最近点 > 栅格
       同优先级下取距离最近者
    5. 容差边界：容差内命中、容差外不命中
    6. P5：200k 图纸上 20 次查询，**最大值** ≤5ms
    7. 候选按 AABB 距离自然截止，不会因实体巨大而漏掉近处的捕捉点
    8. 已删除实体不参与捕捉
    9. 复合实体（INSERT/DIMENSION）的子图元能捕到端点

为什么 P5 取 20 次的最大值而不是中位数：
    捕捉在每次鼠标移动时执行，一次 30ms 的尖峰就是一次肉眼可见的卡顿。
    中位数会把这种尖峰平均掉，掩盖真正的问题。
"""

import math
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ezdxf

from app import config
from app.interact import snap as S
from app.interact.snap import SnapEngine
from app.kernel.document import Document
from app.render.pipeline import _fast_kinds

HERE = Path(__file__).resolve().parent
BIG = HERE / "_bench_big.dxf"
TMP = HERE / "_snap_tmp.dxf"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


# ══════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════

def make_fixture():
    """构造一张覆盖所有几何类型的小图纸。"""
    d = ezdxf.new("R2018")
    m = d.modelspace()
    # A1/A2：交叉直线（交点 + 端点 + 中点都在 (5,0)）
    m.add_line((0, 0), (10, 0), dxfattribs={"handle": "A1"})
    m.add_line((5, -5), (5, 5), dxfattribs={"handle": "A2"})
    # A3：圆心 (20,0) r=4（切点测试用）
    m.add_circle((20, 0), 4, dxfattribs={"handle": "A3"})
    # A4：弧 0°→90°
    m.add_arc((40, 0), 5, 0, 90, dxfattribs={"handle": "A4"})
    # A5：多段线（一段直线）
    m.add_lwpolyline([(60, 0, 0, 0, 0), (70, 0, 0, 0, 0)],
                     format="xyseb", dxfattribs={"handle": "A5"})
    # A6：椭圆，中心 (100,0)，主轴向 10，短长轴比 0.5
    m.add_ellipse((100, 0), major_axis=(10, 0), ratio=0.5,
                  dxfattribs={"handle": "A6"})
    # A7：孤立直线，中点不与任何交点重合
    m.add_line((0, 100), (10, 100), dxfattribs={"handle": "A7"})
    # A8：带凸度的多段线（一段半圆），测凸度中点
    m.add_lwpolyline([(130, 0, 0, 0, 1.0), (140, 0, 0, 0, 0)],
                     format="xyseb", dxfattribs={"handle": "A8"})
    d.saveas(TMP)


def angle_span(a0: float, a1: float) -> float:
    span = (a1 - a0) % 360.0
    return 360.0 if span < 1e-9 else span


# ══════════════════════════════════════════════════════════════
# 主流程
# ══════════════════════════════════════════════════════════════

def main() -> int:
    if not BIG.exists():
        print(f"缺少基准图纸 {BIG.name}（见 tests/bench_m0.py 生成）")
        return 1

    make_fixture()
    doc = Document.open_fast(TMP)
    F = doc.fast
    kinds = _fast_kinds(F.types)
    eng = SnapEngine()
    SCALE = 10.0          # 10 像素/世界单位
    TOL_PX = float(config.SNAP_PIXEL_RADIUS)
    TOL = TOL_PX / SCALE  # 世界容差 = 1.2

    print("=" * 78)
    print("1. 八种捕捉模式的精确结果")
    print("=" * 78)
    print(f"  夹具 {len(F)} 实体，容差 {TOL_PX}px = {TOL} 世界单位")

    def query(x, y, base=None, grid_step=0.0):
        return eng.query(doc, x, y, TOL_PX, SCALE, base=base,
                         grid_step=grid_step, kinds=kinds)

    def expect(label, qt, kind, xy, base=None, grid_step=0.0, eps=1e-9):
        got = query(qt[0], qt[1], base=base, grid_step=grid_step)
        if got is None:
            check(label, False, "无捕捉结果")
            return None
        ok = (got.kind == kind
              and abs(got.x - xy[0]) <= eps
              and abs(got.y - xy[1]) <= eps)
        detail = (f"{got.kind} ({got.x:.12f}, {got.y:.12f})"
                  if not ok else f"{got.kind} 精度 {abs(got.x - xy[0]):.1e}")
        check(label, ok, detail)
        return got

    # ---- 端点 ----
    expect("端点：线起点", (0.3, 0.2), "endpoint", (0.0, 0.0))
    expect("端点：线终点", (9.8, -0.1), "endpoint", (10.0, 0.0))
    expect("端点：弧 0°", (45.1, 0.1), "endpoint", (45.0, 0.0))
    expect("端点：弧 90°", (40.1, 5.1), "endpoint", (40.0, 5.0))
    expect("端点：多段线顶点", (60.1, -0.1), "endpoint", (60.0, 0.0))

    # ---- 交点 ----
    expect("交点：两线正交", (5.1, 0.05), "intersection", (5.0, 0.0))

    # ---- 中点 ----
    expect("中点：孤立直线", (5.1, 100.1), "midpoint", (5.0, 100.0))
    expect("中点：多段线直线段", (65.1, 0.1), "midpoint", (65.0, 0.0))
    c45 = 5.0 * math.cos(math.radians(45))
    expect("中点：圆弧 45°", (40 + c45 + 0.1, c45 + 0.1),
           "midpoint", (40 + c45, c45))
    # 凸度 1.0 = 半圆，圆心 (135,0) r=5。DXF 里凸度 > 0 是**逆时针**，
    # 弦从 (130,0) 指向 (140,0)，逆时针绕过圆心必然走**下方**，
    # 所以弧中点在 (135, -5) 而不是 (135, +5)。
    expect("中点：凸度半圆", (135.1, -5.1), "midpoint", (135.0, -5.0))
    expect("端点：凸度半圆起止", (130.05, 0.05), "endpoint", (130.0, 0.0))

    # ---- 圆心 ----
    expect("圆心：圆", (20.2, 0.1), "center", (20.0, 0.0))
    expect("圆心：椭圆", (100.2, 0.1), "center", (100.0, 0.0))

    # ---- 象限点 ----
    expect("象限点：圆右", (24.1, 0.1), "quadrant", (24.0, 0.0))
    expect("象限点：圆上", (19.9, 4.05), "quadrant", (20.0, 4.0))
    expect("象限点：椭圆长轴", (110.1, 0.1), "quadrant", (110.0, 0.0))
    expect("象限点：椭圆短轴", (100.1, 5.1), "quadrant", (100.0, 5.0))

    # ---- 垂足 ----
    expect("垂足：到水平线", (2.0, 0.3), "perpendicular", (2.0, 0.0),
           base=(2.0, 8.0))

    # ---- 切点 ----
    eng.types.add("tangent")
    alpha = math.acos(4.0 / 10.0)
    for sgn, tag in ((1.0, "左"), (-1.0, "右")):
        ang = math.pi / 2 + sgn * alpha
        tx, ty = 20.0 + 4.0 * math.cos(ang), 4.0 * math.sin(ang)
        expect(f"切点：{tag}", (tx + 0.05 * sgn, ty + 0.05), "tangent",
               (tx, ty), base=(20.0, 10.0), eps=1e-9)
    eng.types.discard("tangent")

    # ---- 最近点 ----
    eng.types.add("nearest")
    expect("最近点：线上任意点", (3.3, 0.4), "nearest", (3.3, 0.0))
    eng.types.discard("nearest")

    print()
    print("=" * 78)
    print("2. 栅格捕捉：只在「可见 + 开启」时生效")
    print("=" * 78)
    eng.types.add("grid")
    expect("栅格：空处吸附到 1.0 网格", (300.1, 300.1), "grid",
           (300.0, 300.0), grid_step=1.0)
    got = query(300.1, 300.1, grid_step=0.0)
    check("栅格：步长 0 不捕捉", got is None, str(got))
    eng.types.discard("grid")
    got = query(300.1, 300.1, grid_step=1.0)
    check("栅格：模式关闭不捕捉", got is None, str(got))
    eng.types.add("grid")
    # 栅格优先级最低：实体上有点时不能被栅格抢走
    got = query(10.0, 0.0, grid_step=1.0)
    check("栅格：优先级最低（端点赢）",
          got is not None and got.kind == "endpoint",
          str(got.kind) if got else "None")
    eng.types.discard("grid")

    print()
    print("=" * 78)
    print("3. 优先级裁决")
    print("=" * 78)
    # (5,0) 同时是两条线的中点、两条线的交点
    got = query(5.0, 0.1)
    check("交点压过中点（同一点）", got is not None and got.kind == "intersection",
          str(got.kind) if got else "None")
    # 端点 vs 最近点：光标贴近端点
    eng.types.add("nearest")
    got = query(0.05, 0.05)
    check("端点压过最近点", got is not None and got.kind == "endpoint",
          str(got.kind) if got else "None")
    eng.types.discard("nearest")
    # 圆心 (20,0) 在圆内，无切点/垂足竞争
    got = query(20.05, 0.05)
    check("圆心优先于象限点", got is not None and got.kind == "center",
          str(got.kind) if got else "None")

    print()
    print("=" * 78)
    print("4. 容差边界")
    print("=" * 78)
    got = query(10.0, TOL * 0.95)
    check("容差内 0.95×TOL 命中", got is not None, str(got.kind) if got else "None")
    got = query(10.0, TOL * 1.05)
    check("容差外 1.05×TOL 不命中", got is None, str(got) if got else "None")

    print()
    print("=" * 78)
    print("5. 自然截止：长条实体不会被 AABB 中心距挤掉")
    print("=" * 78)
    # 一条从 (-10000,0) 到 (10000,0) 的超长线，AABB 中心在 (0,0)。
    # 光标放在它的右端点 (10000,0) 附近：按 **AABB 中心距**算有 10000，
    # 排在所有 200k 候选的最后（若按中心距截断就会被丢掉）；
    # 按 **AABB 边距**算是 0.05，正好是最近的实体之一。
    doc2 = ezdxf.new("R2018")
    doc2.modelspace().add_line((-10000, 0), (10000, 0),
                               dxfattribs={"handle": "B1"})
    doc2.saveas(TMP)
    d2 = Document.open_fast(TMP)
    e2 = SnapEngine()
    e2.types = {"endpoint", "midpoint", "center", "quadrant"}
    got = e2.query(d2, 9999.95, 0.05, 12.0, 10.0)
    check("超长线的端点能捕到（AABB 边距而非中心距）",
          got is not None and got.kind == "endpoint"
          and abs(got.x - 10000.0) < 1e-9 and abs(got.y) < 1e-9,
          f"{got.kind} ({got.x:.3f}, {got.y:.3f})" if got else "None")
    # 线中点 (0,0)：同样能捕到（中心距恰好也是 0，反转不了这个用例，
    # 所以额外验证 AABB 边距在「点在线上但远离两端」时也为 0）
    got = e2.query(d2, 0.05, 0.05, 12.0, 10.0)
    check("超长线的中点能捕到",
          got is not None and got.kind == "midpoint"
          and abs(got.x) < 1e-9 and abs(got.y) < 1e-9,
          f"{got.kind} ({got.x:.3f}, {got.y:.3f})" if got else "None")

    print()
    print("=" * 78)
    print("6. 已删除实体不参与捕捉")
    print("=" * 78)
    doc3 = ezdxf.new("R2018")
    doc3.modelspace().add_line((0, 0), (10, 0), dxfattribs={"handle": "D1"})
    doc3.saveas(TMP)
    d3 = Document.open_fast(TMP)
    e3 = SnapEngine()
    got = e3.query(d3, 0.05, 0.05, 12.0, 10.0)
    check("删除前能捕到端点", got is not None, str(got.kind) if got else "None")
    # 逻辑删除：spatial 层排除 + _dead_rows
    d3.spatial.remove_override(0)
    d3._dead_rows = {0}
    got = e3.query(d3, 0.05, 0.05, 12.0, 10.0)
    check("逻辑删除后不参与捕捉", got is None, str(got) if got else "None")

    print()
    print("=" * 78)
    print("7. 复合实体（INSERT）子图元端点")
    print("=" * 78)
    doc4 = ezdxf.new("R2018")
    blk = doc4.blocks.new("B1")
    blk.add_line((0, 0), (5, 0))
    doc4.modelspace().add_blockref("B1", (100, 100),
                                   dxfattribs={"handle": "F1"})
    doc4.saveas(TMP)
    d4 = Document.open_fast(TMP)
    print(f"  实体 {len(d4.fast)} 个，类型 {[t.decode() for t in d4.fast.types]}")
    e4 = SnapEngine()
    # INSERT 基点 (100,100)，块内线 (0,0)→(5,0) → 世界 (100,100)→(105,100)
    got = e4.query(d4, 105.05, 100.05, 12.0, 10.0)
    ok = got is not None and got.kind == "endpoint" \
        and abs(got.x - 105.0) < 1e-9 and abs(got.y - 100.0) < 1e-9
    check("INSERT 内的直线端点能捕到", ok,
          f"{got.kind} ({got.x:.9f}, {got.y:.9f})" if got else "None")

    print()
    print("=" * 78)
    print("8. P5：200k 图纸捕捉耗时（20 次取最大值）")
    print("=" * 78)
    t0 = time.perf_counter()
    big = Document.open_fast(BIG)
    print(f"  open_fast  {(time.perf_counter() - t0) * 1000:8.0f} ms"
          f"  {len(big.fast):,} 实体")
    bkinds = _fast_kinds(big.fast.types)
    beng = SnapEngine()
    xmin, ymin, xmax, ymax = big.bounds()
    w, h = xmax - xmin, ymax - ymin

    # 三种典型视图：全图 / 中等 / 放大
    views = []
    sc_full = min(1600.0 / max(w, 1e-12), 900.0 / max(h, 1e-12))
    views.append(("全图", sc_full, (xmin + xmax) / 2, (ymin + ymax) / 2))
    for tag, frac in (("中等", 0.02), ("放大", 0.0005)):
        sc = sc_full / frac
        views.append((tag, sc, xmin + w * 0.5, ymin + h * 0.5))

    random.seed(20261127)
    worst = 0.0
    for tag, sc, cx, cy in views:
        times = []
        hits = 0
        for _ in range(20):
            # 在视口内随机取点（±200px 对应的世界距离）
            ox = (random.random() - 0.5) * 400.0 / sc
            oy = (random.random() - 0.5) * 400.0 / sc
            got = beng.query(big, cx + ox, cy + oy, TOL_PX, sc,
                             kinds=bkinds)
            times.append(beng.last_ms)
            if got is not None:
                hits += 1
        mx = max(times)
        worst = max(worst, mx)
        print(f"  {tag:4s} scale={sc:10.4f}  max={mx:6.3f} ms  "
              f"med={sorted(times)[10]:6.3f} ms  命中 {hits}/20")
    check("P5 ≤5ms/帧（20 次最大值）", worst <= 5.0, f"最差 {worst:.3f} ms")

    # 只开交点是最坏情况
    beng.types = {"intersection"}
    worst_i = 0.0
    for tag, sc, cx, cy in views:
        times = []
        for _ in range(20):
            ox = (random.random() - 0.5) * 400.0 / sc
            oy = (random.random() - 0.5) * 400.0 / sc
            beng.query(big, cx + ox, cy + oy, TOL_PX, sc, kinds=bkinds)
            times.append(beng.last_ms)
        worst_i = max(worst_i, max(times))
    check("P5 仅交点模式 ≤5ms", worst_i <= 5.0, f"最差 {worst_i:.3f} ms")

    # 全模式 + 基准点（垂足/切点也开）
    beng.types = {"endpoint", "intersection", "midpoint", "center",
                  "quadrant", "perpendicular", "tangent", "nearest"}
    worst_all = 0.0
    for tag, sc, cx, cy in views:
        times = []
        for _ in range(20):
            ox = (random.random() - 0.5) * 400.0 / sc
            oy = (random.random() - 0.5) * 400.0 / sc
            beng.query(big, cx + ox, cy + oy, TOL_PX, sc,
                       base=(cx, cy), grid_step=1.0, kinds=bkinds)
            times.append(beng.last_ms)
        worst_all = max(worst_all, max(times))
    check("P5 全模式（含垂足/切点/最近点/栅格）≤5ms",
          worst_all <= 5.0, f"最差 {worst_all:.3f} ms")

    print()
    print("=" * 78)
    print("9. 无副作用的边界情况")
    print("=" * 78)
    got = beng.query(None, 0, 0, TOL_PX, SCALE)
    check("doc=None 返回 None", got is None)
    got = beng.query(big, 0, 0, TOL_PX, 0.0)
    check("scale=0 返回 None", got is None)
    got = beng.query(big, 0, 0, TOL_PX, -1.0)
    check("负 scale 返回 None", got is None)
    # 空白处（远离任何实体）
    got = beng.query(big, xmax + 1e6, ymax + 1e6, TOL_PX, SCALE,
                     kinds=bkinds)
    check("空白处返回 None", got is None, str(got) if got else "None")

    for f in (TMP,):
        try:
            f.unlink()
        except OSError:
            pass

    print()
    print("=" * 78)
    ok = sum(1 for _n, o, _d in results if o)
    total = len(results)
    print(f"结论：{ok}/{total} 通过")
    if ok != total:
        print("失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"  - {name}  {detail}")
    print("=" * 78)
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
