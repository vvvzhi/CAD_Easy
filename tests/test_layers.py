"""图层编辑：字节级保存 / 撤销重做 / ODA 往返。

═══ 为什么单独测这个文件 ═══

图层是第三个「UI 改了但增量保存路径看不到」的对象（前两个：块基点、
空 ENTITIES 段）。失败模式极其安静：画面变了、保存成功、文件合法、
ezdxf audit 0 错 —— 重开才发现图层没变。所以这里的判据必须是
**保存后重开文件的实际内容**，不能只查内存状态。

分四组：
    A. 内存与字节：不变时原样写出；改一个图层时只动那一条记录
    B. 命令层：开关/冻结/锁定/颜色/新建/删除/当前图层
    C. 撤销 / 重做：每一步都能精确还原
    D. 文件往返：ezdxf audit + 快速路径重开 + ODA 转 DWG
"""
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HERE = Path(__file__).resolve().parent
SRC = HERE / "_probe_layer_probe.dxf"
OUT = HERE / "_out_layers.dxf"
DWG = HERE / "_out_layers.dwg"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def main() -> int:
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication.instance() or QGuiApplication([])

    from app.command.editor import Editor
    from app.kernel.document import Document

    assert SRC.exists(), f"缺少夹具 {SRC}"

    print("=" * 76)
    print("A. 字节级补丁")
    print("=" * 76)
    from app.io.fast_layers import patch_layer_table
    from app.io.fast_dxf import read_entities

    F0 = read_entities(str(SRC))
    raw = F0.raw.tobytes()
    out = patch_layer_table(raw, {}, current=None)
    check("无改动时逐字节一致", out == raw,
          f"{len(raw)} -> {len(out)}")

    doc = Document.open_fast(SRC)
    ed = Editor(doc)
    names_before = list(doc.layers.names())
    check("读出图层列表", len(names_before) >= 4, str(names_before))
    check("读出当前图层 = 0", doc.layers.current == "0", doc.layers.current)

    # ══════════════════════════════════════════════════════════════
    print()
    print("=" * 76)
    print("B. 命令层")
    print("=" * 76)
    check("关闭图层", "关闭" in ed.set_layer("MYLAYER", on=False))
    check("内存里已关闭", doc.layers.get("MYLAYER").on is False)
    check("切换当前图层", "当前图层" in ed.set_current_layer("HIDDEN_ONE"))
    check("当前图层已更新", doc.layers.current == "HIDDEN_ONE")
    # 用文件里已定义的线型（Continuous）。DASHED 在这张夹具里未定义，
    # ezdxf audit 会把它悄悄改回 Continuous —— 那不是我们的 bug，
    # 但会让「保存后线型一致」这条判据失去意义。
    check("新建图层", "新建" in ed.new_layer("Z_NEW", color=3,
                                            linetype="Continuous",
                                            lineweight=35))
    check("新图层在内存里", "Z_NEW" in doc.layers.names())

    doc.save(OUT)
    check("保存成功", OUT.exists() and OUT.stat().st_size > 0,
          str(OUT.stat().st_size if OUT.exists() else 0))

    print()
    print("=" * 76)
    print("C. 保存后重开（文件是真值）")
    print("=" * 76)
    import ezdxf

    d2 = ezdxf.readfile(str(OUT))
    errs = list(d2.audit().errors)
    check("ezdxf audit 0 错", not errs, str(errs[:2]))
    by_name = {ly.dxf.name: ly for ly in d2.layers}
    check("文件里 MYLAYER 已关闭",
          by_name["MYLAYER"].is_off(),
          str(by_name["MYLAYER"].dxf.color))
    check("文件里 Z_NEW 存在", "Z_NEW" in by_name)
    check("文件里 Z_NEW 颜色 = 3", by_name["Z_NEW"].dxf.color == 3)
    check("文件里 Z_NEW 线型 = Continuous",
          by_name["Z_NEW"].dxf.linetype.upper() == "CONTINUOUS",
          str(by_name["Z_NEW"].dxf.linetype))
    check("文件里 $CLAYER 已更新",
          d2.header["$CLAYER"].upper() == "HIDDEN_ONE",
          str(d2.header["$CLAYER"]))

    reopened = Document.open_fast(OUT)
    check("快速路径重开：当前图层",
          reopened.layers.current == "HIDDEN_ONE",
          reopened.layers.current)
    check("快速路径重开：MYLAYER off",
          reopened.layers.get("MYLAYER").on is False)
    z = reopened.layers.get("Z_NEW")
    check("快速路径重开：Z_NEW 线宽", z.lineweight == 35, str(z.lineweight))
    reopened.close()

    print()
    print("=" * 76)
    print("D. 撤销 / 重做")
    print("=" * 76)
    check("撤销 1：新建", "新建" in ed.undo())
    check("Z_NEW 已撤销", "Z_NEW" not in doc.layers.names())
    check("撤销 2：当前图层", "当前" in ed.undo())
    check("当前图层回到 0", doc.layers.current == "0", doc.layers.current)
    check("撤销 3：关闭", "关闭" in ed.undo())
    check("MYLAYER 恢复显示", doc.layers.get("MYLAYER").on is True)
    check("重做 1：关闭", "关闭" in ed.redo())
    check("MYLAYER 再次关闭", doc.layers.get("MYLAYER").on is False)

    # 撤销后保存再重开，确认撤销不只改了内存。
    # ═══ 用另一个文件名 ═══
    # 早先这里直接覆盖 OUT，结果 ODA 段测的是「撤销之后」的文件 ——
    # Z_NEW 和当前图层当然都不见了。三处失败看似实现问题，实际是
    # 测试自己把样本改掉了。文件往返测试必须先固定样本再复用。
    UNDO_OUT = HERE / "_out_layers_undo.dxf"
    ed.undo()
    doc.save(UNDO_OUT)
    d3 = ezdxf.readfile(str(UNDO_OUT))
    ly3 = {ly.dxf.name: ly for ly in d3.layers}
    check("撤销后的状态也落盘", not ly3["MYLAYER"].is_off())

    # 把「已保存的完整状态」重新写回 OUT，供 ODA 段使用。
    # 此时撤销栈里还压着 3 步（关闭 / 当前图层 / 新建），必须**全部**
    # 重做；只重做一步就保存，文件里既没有 Z_NEW，当前图层也回到 0，
    # ODA 段的失败其实是测试自己造出来的。
    for _ in range(3):
        ed.redo()
    check("重做恢复 Z_NEW", "Z_NEW" in doc.layers.names())
    check("重做恢复当前图层", doc.layers.current == "HIDDEN_ONE",
          doc.layers.current)
    doc.save(OUT)

    print()
    print("=" * 76)
    print("E. 可见性影响渲染与选择")
    print("=" * 76)
    # ═══ 为什么这一组非有不可 ═══
    # 图层关掉后实体仍在内存里、仍在列式数组里。若渲染或命中测试漏了
    # 可见性判定，用户会「在空白处点一下，选中一个看不见的东西」，
    # 然后移动/删除它 —— 画面毫无反应，数据却被改了。pick 侧曾漏过。
    from PySide6.QtGui import QImage, QPainter

    from app.render.camera import Camera
    from app.render.pipeline import RenderPipeline

    # 用干净的文档，前面几组已经改了图层状态
    vdoc = Document.open_fast(SRC)
    ved = Editor(vdoc)
    vpipe = RenderPipeline()
    vpipe.bind(vdoc)
    vpipe.invalidate()
    vpipe.ensure_built(vdoc)
    VW, VH = 400, 300
    cam = Camera()
    cam.fit(0, 0, 10, 10, VW, VH)

    def ink() -> int:
        img = QImage(VW, VH, QImage.Format.Format_ARGB32)
        img.fill(0xFF000000)
        p = QPainter(img)
        vpipe.render(p, vdoc, cam, VW, VH)
        p.end()
        return sum(1 for y in range(VH) for x in range(VW)
                   if (img.pixel(x, y) & 0x00FFFFFF) != 0)

    a_all = ink()
    check("初始有画面", a_all > 0, str(a_all))

    # ---- 渲染侧 ----
    ved.set_layer("0", on=False)
    vpipe.rasters.clear()
    a_hide0 = ink()
    check("关闭图层 0 后墨迹减少", a_hide0 < a_all, f"{a_all} -> {a_hide0}")

    # ═══ MYLAYER 与 HIDDEN_ONE 是同一条线的两份 ═══
    # 只关其中一个，墨迹不会变 —— 另一条照样盖在同一位置。必须两个都
    # 不可见，那条线才真正消失。这本身是个有用的判据：说明「隐藏图层
    # 不该误伤同层其它实体」，也不该因为别层有同位置实体就保留它。
    ved.set_layer("MYLAYER", on=False)
    vpipe.rasters.clear()
    check("只关 MYLAYER：墨迹不变（HIDDEN 仍画同一条线）",
          ink() == a_hide0)

    ved.set_layer("HIDDEN_ONE", frozen=True)
    vpipe.rasters.clear()
    a_none = ink()
    check("两层都不可见后墨迹再减少", a_none < a_hide0,
          f"{a_hide0} -> {a_none}")

    for i, want in ((1, a_hide0), (2, a_hide0), (3, a_all)):
        ved.undo()
        vpipe.rasters.clear()
        check(f"撤销第 {i} 步：墨迹精确恢复", ink() == want,
              f"期望 {want}")

    # ---- 选择侧 ----
    from app.command.select import hit_test, hit_test_box

    vreg = vdoc.registry
    row = next(r for r in range(len(vreg))
               if vreg.layer_name(int(vreg.layer_ids[r])) == "0")
    h = vreg.handle_of(row)
    a = vdoc.fast.aabb[row]
    cx = float((a[0] + a[2]) / 2)
    cy = float((a[1] + a[3]) / 2)
    check("可见时能选中", h in hit_test(vdoc, cx, cy, 0.5))

    ved.set_layer("0", on=False)
    check("关闭后点选不到", h not in hit_test(vdoc, cx, cy, 0.5))
    check("关闭后框选不到",
          h not in hit_test_box(vdoc, cx - 1, cy - 1, cx + 1, cy + 1,
                                crossing=True))
    ved.undo()
    check("撤销后又能选中", h in hit_test(vdoc, cx, cy, 0.5))
    vdoc.close()

    print()
    print("=" * 76)
    print("F. 锁定图层拦截修改")
    print("=" * 76)
    # ═══ 锁定必须真的锁住 ═══
    # 图层面板里「锁定」是个勾选框，如果命令层不认它，这个勾选框就是
    # 纯粹的装饰：用户勾上之后仍然能删、能移，只是界面显示「已锁定」。
    from app.command.base import CommandError

    ldoc = Document.open_fast(SRC)
    led = Editor(ldoc)
    lreg = ldoc.registry
    lrow = next(r for r in range(len(lreg))
                if lreg.layer_name(int(lreg.layer_ids[r])) == "MYLAYER")
    lh = lreg.handle_of(lrow)

    check("锁定前可移动", "移动" in led.move([lh], 1, 0))
    led.undo()
    led.set_layer("MYLAYER", locked=True)

    ops = (("移动", lambda: led.move([lh], 1, 0)),
           ("删除", lambda: led.delete([lh])),
           ("旋转", lambda: led.rotate([lh], 0, 0, 5)),
           ("缩放", lambda: led.scale([lh], 0, 0, 2)),
           ("夹点", lambda: led.set_grip(lh, 0, 2, 2)),
           ("改文字", lambda: led.set_text(lh, "x")))
    for label, fn in ops:
        try:
            fn()
            check(f"锁定后 {label} 被拒", False, "竟然执行了")
        except CommandError as ex:
            check(f"锁定后 {label} 被拒", "锁定" in str(ex), str(ex))
        except Exception as ex:                        # noqa: BLE001
            check(f"锁定后 {label} 被拒", False,
                  f"{type(ex).__name__}: {ex}")

    # 锁层仍可作绘制参照；但当前图层不能是锁定的
    check("锁层不影响在别处绘制", "直线" in led.draw_line((0, 0), (1, 1)))
    try:
        led.set_current_layer("MYLAYER")
        check("锁层不能设为当前层", False, "竟然设置成功")
    except CommandError as ex:
        check("锁层不能设为当前层", "锁定" in str(ex), str(ex))
    check("当前图层未变", ldoc.layers.current == "0", ldoc.layers.current)

    led.undo()                       # 撤掉画的那条线
    led.set_layer("MYLAYER", locked=False)
    check("解锁后可再编辑", "移动" in led.move([lh], 1, 0))
    ldoc.close()

    print()
    print("=" * 76)
    print("G. ODA 往返")
    print("=" * 76)
    from app.io.dwg import available, dxf_to_dwg

    if not available():
        print("  [SKIP] 未安装 ODA File Converter（跳过 DWG 往返）")
    else:
        dxf_to_dwg(OUT, DWG)
        check("ODA 转换成功", DWG.exists() and DWG.stat().st_size > 0,
              str(DWG.stat().st_size if DWG.exists() else 0))
        if DWG.exists():
            # DWG 只能用 ODA 转回 DXF 再读；ezdxf 不认 DWG。
            back = HERE / "_out_layers_back.dxf"
            from app.io.dwg import dwg_to_dxf
            dwg_to_dxf(DWG, back)
            d4 = ezdxf.readfile(str(back))
            ly4 = {ly.dxf.name: ly for ly in d4.layers}
            check("ODA 往返后 Z_NEW 保留", "Z_NEW" in ly4,
                  str(list(ly4)[-4:]))
            check("ODA 往返后 MYLAYER 关闭",
                  ly4["MYLAYER"].is_off() if "MYLAYER" in ly4 else False)
            check("ODA 往返后 $CLAYER 保留",
                  str(d4.header["$CLAYER"]).upper() == "HIDDEN_ONE",
                  str(d4.header["$CLAYER"]))

    doc.close()
    n = sum(1 for _, ok, _ in results if ok)
    print()
    print(f"通过 {n}/{len(results)}")
    return 0 if n == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
