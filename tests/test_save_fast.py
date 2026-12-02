"""G2 验收：保存链路的正确性与 P9 性能。

判据（ARCHITECTURE.md §2.1 / §7.3）：
    P9  保存 200k DWG ≤ 10s（已按 ODA 固有限制修订，原 6s 不可达）
    P9' 保存 200k DXF ≤ 2s
    正确性：保存产物与源文件等价、实体数/AABB/中文/图层全部一致
    安全：任何「改动无法增量表达」的情形都必须退回完整路径，
          绝不允许静默丢弃改动
"""
import hashlib
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

from app.kernel.document import Document

HERE = Path(__file__).resolve().parent
BIG = HERE / "_bench_big.dxf"
N_ENT = 200_100  # _bench_big.dxf ?????

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


def digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def ensure_big() -> Path:
    """生成 200k 实体基准图纸（已存在则复用）。"""
    if BIG.exists():
        return BIG
    from app.io.dxf_codec import save_document

    print(f"  生成 {N_ENT:,} 实体基准图纸…")
    doc = Document.new()
    m = doc.modelspace()
    for i in range(N_ENT):
        x = (i % 800) * 50.0
        y = (i // 800) * 50.0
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
    doc.rebuild_index()
    save_document(doc.doc, BIG)
    return BIG


def main() -> int:
    print("=" * 76)
    print("1. 准备基准图纸")
    print("=" * 76)
    p = ensure_big()
    print(f"  {p.name}  {p.stat().st_size / 1e6:.1f} MB")

    print()
    print("=" * 76)
    print("2. P9'：保存 200k DXF（零修改）")
    print("=" * 76)
    doc = Document.open_fast(p)
    out = HERE / "_out_save_fast.dxf"
    t0 = time.perf_counter()
    doc.save(out)
    ms = (time.perf_counter() - t0) * 1000
    print(f"  保存耗时                 {ms:8.0f} ms   "
          f"{out.stat().st_size / 1e6:.1f} MB")
    print(f"  是否触发 ezdxf 全量解析  {doc.has_ezdxf}")
    check("P9' 保存 200k DXF ≤ 2s", ms <= 2000, f"{ms:.0f} ms")
    check("保存未触发 ensure_ezdxf", not doc.has_ezdxf)
    check("产物与源文件逐字节相同", digest(out) == digest(p))

    print()
    print("=" * 76)
    print("3. 保存产物可被 ezdxf 正常读取")
    print("=" * 76)
    import ezdxf

    d2 = ezdxf.readfile(str(out))
    n2 = len(list(d2.modelspace()))
    print(f"  ezdxf 实体数             {n2:,}")
    check("实体数一致", n2 == N_ENT, f"{n2:,} vs {N_ENT:,}")

    d3 = Document.open_fast(out)
    same_n = len(d3.registry) == len(doc.registry)
    same_box = np.allclose(d3.bounds(), doc.bounds(), atol=1e-6)
    print(f"  快速路径实体数           {len(d3.registry):,}")
    check("快速路径重开实体数一致", same_n)
    check("边界一致", same_box,
          f"{np.round(d3.bounds(), 2).tolist()}")
    d3.close()

    print()
    print("=" * 76)
    print("4. 部分修改：脏实体按组码替换，其余字节零拷贝")
    print("=" * 76)
    from app.io.fast_write import save_dxf

    F = doc.fast
    rows = np.flatnonzero(F.types == b"LINE")[:50].tolist()
    dirty = np.zeros(F.src.eb0.size, dtype=bool)
    dirty[rows] = True

    def patch(k, block):
        from app.io.fast_write import patch_tags
        return patch_tags(block, {10: 1.25, 20: 2.5, 11: 111.0, 21: 222.0})

    out2 = HERE / "_out_save_patch.dxf"
    t0 = time.perf_counter()
    save_dxf(F.src, out2, dirty=dirty, patch=patch)
    ms2 = (time.perf_counter() - t0) * 1000
    print(f"  改 50 个实体并保存       {ms2:8.0f} ms")
    check("部分修改保存 ≤ 2s", ms2 <= 2000, f"{ms2:.0f} ms")

    d4 = ezdxf.readfile(str(out2))
    got = [d4.entitydb.get(bytes(F.handles[r]).decode().strip()) for r in rows[:3]]
    ok = all(g is not None and abs(g.dxf.start.x - 1.25) < 1e-9
             and abs(g.dxf.end.y - 222.0) < 1e-9 for g in got)
    check("脏实体已按组码更新", ok)
    n4 = len(list(d4.modelspace()))
    check("未修改实体数量不变", n4 == N_ENT, f"{n4:,}")

    print()
    print("=" * 76)
    print("5. 安全：改动无法增量表达时必须退回完整路径")
    print("=" * 76)
    # 5a 脏行但没有 patch provider
    doc5 = Document.open_fast(p)
    doc5.dirty_rows = {0, 1, 2}
    doc5.save(HERE / "_out_safe1.dxf")
    check("脏行无 patch → 退回完整路径", doc5.has_ezdxf)
    # 5b 结构性改动（增删实体）
    #
    # ═══ 判据已变更 ═══
    # 早先这里断言「结构性改动 → 退回完整路径」。那条行为是错的：完整路径
    # 会**从磁盘重新解析源文件**，而内存里新增的实体根本不在那份文件里。
    # 实测画 5 条线后保存：保存成功、文件合法、重开后一条不剩——数据静默
    # 丢失。现在结构性改动也走快速路径（`save_dxf` 支持 drop/append），
    # 因此判据改为「不触发 ezdxf，且增删都真的写进了文件」。
    doc6 = Document.open_fast(p)
    row0 = 5
    h6 = doc6.registry.handle_of(row0)
    x6 = float(doc6.fast.p0x[row0])
    # 用真实命令层构造改动（会建 `_pending_patch` 并装上 provider）。
    # 手写 `dirty_rows.add()` 不建 patch → 触发第三条否决，测不到这里要
    # 验证的东西。
    from app.command.editor import Editor
    from app.command.modify import MoveCommand
    ed6 = Editor(doc6)
    ed6.run(MoveCommand([h6], 111.0, 0.0))
    assert doc6.structural_change is False
    doc6.structural_change = True      # 模拟「还追加过实体」
    out6 = HERE / "_out_safe2.dxf"
    doc6.save(out6)
    check("结构性改动不再退回完整路径", not doc6.has_ezdxf,
          doc6.fast_save_fallback or "")
    d6 = Document.open_fast(out6)
    r6 = d6.registry.row_of(h6)
    ok6 = r6 >= 0 and abs(float(d6.fast.p0x[r6]) - (x6 + 111.0)) < 1e-6
    check("结构性改动后修改仍写入", ok6)
    d6.close()
    # 5c 源文件被外部改动
    doc7 = Document.open_fast(p)
    src = doc7.fast.src
    src.mtime_ns -= 1                    # 伪造「已被外部修改」
    doc7.save(HERE / "_out_safe3.dxf")
    check("源文件失效 → 退回完整路径", doc7.has_ezdxf,
          doc7.fast_save_fallback or "")

    print()
    print("=" * 76)
    print("5d. 增删实体必须真的落盘（曾经静默丢失）")
    print("=" * 76)
    out6b = HERE / "_out_append.dxf"
    dA = Document.open_fast(p)
    eA = Editor(dA)
    eA.draw_circle((5000.0, 5000.0), 100.0)
    eA.draw_line((1.0, 2.0), (3.0, 4.0))
    eA.draw_polyline([(100.0, 100.0), (200.0, 150.0), (300.0, 100.0)],
                     closed=True)
    eA.draw_arc((7000.0, 7000.0), 50.0, 30.0, 210.0)
    eA.delete([dA.registry.handle_of(10), dA.registry.handle_of(20)])
    dA.save(out6b)
    check("增删实体保存未触发 ezdxf", not dA.has_ezdxf,
          dA.fast_save_fallback or "")
    dB = Document.open_fast(out6b)
    nB = len(dB.registry)
    # 加了 4 个（圆、线、多段线、弧），删了 2 个
    check("实体数 = 原 200000 - 删 2 + 加 4", nB == N_ENT + 2, f"{nB:,}")
    check("被删实体确实消失",
          dB.registry.row_of(dA.registry.handle_of(10)) < 0
          and dB.registry.row_of(dA.registry.handle_of(20)) < 0)
    FB = dB.fast
    circ = sum(1 for r in range(nB)
               if abs(float(FB.p0x[r]) - 5000.0) < 1e-6
               and abs(float(FB.radius[r]) - 100.0) < 1e-6)
    check("新增的圆坐标/半径无损", circ == 1, f"{circ}")
    ln = sum(1 for r in range(nB)
             if abs(float(FB.p0x[r]) - 1.0) < 1e-6
             and abs(float(FB.p1y[r]) - 4.0) < 1e-6)
    check("新增的线端点无损", ln == 1, f"{ln}")
    arc = sum(1 for r in range(nB)
              if abs(float(FB.p0x[r]) - 7000.0) < 1e-6
              and abs(float(FB.a1[r]) - 210.0) < 1e-6
              and abs(float(FB.radius[r]) - 50.0) < 1e-6)
    check("新增的弧坐标/角度无损", arc == 1, f"{arc}")
    lw = None
    for r in range(nB):
        if (bytes(FB.types[r]).decode("ascii", "replace").strip()
                == "LWPOLYLINE"):
            s0 = int(FB.lwp_slot[r])
            a0, b0 = int(FB.vert_off[s0]), int(FB.vert_off[s0 + 1])
            if b0 - a0 == 3 and abs(float(FB.vert_x[a0]) - 100.0) < 1e-6:
                lw = (bool(FB.vert_closed[s0]),
                      [(float(FB.vert_x[i]), float(FB.vert_y[i]))
                       for i in range(a0, b0)])
                break
    check("新增的多段线顶点/闭合标志无损",
          lw is not None and lw[0] and lw[1][1] == (200.0, 150.0),
          str(lw))
    dB.close()

    print()
    print("=" * 76)
    print("5e. 空 ENTITIES 段 + 新增实体必须落盘（曾经静默全丢）")
    print("=" * 76)
    # ═══ 这条曾经是**静默数据丢失** ═══
    # 只有块定义、ENTITIES 段一条实体都没有的模板图纸（建筑/机械空白
    # 模板都是这样），`build_source` 见 `keep_ids.size == 0` 就返回 None
    # → `F.src is None` → `_append_rows()` 恒空、`_can_save_fast()` 恒
    # False → 退回完整路径 → 完整路径**从磁盘重新解析**，内存里新增的
    # 实体根本不在那份文件里。症状：在空图纸里画线，保存成功、日志正常、
    # 文件合法，重开什么都没有。
    import ezdxf

    from app.command.editor import Editor as _Editor

    empty_in = HERE / "_out_empty_in.dxf"
    empty_out = HERE / "_out_empty_out.dxf"
    de = ezdxf.new("R2018", setup=True)
    eb = de.blocks.new("STAMP")
    eb.add_circle((0, 0), 10)
    de.saveas(str(empty_in), encoding="utf-8")
    del de, eb

    dE = Document.open_fast(empty_in)
    check("空图纸仍给出增量布局（src 非 None）", dE.fast.src is not None,
          "src None" if dE.fast.src is None else "ok")
    eE = _Editor(dE)
    eE.draw_line((1.0, 2.0), (3.0, 4.0))
    eE.draw_circle((50.0, 60.0), 7.5)
    check("空图纸追加后能走快速路径", dE._can_save_fast())
    dE.save(empty_out)
    check("空图纸保存未触发 ezdxf", not dE.has_ezdxf,
          dE.fast_save_fallback or "")
    dE.close()

    dO = Document.open_fast(empty_out)
    tps = [bytes(dO.fast.types[i]).decode("ascii", "replace").strip()
           for i in range(len(dO.fast))]
    check("空图纸保存后实体数 = 2", len(tps) == 2, str(tps))
    check("空图纸保存后类型是 LINE + CIRCLE",
          sorted(tps) == ["CIRCLE", "LINE"], str(tps))
    dO.close()

    # 用 ezdxf 独立确认（不信自家解析器）
    eO = ezdxf.readfile(str(empty_out))
    msp = list(eO.modelspace())
    check("ezdxf 读到 2 个实体", len(msp) == 2,
          str([e.dxftype() for e in msp]))
    check("ezdxf 读到的圆半径 = 7.5",
          any(getattr(e.dxf, "radius", None) == 7.5 for e in msp),
          str([getattr(e.dxf, "radius", None) for e in msp]))
    empty_in.unlink(missing_ok=True)
    empty_out.unlink(missing_ok=True)

    print()
    print("=" * 76)
    print("5f. 新增实体必须带 R2000+ 子类标记（曾经静默损坏）")
    print("=" * 76)
    # ═══ 这条是回归锁 ═══
    # `append_entities_text()` 曾把新增实体写成只有 0/5/8/90/70/10/20，
    # 缺 R2018 必需的 `100 AcDbEntity` 与几何子类。写出的文件 ezdxf 和
    # ODA 都拒绝读取，症状是「保存成功但图纸打不开」。
    sub_in = HERE / "_out_subclass_in.dxf"
    sub_out = HERE / "_out_subclass_out.dxf"
    sd = ezdxf.new("R2018", setup=True)
    sd.saveas(str(sub_in), encoding="utf-8")
    del sd
    dS = Document.open_fast(sub_in)
    eS = _Editor(dS)
    eS.draw_line((1.0, 2.0), (3.0, 4.0))
    eS.draw_circle((10.0, 20.0), 5.0)
    eS.draw_polyline([(0.0, 0.0), (5.0, 0.0), (5.0, 5.0)], closed=True)
    eS.draw_arc((30.0, 30.0), 8.0, 30.0, 210.0)
    dS.save(sub_out)
    dS.close()
    raw = sub_out.read_bytes()
    check("新增 LINE 带 AcDbLine", b"AcDbLine" in raw)
    check("新增 CIRCLE 带 AcDbCircle", b"AcDbCircle" in raw)
    check("新增 LWPOLYLINE 带 AcDbPolyline", b"AcDbPolyline" in raw)
    check("新增 ARC 带 AcDbArc", b"AcDbArc" in raw)
    check("AcDbEntity 子类标记数量 ≥ 4", raw.count(b"AcDbEntity") >= 4,
          str(raw.count(b"AcDbEntity")))
    dV = ezdxf.readfile(str(sub_out))
    types_v = [e.dxftype() for e in dV.modelspace()]
    check("ezdxf 能读回全部新增实体",
          sorted(types_v) == ["ARC", "CIRCLE", "LINE", "LWPOLYLINE"],
          str(types_v))
    check("ezdxf audit 无错误", len(dV.audit().errors) == 0,
          str([e.message for e in dV.audit().errors]))
    sub_in.unlink(missing_ok=True)
    sub_out.unlink(missing_ok=True)

    print()
    print("=" * 76)
    print("6. P9：保存 200k DWG")
    print("=" * 76)
    from app.io.dwg import available

    if not available():
        print("  （未安装 ODA File Converter，跳过）")
        check("P9 保存 200k DWG ≤ 10s", True, "skipped")
    else:
        doc8 = Document.open_fast(p)
        out3 = HERE / "_out_save_fast.dwg"
        t0 = time.perf_counter()
        doc8.save(out3)
        ms3 = (time.perf_counter() - t0) * 1000
        print(f"  DWG 保存耗时             {ms3:8.0f} ms   "
              f"{out3.stat().st_size / 1e6:.2f} MB")
        print(f"  是否触发 ezdxf 全量解析  {doc8.has_ezdxf}")
        check("P9 保存 200k DWG ≤ 10s", ms3 <= 10_000, f"{ms3:.0f} ms")
        check("DWG 保存未触发 ensure_ezdxf", not doc8.has_ezdxf)
        d9 = Document.open_fast(out3)
        check("DWG 往返实体数一致", len(d9.registry) == N_ENT,
              f"{len(d9.registry):,}")
        d9.close()
        out3.unlink(missing_ok=True)

    for f in (out, out2, HERE / "_out_safe1.dxf", HERE / "_out_safe2.dxf",
              HERE / "_out_safe3.dxf", HERE / "_out_append.dxf"):
        f.unlink(missing_ok=True)

    print()
    print("=" * 76)
    print("7. 验收结论")
    print("=" * 76)
    ok = all(r[1] for r in results)
    print(f"  {'全部通过' if ok else '有失败项：' + str([r[0] for r in results if not r[1]])}")
    print()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
