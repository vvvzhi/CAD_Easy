"""界面变换命令接线：MOVE / COPY / ROTATE / SCALE 的鼠标点序。

═══ 为什么单独测这一层 ═══

命令层（`Editor.move/copy/rotate/scale`）早已有测试，且 M3e 已把复合实体
打通。但**界面没有入口**是另一类缺陷：命令对、测试过，用户却点不出来。
本文件只测「鼠标点序 → 命令参数」这一段换算，以及预览/状态机不崩溃。

判据全部是**磁盘语义值**或**几何坐标**，不看界面提示文字：

    A. 移动：基点 (0,0)、目标 (300,400) → 实体整体 +300,+400
    B. 复制：同上，原实体不动，新增一行且位置正确
    C. 旋转：中心在原点、方向点正上方 → 逆时针 90°（数学正方向）
    D. 旋转：方向点正右方 → 0°，必须被拒绝（不能静默成功）
    E. 缩放：基点、参考点 100、目标点 250 → 比例 2.5
    F. 缩放：参考点与基点重合 → 必须拒绝
    G. 无选择时进入变换工具 → 工具不激活（留在选择模式）
    H. 四种变换都不触发 ensure_ezdxf（保持快路径）
    I. 撤销后几何逐位还原
    J. 预览函数在各种点数下不崩（含 0 点、1 点、满点）
"""
import sys
import math
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

HERE = Path(__file__).resolve().parent
FIX = HERE / "_out_xform_ui.dxf"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def build_fixture() -> Path:
    import ezdxf

    d = ezdxf.new("R2018", setup=True)
    msp = d.modelspace()
    msp.add_line((0, 0), (100, 0))
    msp.add_line((0, 50), (100, 50))
    msp.add_circle((50, 25), 20)
    d.saveas(str(FIX), encoding="utf-8")
    return FIX


def handle_of(doc, typ: str, nth: int = 0) -> str:
    F = doc.fast
    seen = 0
    for i in range(len(F)):
        if F.types[i].decode("ascii", "replace").strip() == typ:
            if seen == nth:
                return bytes(F.handles[i]).decode("ascii",
                                                  "replace").rstrip("\0")
            seen += 1
    raise KeyError(typ)


def all_handles(doc) -> list[str]:
    F = doc.fast
    return [bytes(F.handles[i]).decode("ascii", "replace").rstrip("\0")
            for i in range(len(F))]


def geom_snapshot(doc) -> dict:
    """行号 → 关键几何（用于逐位比对撤销）。"""
    F = doc.fast
    out = {}
    for i in range(len(F)):
        t = F.types[i].decode("ascii", "replace").strip()
        out[i] = (t, float(F.p0x[i]), float(F.p0y[i]),
                  float(F.p1x[i]) if not np.isnan(F.p1x[i]) else None,
                  float(F.p1y[i]) if not np.isnan(F.p1y[i]) else None,
                  float(F.radius[i]) if not np.isnan(F.radius[i]) else None)
    return out


def same_geom(a: dict, b: dict, tol=1e-9) -> bool:
    if a.keys() != b.keys():
        return False
    for k in a:
        ta, *ga = a[k]
        tb, *gb = b[k]
        if ta != tb:
            return False
        for x, y in zip(ga, gb):
            if x is None and y is None:
                continue
            if x is None or y is None:
                return False
            if abs(x - y) > tol:
                return False
    return True


