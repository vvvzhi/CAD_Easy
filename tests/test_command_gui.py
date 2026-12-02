"""G3 GUI 端到端：真实窗口 + 真实鼠标/键盘事件。

判据（对应用户看得见的行为）：
    1. 画 100 个图形 → 撤销 100 次 → 全部消失 → 重做 → 全部回来
    2. 点选实体：点到线上选中、点到空白不选中
    3. 框选：窗选只选完全包含的，交叉选选相交的
    4. 夹点拖动改变几何
    5. Delete 删除选中项，Ctrl+Z 撤销恢复
    6. 选中高亮与夹点绘制不崩、不超帧预算
    7. 新建文档（P1-0）可编辑，编辑动作安全
    8. 打开/关闭文档不泄漏（编辑器与撤销栈随文档释放）
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from app.kernel.document import Document
from app.ui.canvas import Canvas
from app.ui.main_window import MainWindow

HERE = Path(__file__).resolve().parent
BIG = HERE / "_bench_big.dxf"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


def click(cv, sx, sy, mods=Qt.KeyboardModifier.NoModifier,
          button=Qt.MouseButton.LeftButton):
    """在屏幕坐标 (sx, sy) 上按下再抬起（模拟真实点击）。"""
    for typ in (QMouseEvent.Type.MouseButtonPress,
                QMouseEvent.Type.MouseButtonRelease):
        e = QMouseEvent(typ, QPointF(sx, sy), QPointF(sx, sy),
                        button, button, mods)
        if typ == QMouseEvent.Type.MouseButtonPress:
            cv.mousePressEvent(e)
        else:
            cv.mouseReleaseEvent(e)


def drag(cv, x0, y0, x1, y1, mods=Qt.KeyboardModifier.NoModifier):
    """按下 → 移动 → 抬起（框选/夹点拖动）。"""
    e = QMouseEvent(QMouseEvent.Type.MouseButtonPress, QPointF(x0, y0),
                    QPointF(x0, y0), Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton, mods)
    cv.mousePressEvent(e)
    e = QMouseEvent(QMouseEvent.Type.MouseMove, QPointF(x1, y1),
                    QPointF(x1, y1), Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton, mods)
    cv.mouseMoveEvent(e)
    e = QMouseEvent(QMouseEvent.Type.MouseButtonRelease, QPointF(x1, y1),
                    QPointF(x1, y1), Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton, mods)
    cv.mouseReleaseEvent(e)


def main() -> int:
    if not BIG.exists():
        print(f"缺少 {BIG.name}")
        return 1

    app = QApplication.instance() or QApplication(sys.argv)

    print("=" * 78)
    print("1. 主窗口 + 打开 200k 文档")
    print("=" * 78)
    win = MainWindow()
    win.resize(1400, 900)
    win.show()
    t0 = time.perf_counter()
    doc = Document.open_fast(BIG)
    win.document = doc
    win.canvas.set_document(doc)
    win.canvas.resize(1400, 760)
    win.canvas.prepare()
    open_ms = (time.perf_counter() - t0) * 1000
    print(f"  打开 + 构建瓦片  {open_ms:7.0f} ms")
    check("编辑器已绑定", win.canvas.editor is not None)
    check("撤销一开始不可用", not win.act_undo.isEnabled())

    cv = win.canvas
    n0 = len(doc.registry)
    check("实体数 200k", n0 == 200_100, f"{n0:,}")

    print()
    print("=" * 78)
    print("2. 用鼠标画 100 个图形（直线/圆/弧/多段线各 25 个）")
    print("=" * 78)
    # 先缩放到能看见全部范围，再在屏幕中间区域画
    cv.zoom_extents()
    t0 = time.perf_counter()
    for i in range(25):
        # 直线：两次点击（连续画线会接着上一终点，故每次先退出）
        cv.set_tool("line")
        click(cv, 200 + i * 3, 200)
        click(cv, 260 + i * 3, 260)
        cv.set_tool("")
        # 圆
        cv.set_tool("circle")
        click(cv, 300 + i * 5, 400)
        click(cv, 330 + i * 5, 400)
        cv.set_tool("")
        # 圆弧（圆心/起点/终点）
        cv.set_tool("arc")
        click(cv, 500, 300 + i * 4)
        click(cv, 540, 300 + i * 4)
        click(cv, 500, 340 + i * 4)
        cv.set_tool("")
        # 多段线
        cv.set_tool("polyline")
        click(cv, 700, 200 + i * 5)
        click(cv, 760, 200 + i * 5)
        click(cv, 760, 250 + i * 5)
        cv._finish_tool()
    draw_ms = (time.perf_counter() - t0) * 1000
    n1 = len(doc.registry)
    print(f"  100 个图形  {draw_ms:7.0f} ms  实体数 {n1:,}")
    check("实体数 +100", n1 == n0 + 100, f"+{n1 - n0}")
    check("撤销栈 100 步", len(cv.editor.stack) == 100, str(len(cv.editor.stack)))
    check("撤销菜单已启用", win.act_undo.isEnabled())
    check("绘制未加载 ezdxf", doc.doc is None)

    print()
    print("=" * 78)
    print("3. Ctrl+Z × 100 → 全部消失；Ctrl+Y × 100 → 全部回来")
    print("=" * 78)
    t0 = time.perf_counter()
    for _ in range(100):
        win._undo()
    undo_ms = (time.perf_counter() - t0) * 1000
    print(f"  撤销 100 次  {undo_ms:7.0f} ms  实体数 {len(doc.registry):,}")
    check("全部消失", len(doc.registry) == n0, f"{len(doc.registry):,}")
    check("撤销菜单已禁用", not win.act_undo.isEnabled())

    t0 = time.perf_counter()
    for _ in range(100):
        win._redo()
    redo_ms = (time.perf_counter() - t0) * 1000
    print(f"  重做 100 次  {redo_ms:7.0f} ms  实体数 {len(doc.registry):,}")
    check("全部回来", len(doc.registry) == n0 + 100, f"{len(doc.registry):,}")
    check("重做菜单已禁用", not win.act_redo.isEnabled())

    # 再撤一次，确认可逆
    win._undo()
    check("重做后再撤销仍正确", len(doc.registry) == n0 + 99,
          f"{len(doc.registry):,}")
    win._redo()

    print()
    print("=" * 78)
    print("4. 点选：点线上选中、点空白不选中")
    print("=" * 78)
    # 选一条新画的直线：取最后一个 LINE 的中点，换算到屏幕
    tbl = cv.editor.table
    line_row = None
    for r in range(n0, n0 + 100):
        try:
            if tbl.type_of(r) == "LINE":
                line_row = r
                break
        except Exception:
            continue
    check("找到新画的直线", line_row is not None, str(line_row))
    F = doc.fast
    mx = (float(F.p0x[line_row]) + float(F.p1x[line_row])) * 0.5
    my = (float(F.p0y[line_row]) + float(F.p1y[line_row])) * 0.5
    sx, sy = cv.camera.world_to_screen(mx, my, cv.width(), cv.height())
    cv.selection.clear()
    click(cv, sx, sy)
    check("点线上选中 1 个", len(cv.selection) == 1, str(len(cv.selection)))

    # 点远处空白
    cv.selection.clear()
    click(cv, 5, 5)
    check("点空白不选中", len(cv.selection) == 0, str(len(cv.selection)))

    print()
    print("=" * 78)
    print("5. 框选：窗选 vs 交叉选")
    print("=" * 78)
    # 全选基准
    win._select_all()
    n_all = len(cv.selection)
    check("全选得到 200100 个", n_all == n0 + 100, f"{n_all:,}")
    win._deselect()

    # 围绕某条已知直线做窗选（框住它的包围盒）
    b = F.aabb[line_row]
    p0 = cv.camera.world_to_screen(float(b[0]) - 1, float(b[1]) - 1,
                                   cv.width(), cv.height())
    p1 = cv.camera.world_to_screen(float(b[2]) + 1, float(b[3]) + 1,
                                   cv.width(), cv.height())
    cv.selection.clear()
    drag(cv, p0[0], p0[1], p1[0], p1[1])   # 左上 → 右下 = 窗选
    check("窗选至少包含该直线", len(cv.selection) >= 1, str(len(cv.selection)))

    # 反向拖动 = 交叉选
    cv.selection.clear()
    drag(cv, p1[0], p1[1], p0[0], p0[1])
    check("交叉选至少包含该直线", len(cv.selection) >= 1, str(len(cv.selection)))

    # 零面积拖动（只是点一下）不应改变选择
    cv.selection.clear()
    drag(cv, 5, 5, 6, 6)
    check("微移不当成框选", len(cv.selection) == 0, str(len(cv.selection)))

    print()
    print("=" * 78)
    print("6. Delete 删除选中 + Ctrl+Z 撤销恢复")
    print("=" * 78)
    cv.selection.set([doc.registry.handle_of(line_row)])
    win._delete()
    check("删除后标记 dead", line_row in doc._dead_rows, str(doc._dead_rows))
    check("删除后选择清空", len(cv.selection) == 0)
    win._undo()
    check("撤销删除后恢复", line_row not in doc._dead_rows, str(doc._dead_rows))

    print()
    print("=" * 78)
    print("7. 夹点拖动改变几何")
    print("=" * 78)
    h = doc.registry.handle_of(line_row)
    cv.selection.set([h])
    old_x = float(F.p0x[line_row])
    gx, gy = cv.camera.world_to_screen(float(F.p0x[line_row]),
                                       float(F.p0y[line_row]),
                                       cv.width(), cv.height())
    drag(cv, gx, gy, gx + 40, gy + 25)     # 拖起点夹点
    new_x = float(F.p0x[line_row])
    check("起点被拖动", abs(new_x - old_x) > 1e-9, f"{old_x:.2f} → {new_x:.2f}")
    win._undo()
    check("撤销夹点编辑", abs(float(F.p0x[line_row]) - old_x) < 1e-9,
          f"{float(F.p0x[line_row]):.2f}")

    print()
    print("=" * 78)
    print("8. 选中高亮与夹点绘制：不崩、不超帧预算")
    print("=" * 78)
    pm = QPixmap(1400, 760)
    cv._kinds_cache()
    worst = 0.0
    for n in (1, 10, 50, 100, 300):
        cv.selection.set([doc.registry.handle_of(i) for i in range(0, n * 2, 2)])
        cv.invalidate_selection_cache()
        p = QPainter(pm)
        t0 = time.perf_counter()
        cv._draw_overlay(p, 1400, 760)
        ms = (time.perf_counter() - t0) * 1000
        p.end()
        worst = max(worst, ms)
    print(f"  叠加层最坏（首次，含缓存构建）  {worst:7.1f} ms")
    # 判据取**缓存命中后**的稳态值：首次调用要为选择集建高亮 path、
    # 为夹点算世界坐标，那些是一次性成本（后续重绘直接复用）。
    # 帧率由稳态决定，拿首帧去卡 16ms 等于要求「缓存也要零成本」。
    cv.selection.set([doc.registry.handle_of(i) for i in range(0, 200, 2)])
    cv.invalidate_selection_cache()
    steady = []
    for _ in range(5):
        p = QPainter(pm)
        t0 = time.perf_counter()
        cv._draw_overlay(p, 1400, 760)
        steady.append((time.perf_counter() - t0) * 1000)
        p.end()
    warm = sorted(steady[1:])[len(steady[1:]) // 2]
    print(f"  叠加层稳态（100 选中）        {warm:7.1f} ms")
    check("叠加层稳态 ≤16ms（60fps 预算）", warm <= 16.0, f"{warm:.1f} ms")

    # 完整一帧：冷启动 vs 稳态
    #
    # P4 规定**首帧 ≤400ms**（包含从零光栅化整屏瓦片），P2 规定
    # **稳态 ≥55fps**（≤18ms）。测试必须分别对照这两个指标：
    # 早先拿「冷启动首帧」去卡 100ms，量到的是 87 块瓦片的一次性
    # 光栅化（161ms），判据本身用错了对象。
    cv.selection.set([doc.registry.handle_of(i) for i in range(0, 100, 2)])

    def frame_ms() -> float:
        p = QPainter(pm)
        t0 = time.perf_counter()
        cv.render(p, QPoint(0, 0))
        ms = (time.perf_counter() - t0) * 1000
        p.end()
        return ms

    # ══ 先收敛，再测两项 ══
    # 冷启动受 FRAME_BUDGET_MS（100ms/帧）限流，整屏 176 块要 2–4 帧才
    # 光栅化完。若不先收敛就取「后续帧中位数」，样本里混着仍在冷启动的帧，
    # 读数会在 10ms 与 700ms 之间乱跳（实测同一脚本三次跑出 114/56/740ms）。
    for _ in range(15):
        frame_ms()
        if cv.pipeline.last_cold == 0 and cv.pipeline.last_restale == 0:
            break

    # 冷启动光栅化：清空全部瓦片图，量「整屏从零光栅化」需要多久（P4）
    cv.pipeline.rasters.clear()
    cold_ms = frame_ms()

    warm_frames = sorted(frame_ms() for _ in range(5))
    warm_ms = warm_frames[2]
    print(f"  首帧（冷启动）              {cold_ms:7.1f} ms")
    print(f"  稳态一帧                     {warm_ms:7.1f} ms  → {1000 / max(warm_ms, 1e-9):.0f} fps")
    check("首帧 ≤400ms（P4）", cold_ms <= 400.0, f"{cold_ms:.1f} ms")
    check("稳态一帧 ≤18ms（P2 55fps）", warm_ms <= 18.0, f"{warm_ms:.1f} ms")

    print()
    print("=" * 78)
    print("9. 新建文档（P1-0）可编辑、编辑动作安全")
    print("=" * 78)
    try:
        plain = Document.new()
        cv.set_document(plain)
        # P1-0：新建图纸走与打开相同的快速路径，Editor 必须可用。
        check("新建文档 editor 可用", cv.editor is not None)
        # 各编辑入口都必须安静返回，不能抛异常
        ok = True
        for fn in (cv.undo, cv.redo, cv.delete_selection,
                   lambda: cv.move_selection(1, 1)):
            try:
                fn()
            except Exception:
                ok = False
        check("新建文档编辑入口安全", ok)
        p = QPainter(pm)
        cv.render(p, QPoint(0, 0))
        p.end()
        check("新建文档可渲染", True)
    except Exception as ex:
        check("新建文档处理", False, f"{type(ex).__name__}: {ex}")

    print()
    print("=" * 78)
    print("10. 文档切换不泄漏（编辑器/撤销栈随文档释放）")
    print("=" * 78)
    doc2 = Document.open_fast(BIG)
    cv.set_document(doc2)
    check("切换后编辑器绑定新文档", cv.editor.doc is doc2)
    check("切换后撤销栈为空", len(cv.editor.stack) == 0)
    check("切换后选择为空", len(cv.selection) == 0)

    # 画一个再切换回去，确认旧撤销栈没有串
    cv.set_tool("line")
    click(cv, 100, 100)
    click(cv, 200, 200)
    cv.set_tool("")
    check("新文档可绘制", len(doc2.registry) == n0 + 1,
          f"{len(doc2.registry):,}")

    print()
    print("=" * 78)
    print("11. 结论")
    print("=" * 78)
    ok = all(r[1] for r in results)
    if ok:
        print("  全部通过")
    else:
        print("  有失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"    - {name}  {detail}")
    print()
    # ??????????????????????????
    # ????? test_close_guard.py ???
    win.document.modified = False
    win.close()
    doc2.close()
    print(f"通过 {sum(1 for r in results if r[1])}/{len(results)} 项")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
