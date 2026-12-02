"""M3 标注：6 种标注的生成、界面入口、编辑、撤销、保存往返。

验收集（对应 ARCHITECTURE.md §7.3 / M3 判据「标注可编辑尺寸文字」）：

    1. 六种标注的**显示文字**与 `get_measurement()` 一致（`dimlfac`/`dimdec`/
       `dimzin`/`dimdsep` 四个 DIMVAR 若漏一个就会对不上）
    2. 界面 `_dim_params` 的点序换算正确（角度/对齐/坐标三种最容易反）
    3. 绘制后 `F.sub` 追加正确，`off.size == 行数 + 1` 恒成立
    4. 撤销/重做后子图元几何**逐元素**一致（不是只对长度）
    5. 改尺寸文字 → 保存 → ezdxf 读回组码 1 → audit 零错
    6. 重新用快路径打开，覆盖文字仍在（零拷贝路径不会静默丢改动）
    7. 快/慢两条渲染路径逐像素一致
    8. ODA DXF→DWG→DXF 往返后 6 个标注全部保留
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

HERE = Path(__file__).resolve().parent
FIX = HERE / "_out_dim.dxf"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


def case_pt(tool, pts):
    """调用界面层的点序换算（与用户真实点击走同一个函数）。"""
    from app.ui.canvas import _dim_params

    return _dim_params(tool, pts)


#: 六种标注的「点击序列」与期望显示文字（测量值取整后的结果）。
#: 期望值来自 AutoCAD 的读法，不是本项目的输出——用它当判据才有意义。
CASES = [
    # tool, 点击点, 期望显示文字, 期望测量值
    ("dimlinear", [(0, 0), (900, 0), (450, 200)], "900", 900.0),
    ("dimlinear", [(0, 0), (0, 300), (200, 150)], "300", 300.0),
    ("dimaligned", [(0, 0), (300, 400), (150, 0)], "500", 500.0),
    ("dimangular", [(0, 1200), (600, 1200), (400, 1800)], "56.31°", 56.31),
    ("dimradius", [(1500, 300), (1700, 300), (1800, 400)], "R200", 200.0),
    ("dimdiameter", [(1500, 300), (1700, 300), (1500, 100)], "Ø400", 400.0),
    ("dimordinate", [(300, 2100), (500, 2300)], "300", 300.0),
    ("dimordinate", [(300, 2100), (500, 2100)], "2100", 2100.0),
]


def main() -> int:
    import ezdxf
    from app.command.dimension import generate

    print("=" * 78)
    print("1. 六种标注的显示文字与测量值（不碰文档，直接看生成器）")
    print("=" * 78)
    for i, (tool, pts, want_txt, want_meas) in enumerate(CASES):
        kind = tool.upper()
        params = case_pt(tool, pts)
        r = generate(kind, params, handle_base=0x7FFF0000 + (i + 1) * 128)
        got = r["text"]
        meas = r["measurement"]
        ok = got == want_txt and abs(meas - want_meas) < 5e-3
        check(f"{kind:11s} 显示 {got!r} 测量 {meas:g}", ok,
              "" if ok else f"期望 {want_txt!r} / {want_meas:g}")

    print()
    print("=" * 78)
    print("2. 界面点序换算（角度/对齐/坐标方向最易反）")
    print("=" * 78)
    p = case_pt("dimlinear", [(0, 0), (900, 0), (450, 200)])
    check("线性：水平跨度大 → angle=0", p.get("angle") == 0.0, str(p.get("angle")))
    p = case_pt("dimlinear", [(0, 0), (0, 300), (200, 150)])
    check("线性：垂直跨度大 → angle=90", p.get("angle") == 90.0, str(p.get("angle")))
    # p1→p2 方向 (0.6, 0.8)，法向 (-0.8, 0.6)；base 相对 p1 的偏移
    # = 150·(-0.8) = -120。负号只表示落在另一侧，|dist| 才是偏移量。
    p = case_pt("dimaligned", [(0, 0), (300, 400), (150, 0)])
    check("对齐：distance 是法向有符号偏移", abs(abs(p["distance"]) - 120.0) < 1e-6,
          f"{p['distance']:.3f}")
    p = case_pt("dimordinate", [(300, 2100), (500, 2300)])
    check("坐标：引线竖直 → 标 X", p["axis"] == "x", p["axis"])
    p = case_pt("dimordinate", [(300, 2100), (500, 2100)])
    check("坐标：引线水平 → 标 Y", p["axis"] == "y", p["axis"])
    try:
        case_pt("dimlinear", [(0, 0), (0, 0), (10, 10)])
        check("线性：两点重合一票否决", False)
    except ValueError:
        check("线性：两点重合给出可读错误", True)
    try:
        case_pt("dimangular", [(0, 0), (0, 0), (10, 10)])
        check("角度：边点与顶点重合一票否决", False)
    except ValueError:
        check("角度：边点与顶点重合给出可读错误", True)

    print()
    print("=" * 78)
    print("3. 绘制六种标注 → 子图元与实体数同步")
    print("=" * 78)
    d = ezdxf.new("R2018", setup=True)
    d.modelspace().add_line((0, -500), (3000, -500))
    d.saveas(str(FIX))

    from app.command.draw import DrawCommand
    from app.command.editor import Editor
    from app.kernel.document import Document
    from app.render.fast_sub import SUB_TXT

    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    t = ed.table
    F = doc.fast
    n0 = t.n

    for tool, pts, _want, _meas in CASES:
        ed.run(DrawCommand(tool.upper(), case_pt(tool, pts)))

    check("实体数 +8", t.n == n0 + len(CASES), f"{t.n} vs {n0 + len(CASES)}")
    sub_ok = F.sub is not None and F.sub.off.size == t.n + 1
    check("F.sub.off.size == 行数+1", sub_ok,
          f"{None if F.sub is None else F.sub.off.size} vs {t.n + 1}")
    check("F.sub.off[-1] == 子图元总数",
          F.sub is not None and int(F.sub.off[-1]) == len(F.sub),
          f"{int(F.sub.off[-1])} vs {len(F.sub)}")

    dim_rows = [r for r in range(t.n) if t.type_of(r) == "DIMENSION"]
    check("8 个 DIMENSION 行", len(dim_rows) == len(CASES), str(len(dim_rows)))
    txt_ok = True
    for (tool, _pts, want_txt, _m), r in zip(CASES, dim_rows):
        a, b = F.sub.spans(r)
        got = [F.sub.txt[i] for i in range(a, b)
               if int(F.sub.kind[i]) == SUB_TXT and F.sub.txt[i]]
        if got != [want_txt]:
            txt_ok = False
            print(f"      {tool} row={r} 子图元文字 {got} != [{want_txt!r}]")
    check("每条标注的 SUB_TXT 恰有一段且文字正确", txt_ok)

    # 标注几何必须落在 aabb 之内（否则瓦片裁剪会把它切掉半截）
    # ═══ 子图元包围盒必须与实体 AABB 完全一致 ═══
    # 不能用「每个子图元的 px/py 是否落在盒内」来判：`px/py` 是
    # SUB_POLY/SUB_FILL 的顶点池，LINE/ARC/TEXT 的几何在 `f` 里，
    # 拿池子里的残留值去比只会得到无意义的结论。真正的契约是
    # `row_bounds(r)` —— 它参与瓦片归属与 fit 视图，必须与
    # `F.aabb[r]` 逐值相等，否则标注会被裁进错误的瓦片（缺半截）。
    box_err = 0.0
    for r in dim_rows:
        got = np.asarray(F.sub.row_bounds(r), dtype=float)
        want = np.asarray(F.aabb[r], dtype=float)
        e = float(np.abs(got - want).max())
        if e > box_err:
            box_err = e
            print(f"      row={r} row_bounds={np.round(got, 3)} aabb={np.round(want, 3)}")
    check("子图元包围盒与实体 AABB 逐值相等", box_err < 1e-9,
          f"最大偏差 {box_err:.3g}")

    print()
    print("=" * 78)
    print("4. 撤销 / 重做后子图元**逐元素**一致")
    print("=" * 78)

    def snap():
        S = doc.fast.sub
        if S is None:
            return None
        return (S.off.copy(), S.kind.copy(), S.px.copy(), S.py.copy(),
                S.f.copy(), list(S.txt) if S.txt is not None else None)

    def same(a, b):
        if a is None or b is None:
            return a is b
        return (np.array_equal(a[0], b[0]) and np.array_equal(a[1], b[1])
                and np.array_equal(a[2], b[2]) and np.array_equal(a[3], b[3])
                and np.array_equal(a[4], b[4], equal_nan=True) and a[5] == b[5])

    states = [snap()]
    for _ in range(len(CASES)):
        ed.undo()
        states.append(snap())
    n_after_undo = t.n
    check("全部撤销后实体数回到原值", n_after_undo == n0, f"{n_after_undo} vs {n0}")
    check("全部撤销后 sub 恢复为空", doc.fast.sub is None or len(doc.fast.sub) == 0,
          str(None if doc.fast.sub is None else len(doc.fast.sub)))

    back_ok = True
    for i in range(len(CASES)):
        ed.redo()
        if not same(snap(), states[len(CASES) - 1 - i]):
            back_ok = False
            print(f"      重做第 {i + 1} 次与原始状态不一致")
    check("逐步重做回到画完时的状态（逐元素）", back_ok)

    print()
    print("=" * 78)
    print("5. 改尺寸文字 → 保存 → 读回 → audit")
    print("=" * 78)
    from app.command.text import SetDimTextCommand

    r0 = dim_rows[0]
    h0 = bytes(F.handles[r0]).decode("ascii", "replace").rstrip("\0")
    ed.run(SetDimTextCommand(h0, text="L=900mm"))
    a, b = F.sub.spans(r0)
    got = [F.sub.txt[i] for i in range(a, b)
           if int(F.sub.kind[i]) == SUB_TXT and F.sub.txt[i]]
    check("画面上尺寸文字已变为覆盖值", got == ["L=900mm"], str(got))

    ed.undo()
    a, b = F.sub.spans(r0)
    got = [F.sub.txt[i] for i in range(a, b)
           if int(F.sub.kind[i]) == SUB_TXT and F.sub.txt[i]]
    check("撤销后恢复测量值", got == [CASES[0][2]], str(got))
    ed.redo()

    out = doc.save(HERE / "_out_dim_saved.dxf")
    d2 = ezdxf.readfile(str(out))
    mdims = [e for e in d2.modelspace() if e.dxftype() == "DIMENSION"]
    check("保存后 DIMENSION 数 = 8", len(mdims) == len(CASES), str(len(mdims)))
    ov = [e.dxf.get("text", "") for e in mdims]
    check("组码 1 保留了覆盖文字", ov.count("L=900mm") == 1, str(ov))
    check("其余标注仍是 <>（用测量值）", ov.count("<>") == len(CASES) - 1, str(ov))

    from ezdxf import recover

    _rd, aud = recover.readfile(str(out))
    check("audit 零错误", not aud.errors, f"{len(aud.errors)} 错 / {len(aud.fixes)} 修")
    for x in aud.errors[:3]:
        print(f"      E{x.code} {str(x.message)[:100]}")

    print()
    print("=" * 78)
    print("6. 用快路径重开：覆盖文字必须还在（零拷贝路径不静默丢改动）")
    print("=" * 78)
    doc2 = Document.open_fast(out)
    F2 = doc2.fast
    t2 = doc2.registry
    dims2 = [r for r in range(len(t2))
             if F2.types[r].decode("ascii", "replace").strip("\0 ") == "DIMENSION"]
    check("重开后 8 个 DIMENSION", len(dims2) == len(CASES), str(len(dims2)))
    found = []
    for r in dims2:
        a, b = F2.sub.spans(r)
        s = [F2.sub.txt[i] for i in range(a, b)
             if int(F2.sub.kind[i]) == SUB_TXT and F2.sub.txt[i]]
        if s:
            found.append(s[0])
    check("重开后覆盖文字仍在", "L=900mm" in found, str(found))
    check("重开后其余标注文字正确",
          sorted(x for x in found if x != "L=900mm") ==
          sorted(c[2] for c in CASES[1:]), str(found))

    print()
    print("=" * 78)
    print("7. 快 / 慢两条渲染路径逐像素一致")
    print("=" * 78)
    from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

    app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    from app import config
    from app.render.camera import Camera
    from app.render.pipeline import RenderPipeline

    VW, VH = 1200, 800

    def grab(d, pipe):
        cam = Camera()
        cam.fit(*d.bounds(), VW, VH)
        img = None
        for _ in range(14):
            im = QImage(VW, VH, QImage.Format.Format_ARGB32_Premultiplied)
            im.fill(QColor(*config.BG_COLOR))
            p = QPainter(im)
            pipe.render(p, d, cam, VW, VH)
            p.end()
            img = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
                VH, im.bytesPerLine() // 4, 4)[:VH, :VW, :3].astype(np.int16).copy()
            if pipe.last_cold == 0 and pipe.last_drawn:
                break
        return img

    pipe_f = RenderPipeline()
    pipe_f.ensure_built(doc2)
    img_f = grab(doc2, pipe_f)
    ink = int((img_f.max(axis=2) > config.BG_COLOR[0] + 10).sum())
    check("快路径画出了标注", ink > 2000, f"{ink:,} 像素")

    t0 = time.perf_counter()
    doc_s = Document.open(FIX.__class__(out))
    ms_slow = (time.perf_counter() - t0) * 1000
    pipe_s = RenderPipeline()
    pipe_s.ensure_built(doc_s)
    img_s = grab(doc_s, pipe_s)
    diff = np.abs(img_f - img_s)
    mae = float(diff.mean())
    n16 = int((diff > 16).sum())
    check("快慢路径 MAE ≤ 0.02", mae < 0.02, f"MAE {mae:.5f}")
    check("快慢路径无 >16 的像素差", n16 == 0, f"{n16} 像素")
    print(f"  open() {ms_slow:.0f} ms / 实体 {len(doc_s.registry)}")
    doc_s.close()

    print()
    print("=" * 78)
    print("8. ODA DXF→DWG→DXF 往返")
    print("=" * 78)
    from app.io.dwg import dwg_to_dxf, dxf_to_dwg, find_converter

    if find_converter() is None:
        check("ODA 转换器可用（缺失则跳过往返）", True, "未安装，跳过")
    else:
        try:
            dwg = dxf_to_dwg(out, HERE / "_out_dim.dwg")
            back = dwg_to_dxf(dwg)
            d3 = ezdxf.readfile(str(back))
            dims3 = [e for e in d3.modelspace() if e.dxftype() == "DIMENSION"]
            check("往返后 DIMENSION 数 = 8", len(dims3) == len(CASES), str(len(dims3)))
            # ═══ 判据取组码 1（覆盖文字），不是块内缓存文字 ═══
            # 块内 *Dn 里的 TEXT 是「上次渲染的产物」：AutoCAD/ODA
            # 打开时会按 DIMVAR + 组码 1 重新生成它。若拿块内文字
            # 当判据，会把「ODA 保留了旧缓存」误判成「我们的覆盖值
            # 没生效」——实测往返后 code1 仍是 L=900mm，块内却是 900。
            ov3 = [e.dxf.get("text", "") for e in dims3]
            check("往返后组码 1 保留了覆盖文字", ov3.count("L=900mm") == 1,
                  str(ov3))
            check("往返后其余标注仍是 <>",
                  ov3.count("<>") == len(CASES) - 1, str(ov3))
            shown = []
            for e in dims3:
                shown += [v.text for v in e.virtual_entities()
                          if v.dxftype() in ("MTEXT", "TEXT")]
            check("往返后块内仍有 8 段文字", len(shown) == len(CASES),
                  str(len(shown)))
            check("往返后半径前缀保留",
                  any(x.startswith("R") for x in shown), str(shown))
            for p in (dwg, back):
                try:
                    Path(p).unlink()
                except OSError:
                    pass
        except Exception as exc:                      # noqa: BLE001
            check("ODA 往返成功", False, f"{type(exc).__name__}: {exc}")

    print()
    print("=" * 78)
    print("9. 删除追加的标注：保存不得崩溃，也不得写回文件")
    print("=" * 78)
    # ═══ 这一节固定两个真实缺陷（都是「数据静默丢失」级别）═══
    #  ① `_drop_mask()` 用 `np.fromiter(..., count=len(dead))` 过滤越界行，
    #     删掉一条**追加**标注（行号 >= 源实体数）后 count 与实际数量不符
    #     → ValueError: iterator too short，保存直接崩。
    #  ② `_append_rows()` 只按行号范围枚举，不看 `_dead_rows`
    #     → 删掉的追加标注在保存时被重新写回文件（删了、保存成功、重开还在）。
    from app.command.draw import DeleteCommand
    from app.ui.canvas import _dim_params

    d7 = ezdxf.new("R2018", setup=True)
    d7.modelspace().add_line((0, -500), (3000, -500))
    p7 = HERE / "_out_dim_del.dxf"
    d7.saveas(str(p7), encoding="utf-8")
    doc7 = Document.open_fast(p7)
    ed7 = Editor(doc7)
    ed7.run(DrawCommand("DIMLINEAR", _dim_params(
        "dimlinear", [(0, 0), (900, 0), (450, 200)])))
    r7 = ed7.table.n - 1
    h7 = bytes(doc7.fast.handles[r7]).decode("ascii", "replace").rstrip("\0")
    check("追加的标注在源实体数之后", r7 >= int(doc7.fast.src.eb0.size),
          f"行 {r7} / 源 {int(doc7.fast.src.eb0.size)}")

    ed7.run(DeleteCommand([h7]))
    try:
        out7 = doc7.save(HERE / "_out_dim_del_saved.dxf")
        saved7 = ezdxf.readfile(str(out7))
        n7 = len([e for e in saved7.modelspace() if e.dxftype() == "DIMENSION"])
        nblk = out7.read_bytes().count(b"*D")
        check("删除追加标注后保存不崩溃", True)
        check("保存后 DIMENSION = 0（不被写回）", n7 == 0, f"{n7}")
        check("保存后没有残留匿名块", nblk == 0, f"{nblk} 处 *D")
        check("audit 零错误", not saved7.audit().errors,
              str(saved7.audit().errors[:2]))
    except Exception as exc:                          # noqa: BLE001
        check("删除追加标注后保存不崩溃", False,
              f"{type(exc).__name__}: {exc}")

    # 撤销删除 → 标注必须回来（`_dead_rows` 与 payload 要同步恢复）
    try:
        ed7.undo()
        out8 = doc7.save(HERE / "_out_dim_del_undo.dxf")
        saved8 = ezdxf.readfile(str(out8))
        n8 = len([e for e in saved8.modelspace() if e.dxftype() == "DIMENSION"])
        check("撤销删除后标注回到文件里", n8 == 1, f"{n8}")
    except Exception as exc:                          # noqa: BLE001
        check("撤销删除后标注回到文件里", False,
              f"{type(exc).__name__}: {exc}")
    doc7.close()
    for p in (p7, HERE / "_out_dim_del_saved.dxf",
              HERE / "_out_dim_del_undo.dxf"):
        try:
            Path(p).unlink()
        except OSError:
            pass

    print()
    print("=" * 78)
    print("10. 收尾")
    print("=" * 78)
    doc.close()
    doc2.close()
    print(f"  通过 {sum(1 for r in results if r[1])}/{len(results)} 项")
    ok = all(r[1] for r in results)
    if not ok:
        print("  失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"    - {name}  {detail}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