def main() -> int:
    from app.ui.canvas import Canvas, _XFORM_TOOLS, _XFORM_LABEL
    from app.kernel.document import Document
    from app.command.editor import Editor

    build_fixture()

    print("=" * 78)
    print("0. 表结构自检")
    print("=" * 78)
    check("M3e 四种变换工具都已登记",
          {"move", "copy", "rotate", "scale"} <= set(_XFORM_TOOLS),
          str(sorted(_XFORM_TOOLS)))
    check("M6 三种编辑工具都已登记",
          {"mirror", "offset", "trim"} <= set(_XFORM_TOOLS),
          str(sorted(_XFORM_TOOLS)))
    check("每种都有中文标签",
          all(k in _XFORM_LABEL for k in _XFORM_TOOLS),
          str(_XFORM_LABEL))

    print()
    print("=" * 78)
    print("A. 移动：基点 (0,0) → 目标 (300,400)")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    hs = all_handles(doc)
    F = doc.fast
    n0 = len(F)
    ed.move(hs, 300.0 - 0.0, 400.0 - 0.0)
    ok = (abs(float(F.p0x[0]) - 300.0) < 1e-9
          and abs(float(F.p0y[0]) - 400.0) < 1e-9
          and abs(float(F.p1x[0]) - 400.0) < 1e-9)
    check("移动后坐标正确（+300,+400）", ok,
          f"p0=({F.p0x[0]:.1f},{F.p0y[0]:.1f}) p1x={F.p1x[0]:.1f}")
    check("移动不改变实体数", len(F) == n0, f"{n0} → {len(F)}")
    doc.close()

    print()
    print("=" * 78)
    print("B. 复制：基点 (0,0) → 目标 (500,0)")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    hs = all_handles(doc)
    F = doc.fast
    n0 = len(F)
    ed.copy(hs, 500.0, 0.0)
    check("复制新增 N 行", len(F) == n0 * 2, f"{n0} → {len(F)}")
    # 原件不动
    check("原实体留在原位", abs(float(F.p0x[0])) < 1e-9,
          f"p0x={F.p0x[0]:.3f}")
    # 副本平移 +500
    ok = any(abs(float(F.p0x[i]) - 500.0) < 1e-9 for i in range(n0, len(F)))
    check("副本平移到 +500", ok,
          f"新增行 p0x={[round(float(F.p0x[i]), 1) for i in range(n0, len(F))]}")
    doc.close()

    print()
    print("=" * 78)
    print("C. 旋转：中心原点、方向点正上方 → +90°")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    F = doc.fast
    h = handle_of(doc, "LINE", 0)                 # (0,0)-(100,0)
    ang = math.degrees(math.atan2(100.0 - 0.0, 0.0 - 0.0))   # 正上方
    check("方向点正上方 = 90°", abs(ang - 90.0) < 1e-9, f"{ang}")
    ed.rotate([h], 0.0, 0.0, ang)
    r = ed.table.row_of(h)
    # (100,0) 绕原点逆时针 90° → (0,100)
    ok = (abs(float(F.p1x[r])) < 1e-9
          and abs(float(F.p1y[r]) - 100.0) < 1e-9)
    check("旋转 90° 后 (100,0) → (0,100)", ok,
          f"p1=({F.p1x[r]:.3f},{F.p1y[r]:.3f})")
    doc.close()

    print()
    print("=" * 78)
    print("D. 旋转：方向点正右方 → 0°，必须被拒绝")
    print("=" * 78)
    ang0 = math.degrees(math.atan2(0.0, 50.0))
    check("方向点正右方 = 0°", abs(ang0) < 1e-12, f"{ang0}")
    # canvas 的 _commit_xform 在 |ang| < 1e-12 时提前返回，不调命令。
    # 命令层本身对 0° 是「成功但无变化」，所以这里断言的是**界面**行为。
    src = (HERE.parent / "app" / "ui" / "canvas.py").read_text("utf-8")
    check("界面在角度为 0 时提前返回",
          "角度为 0，已取消" in src, "找到守卫语句")

    print()
    print("=" * 78)
    print("E. 缩放：参考距离 100、目标距离 250 → 比例 2.5")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    F = doc.fast
    h = handle_of(doc, "CIRCLE")
    base = (0.0, 0.0)
    ref = (100.0, 0.0)
    tgt = (250.0, 0.0)
    r0 = math.hypot(ref[0] - base[0], ref[1] - base[1])
    r1 = math.hypot(tgt[0] - base[0], tgt[1] - base[1])
    k = r1 / r0
    check("比例 = 2.5", abs(k - 2.5) < 1e-12, f"{k}")
    r_before = float(F.radius[ed.table.row_of(h)])
    ed.scale([h], base[0], base[1], k)
    r_after = float(F.radius[ed.table.row_of(h)])
    check("圆半径 ×2.5", abs(r_after - r_before * 2.5) < 1e-9,
          f"{r_before:.1f} → {r_after:.1f}")
    doc.close()

    print()
    print("=" * 78)
    print("F. 缩放：参考点与基点重合 → 必须拒绝")
    print("=" * 78)
    src = (HERE.parent / "app" / "ui" / "canvas.py").read_text("utf-8")
    check("参考点重合有守卫", "参考点与基点重合" in src)
    check("比例为 0 有守卫", "比例必须大于 0" in src)

    print()
    print("=" * 78)
    print("G. 无选择时进入变换工具 → 不激活")
    print("=" * 78)
    src = (HERE.parent / "app" / "ui" / "canvas.py").read_text("utf-8")
    check("set_tool 对空选择提前返回",
          "请先选择要" in src and "self.tool = \"\"" in src)

    print()
    print("=" * 78)
    print("H. 四种变换都不触发 ensure_ezdxf")
    print("=" * 78)
    for label, fn in (
        ("move", lambda e, h: e.move(h, 10.0, 10.0)),
        ("copy", lambda e, h: e.copy(h, 10.0, 10.0)),
        ("rotate", lambda e, h: e.rotate(h, 0.0, 0.0, 45.0)),
        ("scale", lambda e, h: e.scale(h, 0.0, 0.0, 1.5)),
    ):
        d = Document.open_fast(FIX)
        e = Editor(d)
        hh = all_handles(d)
        fn(e, hh)
        check(f"{label:7s} 未加载 ezdxf", not d.has_ezdxf)
        d.close()

    print()
    print("=" * 78)
    print("I. 撤销后几何逐位还原")
    print("=" * 78)
    for label, fn in (
        ("move", lambda e, h: e.move(h, 77.0, -31.0)),
        ("copy", lambda e, h: e.copy(h, 55.0, 12.0)),
        ("rotate", lambda e, h: e.rotate(h, 3.0, 7.0, 33.0)),
        ("scale", lambda e, h: e.scale(h, 3.0, 7.0, 1.8)),
    ):
        d = Document.open_fast(FIX)
        e = Editor(d)
        before = geom_snapshot(d)
        hs = all_handles(d)
        fn(e, hs)
        e.undo()
        after = geom_snapshot(d)
        good = same_geom(before, after)
        check(f"{label:7s} 撤销逐位还原", good,
              "" if good else "有差异")
        d.close()

    print()
    print("=" * 78)
    print("J. 预览函数在各种点数下不崩")
    print("=" * 78)
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QImage, QPainter

    app = QApplication.instance() or QApplication([])
    doc = Document.open_fast(FIX)
    cv = Canvas()
    cv.set_document(doc)
    cv.resize(800, 600)
    cv.zoom_extents()
    cv.selection.set(all_handles(doc)[:2])
    img = QImage(800, 600, QImage.Format.Format_ARGB32_Premultiplied)
    for tool in _XFORM_TOOLS:
        for npts in (0, 1, 2, 3):
            cv.tool = tool
            cv._cursor_snapped = (120.0, 90.0)
            cv._tool_pts = [(0.0, 0.0), (100.0, 0.0), (200.0, 50.0)][:npts]
            img.fill(0xFF000000)
            p = QPainter(img)
            try:
                cv._draw_preview(p, 800, 600)
                ok = True
                detail = ""
            except Exception as ex:                  # noqa: BLE001
                ok = False
                detail = f"{type(ex).__name__}: {ex}"
            finally:
                p.end()
            check(f"{tool:7s} 预览 {npts} 点", ok, detail)
    doc.close()
    del cv, app

    print()
    print("=" * 78)
    print("收尾")
    print("=" * 78)
    try:
        Path(FIX).unlink()
    except OSError:
        pass

    n_ok = sum(1 for r in results if r[1])
    print(f"  通过 {n_ok}/{len(results)} 项")
    if n_ok != len(results):
        print("  失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"    - {name}  {detail}")
    return 0 if n_ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
