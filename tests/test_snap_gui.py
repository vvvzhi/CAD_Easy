"""M3 GUI 实测：真实窗口 + 真实鼠标事件下的捕捉行为与帧预算。

判据（用户看得见的行为）：
    1. 鼠标移动到端点附近，捕捉标记出现且类型正确
    2. 画线时落点精确落在捕捉点上（不是光标像素位置）
    3. 预览终点跟着捕捉点走（不割裂）
    4. F3 关闭捕捉后不再吸附
    5. 捕捉开着时帧预算不退化（P2 55fps）
    6. 捕捉标记不进瓦片缓存（瓦片缓存命中率不变）
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from app.kernel.document import Document
from app.ui.canvas import Canvas

HERE = Path(__file__).resolve().parent
BIG = HERE / "_bench_big.dxf"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


def move(cv, sx, sy):
    e = QMouseEvent(QMouseEvent.Type.MouseMove, QPointF(sx, sy),
                    QPointF(sx, sy), Qt.MouseButton.NoButton,
                    Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
    cv.mouseMoveEvent(e)


def click(cv, sx, sy):
    for typ in (QMouseEvent.Type.MouseButtonPress,
                QMouseEvent.Type.MouseButtonRelease):
        e = QMouseEvent(typ, QPointF(sx, sy), QPointF(sx, sy),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier)
        if typ == QMouseEvent.Type.MouseButtonPress:
            cv.mousePressEvent(e)
        else:
            cv.mouseReleaseEvent(e)


def key(cv, k):
    from PySide6.QtGui import QKeyEvent
    e = QKeyEvent(QKeyEvent.Type.KeyPress, k, Qt.KeyboardModifier.NoModifier)
    cv.keyPressEvent(e)


def render_frame(cv):
    from PySide6.QtGui import QPainter, QPixmap
    pm = QPixmap(cv.width(), cv.height())
    t0 = time.perf_counter()
    p = QPainter(pm)
    cv.render(p, QPoint(0, 0))
    p.end()
    return (time.perf_counter() - t0) * 1000


def main() -> int:
    if not BIG.exists():
        print(f"缺少基准图纸 {BIG.name}")
        return 1

    app = QApplication.instance() or QApplication(sys.argv)
    cv = Canvas()
    cv.resize(1600, 900)

    print("=" * 78)
    print("1. 打开 200k 文档并构建瓦片")
    print("=" * 78)
    t0 = time.perf_counter()
    doc = Document.open_fast(BIG)
    cv.set_document(doc)
    cv.show()
    open_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    prepare_ms = cv.prepare()
    print(f"  打开 {open_ms:.0f} ms  瓦片 {prepare_ms:.0f} ms  "
          f"{len(doc.fast):,} 实体")
    check("文档已绑定", cv.document is doc)
    check("捕捉默认开启", cv.snap_enabled)

    # 找一条实体的端点，换算到屏幕
    F = doc.fast
    row = None
    for r in range(len(F)):
        if F.types[r] == b"LINE":
            row = r
            break
    check("找到一条 LINE", row is not None, str(row))
    ex, ey = float(F.p0x[row]), float(F.p0y[row])
    vw, vh = cv.width(), cv.height()

    # ═══ 必须先缩放到「能看清」的尺度 ═══
    # 全图缩放时 1 像素 ≈ 25 个世界单位（这张图宽 4 万单位），12px 的捕捉
    # 半径等于 300 个世界单位——附近有成千上万个端点，「吸到指定的那个」
    # 无从谈起。真实用户要捕捉端点，一定是先放大到能分辨的尺度。
    # 这里把视口对准该端点、跨度 10 个世界单位 → scale ≈ 90 px/单位，
    # 12px 半径只有 0.13 个世界单位，附近确实只有这一个端点。
    cv.camera.fit(ex - 5.0, ey - 5.0, ex + 5.0, ey + 5.0, vw, vh)
    sx, sy = cv.camera.world_to_screen(ex, ey, vw, vh)
    print(f"  端点世界 ({ex:.3f}, {ey:.3f}) → 屏幕 ({sx:.1f}, {sy:.1f})"
          f"   scale={cv.camera.scale:.3f} px/单位")
    print(f"  捕捉半径 {cv.snap_tolerance_px():.0f}px = "
          f"{cv.snap_tolerance_px() / cv.camera.scale:.4f} 世界单位")
    check("端点在视口内", 0 <= sx < vw and 0 <= sy < vh,
          f"({sx:.0f},{sy:.0f}) in {vw}x{vh}")

    print()
    print("=" * 78)
    print("2. 鼠标移到端点附近 → 捕捉标记出现")
    print("=" * 78)
    move(cv, sx + 4, sy + 4)          # 偏差 4px，在 12px 半径内
    hit = cv._snap_hit
    print(f"  捕捉结果 {hit}")
    check("捕捉到端点", hit is not None and hit.kind == "endpoint",
          hit.kind if hit else "None")
    check("捕捉点与解析端点重合",
          hit is not None and abs(hit.x - ex) < 1e-9
          and abs(hit.y - ey) < 1e-9,
          f"({hit.x:.12f}, {hit.y:.12f})" if hit else "None")
    check("捕捉距离 ≤12px", hit is not None and hit.dist_px <= 12.0,
          f"{hit.dist_px:.2f}px" if hit else "None")
    check("命中的就是这条线", hit is not None and hit.handle ==
          doc.registry.handle_of(row),
          f"{hit.handle if hit else None} vs {doc.registry.handle_of(row)}")

    print()
    print("=" * 78)
    print("3. 画线：落点精确吸到端点")
    print("=" * 78)
    n_before = len(doc.fast)
    cv.set_tool("line")
    # 起点：点在端点附近（偏差 5px）→ 应吸到端点
    click(cv, sx + 5, sy + 5)
    check("第一个点已记录", len(cv._tool_pts) == 1, str(len(cv._tool_pts)))
    if cv._tool_pts:
        p0 = cv._tool_pts[0]
        check("起点精确落在端点",
              abs(p0[0] - ex) < 1e-9 and abs(p0[1] - ey) < 1e-9,
              f"({p0[0]:.12f}, {p0[1]:.12f})")

    # 终点：另一个屏幕位置
    move(cv, sx + 120, sy + 60)
    click(cv, sx + 120, sy + 60)
    check("直线已创建", len(doc.fast) == n_before + 1,
          f"{len(doc.fast)} vs {n_before}")
    if len(doc.fast) > n_before:
        F2 = doc.fast
        r = len(F2) - 1
        gx, gy = float(F2.p0x[r]), float(F2.p0y[r])
        check("新直线起点就是捕捉点",
              abs(gx - ex) < 1e-9 and abs(gy - ey) < 1e-9,
              f"({gx:.12f}, {gy:.12f})")
    cv.cancel_tool()

    print()
    print("=" * 78)
    print("4. 预览终点跟随捕捉点（不割裂）")
    print("=" * 78)
    cv.set_tool("line")
    cv._tool_pts = [(ex + 200, ey + 200)]
    move(cv, sx + 6, sy + 6)
    snapped = cv._cursor_snapped
    check("预览终点 = 捕捉点",
          abs(snapped[0] - ex) < 1e-9 and abs(snapped[1] - ey) < 1e-9,
          f"({snapped[0]:.9f}, {snapped[1]:.9f})")
    check("原始光标与捕捉点不同（确实吸附了）",
          abs(cv._cursor[0] - snapped[0]) > 0.0)
    cv.cancel_tool()

    print()
    print("=" * 78)
    print("5. F3 关闭捕捉后不再吸附")
    print("=" * 78)
    move(cv, sx + 4, sy + 4)
    on_hit = cv._snap_hit
    key(cv, Qt.Key.Key_F3)
    check("F3 已关闭捕捉", not cv.snap_enabled)
    move(cv, sx + 4, sy + 4)
    check("关闭后无捕捉标记", cv._snap_hit is None, str(cv._snap_hit))
    raw = cv._cursor
    check("关闭后落点就是原始光标位置",
          abs(raw[0] - cv._cursor_snapped[0]) < 1e-15)
    key(cv, Qt.Key.Key_F3)
    check("F3 已重新开启", cv.snap_enabled)
    move(cv, sx + 4, sy + 4)
    check("重新开启后恢复捕捉",
          cv._snap_hit is not None and cv._snap_hit.kind == on_hit.kind
          if on_hit else cv._snap_hit is not None)

    print()
    print("=" * 78)
    print("6. 帧预算：捕捉开着不拖累渲染")
    print("=" * 78)
    # 预热
    for _ in range(3):
        render_frame(cv)
    vals = []
    for i in range(20):
        move(cv, sx + (i % 7) - 3, sy + (i % 5) - 2)   # 触发捕捉重算
        vals.append(render_frame(cv))
    mx = max(vals)
    med = sorted(vals)[10]
    print(f"  含捕捉的一帧  max={mx:.1f} ms  med={med:.1f} ms")
    check("一帧 ≤18ms（P2 55fps）", mx <= 18.0, f"{mx:.1f} ms")

    # 把光标放到全图最密集处（全图缩放），测最坏情况
    cv.zoom_extents()
    check("缩放后有视口", cv.camera.scale > 0)
    # 缩放换档会重光栅化瓦片（一次性成本，与捕捉无关）。先画几帧让它
    # 收敛，再测稳态——否则量到的是 P4 首帧预算而不是 P2 稳态预算。
    for _ in range(4):
        render_frame(cv)
    vals2 = []
    for i in range(20):
        move(cv, 200 + i * 40, 400 + (i % 6) * 30)
        vals2.append(render_frame(cv))
    mx2 = max(vals2)
    print(f"  全图缩放一帧  max={mx2:.1f} ms  med={sorted(vals2)[10]:.1f} ms")
    check("全图缩放一帧 ≤18ms", mx2 <= 18.0, f"{mx2:.1f} ms")

    print()
    print("=" * 78)
    print("7. 捕捉不影响瓦片缓存命中")
    print("=" * 78)
    # 连画三帧（中间只移动鼠标、不编辑），瓦片应全部复用
    for _ in range(2):
        move(cv, 400, 400)
        render_frame(cv)
    st = cv.pipeline.render.__self__ if hasattr(cv.pipeline, "render") else None
    builds = 0
    orig = cv.pipeline.render

    def counting(*a, **kw):
        nonlocal builds
        r = orig(*a, **kw)
        if getattr(r, "rebuilt_tiles", 0):
            builds += getattr(r, "rebuilt_tiles", 0)
        return r

    cv.pipeline.render = counting
    for _ in range(3):
        move(cv, 420, 420)
        render_frame(cv)
    cv.pipeline.render = orig
    check("仅移动鼠标不重建瓦片", builds == 0, f"重建 {builds} 块")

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
    cv.close()
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
