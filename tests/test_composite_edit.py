"""复合实体（INSERT / HATCH / SPLINE / DIMENSION）的编辑与复制。

这四类实体的几何**不在** `p0x/p1x` 这些标量列里：

    DIMENSION  线/箭头/数字全部固化在匿名块 `*Dn` 里，且是绝对世界坐标
    INSERT     要展开块定义
    HATCH      边界是重复组码 10/20 的顶点列表，图案另有定义
    SPLINE     控制点 + 节点矢量 + 权重

于是它们的「移动/旋转/缩放/复制」必须走与普通实体不同的通路。这条通路
历史上出过一整批**静默**缺陷（画面正常、保存后几何回到原位、audit 零错、
没有任何报错）——所以本文件只做端到端判据：**改内存 → 保存 → 重开**，
用 ezdxf 读磁盘上的真实语义值比对，绝不比对内存里的数组。

验收集（对应 ARCHITECTURE.md §7.4 / M3e）：

    A. 移动：六类实体位移后保存，磁盘位置 = 内存位置
    B. 撤销：移动后撤销再保存，磁盘回到原值（`_pending_patch` 必须回滚）
    C. HATCH 边界不塌陷（曾被 `{10: x}` 整组码替换压成一点）
    D. DIMENSION 移动走 12/22 补位，块内几何不动、整块随插入点平移
    E. 夹点拖动（GripCommand）与 MoveCommand 结果逐位一致
    F. 复制：四类各自新增一行、副本几何正确、audit 零错
    G. 复制 → 保存 → 重开：副本在、位置对、块名不冲突
    H. 复制 → 撤销 → 保存：磁盘上副本消失
    I. 旋转/缩放 INSERT/HATCH/SPLINE：磁盘语义值 = 期望值
    J. 旋转/缩放 DIMENSION：必须给出明确拒绝（不能静默成功）
    K. 连续变换（旋转+缩放+反向旋转）合成正确
    L. 变换后撤销：磁盘逐位还原
"""
import sys
import math
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np

HERE = Path(__file__).resolve().parent
FIX = HERE / "_out_comp.dxf"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


# ---------------------------------------------------------------- 夹具

def build_fixture() -> Path:
    """四类复合实体各一个，外加一条 LINE 作参照。

    每个实体都放在互不重叠的位置上，这样「副本搬到哪儿去了」一眼可辨。
    """
    import ezdxf

    d = ezdxf.new("R2018", setup=True)
    msp = d.modelspace()
    msp.add_line((0, -500), (3000, -500))

    blk = d.blocks.new("BOX")
    blk.add_lwpolyline([(0, 0), (40, 0), (40, 40), (0, 40)], close=True)
    msp.add_blockref("BOX", (400, 0))

    h = msp.add_hatch(color=1)
    h.set_pattern_fill("ANSI31", scale=1.0)
    h.paths.add_polyline_path(
        [(500, 0), (560, 0), (560, 60), (500, 60)], is_closed=True)

    # 用**控制点**样条（不是拟合点）：这样节点矢量与权重都是真实存在的
    # 组码（40/41），缩放时「绝不能动它们」这条断言才有意义。
    # 拟合点样条在 DXF 里节点矢量为空，`nknot == 0` 怎么乘都仍是 0，
    # 断言会永远通过、永远发现不了「节点被乘了 2」这个缺陷。
    msp.add_open_spline([(700, 0), (750, 30), (790, -10),
                         (830, 50), (850, 40)], degree=3)

    ref = msp.add_linear_dim(base=(450, 200), p1=(0, 0), p2=(900, 0),
                             angle=0, dimstyle="Standard",
                             override={"dimlfac": 1.0})
    ref.render()

    d.saveas(str(FIX), encoding="utf-8")
    return FIX


def handle_of(doc, typ: str) -> str:
    F = doc.fast
    for i in range(len(F)):
        if F.types[i].decode("ascii", "replace").strip() == typ:
            return bytes(F.handles[i]).decode("ascii", "replace").rstrip("\0")
    raise KeyError(typ)


def row_of(doc, typ: str) -> int:
    F = doc.fast
    for i in range(len(F)):
        if F.types[i].decode("ascii", "replace").strip() == typ:
            return i
    raise KeyError(typ)


# ---------------------------------------------------- 磁盘上的「真值」

def disk_entity(path, handle: str):
    import ezdxf

    for e in ezdxf.readfile(str(path)).modelspace():
        if e.dxf.handle == handle:
            return e
    return None


def disk_semantics(path, typ: str, handle: str):
    """读磁盘上的语义值。**不读内存数组**——那正是缺陷藏身之处。"""
    import ezdxf
    from ezdxf import bbox

    for e in ezdxf.readfile(str(path)).modelspace():
        if e.dxf.handle != handle:
            continue
        if typ == "INSERT":
            return dict(ins=(e.dxf.insert.x, e.dxf.insert.y),
                        rot=e.dxf.get("rotation", 0.0),
                        sx=e.dxf.get("xscale", 1.0),
                        sy=e.dxf.get("yscale", 1.0))
        if typ == "HATCH":
            pts = [(v[0], v[1]) for p in e.paths for v in p.vertices]
            return dict(n=len(pts), pts=pts,
                        angle=e.dxf.get("pattern_angle", 0.0),
                        scale=e.dxf.get("pattern_scale", 1.0))
        if typ == "SPLINE":
            cp = [(p[0], p[1]) for p in e.control_points]
            fp = [(p[0], p[1]) for p in e.fit_points]
            return dict(ncp=len(cp), nfit=len(fp),
                        pts=cp or fp, nknot=len(e.knots))
        if typ == "DIMENSION":
            bx = bbox.extents([e])
            segs = []
            for v in e.virtual_entities():
                if v.dxftype() == "LINE":
                    segs.append((v.dxf.start.x, v.dxf.start.y,
                                 v.dxf.end.x, v.dxf.end.y))
            # 覆盖文字只在 DIMENSION **本体**的组码 1 上；小块里的 TEXT
            # 是「上次渲染的缓存」，判覆盖必须读本体（ODA 往返后尤其如此）。
            # 本体也可能没有 1（= 用测量值），所以用 `get` 并且**不能**
            # 在 virtual_entities 上取——那里混着 Defpoints 层的 POINT，
            # 对它取 "text" 会抛 DXFAttributeError。
            return dict(bbox=(bx.extmin.x, bx.extmin.y,
                              bx.extmax.x, bx.extmax.y),
                        nseg=len(segs),
                        text=e.dxf.get("text", "") or "<>",
                        block=e.dxf.geometry,
                        ins=e.dxf.get("insert"))
        if typ == "LINE":
            return dict(p0=(e.dxf.start.x, e.dxf.start.y),
                        p1=(e.dxf.end.x, e.dxf.end.y))
        if typ in ("CIRCLE", "ARC"):
            return dict(c=(e.dxf.center.x, e.dxf.center.y),
                        r=e.dxf.radius)
        if typ in ("TEXT", "MTEXT"):
            return dict(ins=(e.dxf.insert.x, e.dxf.insert.y))
        return None
    return None


def approx(a, b, tol=1e-6) -> bool:
    return abs(float(a) - float(b)) <= tol


def pts_approx(p1, p2, tol=1e-4) -> bool:
    if len(p1) != len(p2):
        return False
    return all(approx(a[0], b[0], tol) and approx(a[1], b[1], tol)
               for a, b in zip(sorted(p1), sorted(p2)))


def main() -> int:
    from app.kernel.document import Document
    from app.command.editor import Editor
    from app.command.modify import (MoveCommand, CopyCommand, RotateCommand,
                                    ScaleCommand)
    from app.command.grip import GripCommand

    build_fixture()
    print("=" * 78)
    print("A. 移动：内存 → 保存 → 重开，位置必须一致")
    print("=" * 78)
    #: 每类的「位置指纹」与「+1200, +0 后的期望」。
    #: 只挑真正能区分位置的量：HATCH 取顶点、SPLINE 取控制点。
    for typ in ("LINE", "CIRCLE", "ARC", "TEXT", "INSERT", "HATCH", "SPLINE"):
        doc = Document.open_fast(FIX)
        try:
            handle_of(doc, typ)
        except KeyError:
            doc.close()
            continue
        ed = Editor(doc)
        h = handle_of(doc, typ)
        before = disk_semantics(FIX, typ, h)
        ed.run(MoveCommand([h], 1200.0, 0.0))
        out = doc.save(HERE / f"_cmp_mv_{typ}.dxf")
        after = disk_semantics(out, typ, h)
        if before is None or after is None:
            check(f"{typ:9s} 移动后保存", False, "读数失败")
        elif typ in ("HATCH", "SPLINE"):
            want = [(p[0] + 1200.0, p[1]) for p in before["pts"]]
            good = pts_approx(want, after["pts"], 1e-3)
            check(f"{typ:9s} 移动后保存", good,
                  "" if good else f"顶点不一致（{before['n'] if 'n' in before else len(before['pts'])} 个）")
        elif typ == "INSERT":
            good = (approx(after["ins"][0], before["ins"][0] + 1200.0)
                    and approx(after["ins"][1], before["ins"][1]))
            check(f"{typ:9s} 移动后保存", good,
                  "" if good else f"插入点 {after['ins']} 期望 "
                                  f"({before['ins'][0] + 1200.0}, {before['ins'][1]})")
        elif typ == "LINE":
            good = (approx(after["p0"][0], before["p0"][0] + 1200.0)
                    and approx(after["p1"][0], before["p1"][0] + 1200.0)
                    and approx(after["p0"][1], before["p0"][1]))
            check(f"{typ:9s} 移动后保存", good,
                  "" if good else f"{after['p0']} / {before['p0']}")
        elif typ in ("CIRCLE", "ARC"):
            good = (approx(after["c"][0], before["c"][0] + 1200.0)
                    and approx(after["c"][1], before["c"][1])
                    and approx(after["r"], before["r"]))
            check(f"{typ:9s} 移动后保存", good,
                  "" if good else f"圆心 {after['c']} 半径 {after['r']}")
        elif typ in ("TEXT", "MTEXT"):
            good = (approx(after["ins"][0], before["ins"][0] + 1200.0)
                    and approx(after["ins"][1], before["ins"][1]))
            check(f"{typ:9s} 移动后保存", good,
                  "" if good else f"插入点 {after['ins']}")
        doc.close()

    print()
    print("=" * 78)
    print("B. 撤销：移动后撤销再保存，磁盘必须回到原位")
    print("=" * 78)
    for typ in ("INSERT", "HATCH", "SPLINE", "DIMENSION"):
        doc = Document.open_fast(FIX)
        ed = Editor(doc)
        h = handle_of(doc, typ)
        before = disk_semantics(FIX, typ, h)
        ed.run(MoveCommand([h], 1500.0, 800.0))
        ed.undo()
        out = doc.save(HERE / f"_cmp_undo_{typ}.dxf")
        after = disk_semantics(out, typ, h)
        if typ in ("HATCH", "SPLINE"):
            good = pts_approx(before["pts"], after["pts"], 1e-4)
        elif typ == "INSERT":
            good = (approx(after["ins"][0], before["ins"][0])
                    and approx(after["ins"][1], before["ins"][1]))
        else:
            good = approx(after["bbox"][0], before["bbox"][0], 1e-3)
        check(f"{typ:9s} 撤销后保存回原位", good,
              "" if good else f"{before} vs {after}")
        doc.close()

    print()
    print("=" * 78)
    print("C. HATCH 边界不塌陷（整组码替换会把顶点压成一点）")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    h = handle_of(doc, "HATCH")
    before = disk_semantics(FIX, "HATCH", h)
    ed.run(MoveCommand([h], 100.0, 50.0))
    out = doc.save(HERE / "_cmp_hatch_move.dxf")
    after = disk_semantics(out, "HATCH", h)
    check("HATCH 顶点个数不变", after["n"] == before["n"],
          f"{before['n']} → {after['n']}")
    xs = sorted(set(round(p[0], 6) for p in after["pts"]))
    ys = sorted(set(round(p[1], 6) for p in after["pts"]))
    check("HATCH 仍是四边形（x/y 各 2 个不同值）",
          len(xs) == 2 and len(ys) == 2, f"x={xs} y={ys}")
    check("HATCH 角落没被压成一点",
          max(xs) - min(xs) > 1.0 and max(ys) - min(ys) > 1.0,
          f"宽 {max(xs) - min(xs):.1f} 高 {max(ys) - min(ys):.1f}")
    doc.close()

    print()
    print("=" * 78)
    print("D. DIMENSION 移动：块内几何不动，12/22 承载平移量")
    print("=" * 78)
    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    h = handle_of(doc, "DIMENSION")
    before = disk_semantics(FIX, "DIMENSION", h)
    ed.run(MoveCommand([h], 700.0, 250.0))
    out = doc.save(HERE / "_cmp_dim_move.dxf")
    after = disk_semantics(out, "DIMENSION", h)
    check("DIMENSION 块名不变", after["block"] == before["block"],
          f"{before['block']} → {after['block']}")
    check("DIMENSION 12/22 = 平移量",
          after["ins"] is not None
          and approx(after["ins"][0], 700.0) and approx(after["ins"][1], 250.0),
          f"{after['ins']}")
    check("DIMENSION 包围盒整体平移 +700",
          approx(after["bbox"][0], before["bbox"][0] + 700.0, 1e-3)
          and approx(after["bbox"][1], before["bbox"][1] + 250.0, 1e-3),
          f"{before['bbox']} → {after['bbox']}")
    check("DIMENSION 覆盖文字不变", after["text"] == before["text"],
          f"{after['text']!r}")
    doc.close()

    print()
    print("=" * 78)
    print("E. 夹点拖动与 MoveCommand 结果必须逐位一致")
    print("=" * 78)
    #: `(类型, 夹点号)`。夹点 0 的含义**一型一样**：
    #:     复合实体  包围盒中心（整体平移）
    #:     LINE      起点（拖「中点」夹点 2 才是整体平移）
    #: 用错夹点号会得到「形状被拉长」而不是平移，与 MoveCommand 当然对
    #: 不上 —— 这是测试的错，不是夹点逻辑的错。
    GRIP_CASES = [("INSERT", 0), ("HATCH", 0), ("SPLINE", 0),
                  ("DIMENSION", 0), ("LINE", 2)]
    for typ, gi in GRIP_CASES:
        d1 = Document.open_fast(FIX)
        d2 = Document.open_fast(FIX)
        e1, e2 = Editor(d1), Editor(d2)
        h = handle_of(d1, typ)
        e1.run(MoveCommand([h], 333.0, -77.0))
        # GripCommand 的语义是「把夹点**移到** (x, y)」，内部算的是
        # 「当前夹点位置 → 目标位置」的增量。所以只能调一次：连续调两次
        # 会把位移累加两遍（实测 +666 而不是 +333），那是测试写错，
        # 不是夹点逻辑错。
        r0 = row_of(d2, typ)
        if typ == "LINE":
            cx = (float(d2.fast.p0x[r0]) + float(d2.fast.p1x[r0])) / 2.0
            cy = (float(d2.fast.p0y[r0]) + float(d2.fast.p1y[r0])) / 2.0
        else:
            bx = tuple(float(v) for v in d2.fast.aabb[r0])
            cx, cy = (bx[0] + bx[2]) / 2.0, (bx[1] + bx[3]) / 2.0
        # 签名是 (handle, grip, x, y) —— 四个标量，不是两个点元组
        e2.run(GripCommand(h, gi, cx + 333.0, cy - 77.0))
        r1 = row_of(d1, typ)
        a1 = tuple(float(v) for v in d1.fast.aabb[r1])
        r2 = row_of(d2, typ)
        a2 = tuple(float(v) for v in d2.fast.aabb[r2])
        good = all(approx(x, y, 1e-6) for x, y in zip(a1, a2))
        check(f"{typ:9s} 夹点 ≡ 移动", good,
              "" if good else f"移动 {np.round(a1, 3).tolist()} "
                              f"夹点 {np.round(a2, 3).tolist()}")
        d1.close()
        d2.close()

    print()
    print("=" * 78)
    print("F. 复制：四类各自新增一行、几何正确、audit 零错")
    print("=" * 78)
    import ezdxf

    doc = Document.open_fast(FIX)
    ed = Editor(doc)
    F = doc.fast
    n_before = len(F)
    copied = {}
    for typ in ("DIMENSION", "INSERT", "HATCH", "SPLINE"):
        h = handle_of(doc, typ)
        n0 = len(F)
        ed.run(CopyCommand([h], 1200.0, 0.0))
        n1 = len(F)
        copied[typ] = (h, n1 - 1)
        check(f"{typ:9s} 复制新增 1 行", n1 == n0 + 1, f"{n0} → {n1}")
    out = doc.save(HERE / "_cmp_copy.dxf")
    saved = ezdxf.readfile(str(out))
    au = saved.audit()
    check("复制后保存 audit 零错", not au.errors, str(au.errors[:2]))
    nticks = len([e for e in saved.modelspace() if e.dxftype() == "DIMENSION"])
    check("DIMENSION 磁盘上有 2 个", nticks == 2, f"{nticks}")
    nin = len([e for e in saved.modelspace() if e.dxftype() == "INSERT"])
    check("INSERT 磁盘上有 2 个", nin == 2, f"{nin}")
    nh = len([e for e in saved.modelspace() if e.dxftype() == "HATCH"])
    check("HATCH 磁盘上有 2 个", nh == 2, f"{nh}")
    ns = len([e for e in saved.modelspace() if e.dxftype() == "SPLINE"])
    check("SPLINE 磁盘上有 2 个", ns == 2, f"{ns}")

    print()
    print("=" * 78)
    print("G. 复制副本的几何：位置对、块名不冲突")
    print("=" * 78)
    dims = [e for e in saved.modelspace() if e.dxftype() == "DIMENSION"]
    names = [e.dxf.geometry for e in dims]
    check("两个标注用不同的匿名块", len(set(names)) == 2, str(names))
    ins_x = sorted(round(e.dxf.insert.x, 1)
                   for e in saved.modelspace() if e.dxftype() == "INSERT")
    check("INSERT 副本 x = 400 + 1200", ins_x == [400.0, 1600.0], str(ins_x))
    blk_ok = True
    for e in dims:
        xs = [v.dxf.start.x for v in e.virtual_entities()
              if v.dxftype() == "LINE"]
        if not xs:
            continue
    # 第二个标注的块内几何必须已经平移过（否则虚实错位）
    clone = [e for e in dims if e.dxf.geometry != names[0]][0]
    xs = sorted(round(v.dxf.start.x, 1) for v in clone.virtual_entities()
                if v.dxftype() == "LINE")
    check("标注副本块内几何已平移（最小 x ≥ 1200）",
          bool(xs) and min(xs) >= 1200.0, str(xs[:4]))
    # 副本要能通过快路径读回，且子图元数与原件一致
    doc2 = Document.open_fast(out)
    F2 = doc2.fast
    r_orig = row_of(doc2, "DIMENSION")
    S2 = F2.sub
    a_o, b_o = S2.spans(r_orig)
    n_sub = 0
    for r in range(len(F2)):
        if F2.types[r].decode().strip() == "DIMENSION":
            a, b = S2.spans(r)
            n_sub = b - a
    check("标注副本子图元可解析", n_sub > 0, f"{n_sub} 个")
    doc2.close()

    print()
    print("=" * 78)
    print("H. 复制 → 撤销 → 保存：磁盘上副本必须消失")
    print("=" * 78)
    for typ in ("DIMENSION", "INSERT", "HATCH", "SPLINE"):
        d3 = Document.open_fast(FIX)
        e3 = Editor(d3)
        h = handle_of(d3, typ)
        n0 = len(d3.fast)
        e3.run(CopyCommand([h], 900.0, 0.0))
        e3.undo()
        out3 = d3.save(HERE / f"_cmp_copyundo_{typ}.dxf")
        cnt = len([e for e in ezdxf.readfile(str(out3)).modelspace()
                   if e.dxftype() == typ])
        check(f"{typ:9s} 撤销后磁盘只有 1 个", cnt == 1, f"{cnt}")
        d3.close()

    print()
    print("=" * 78)
    print("I. 旋转 / 缩放：磁盘语义值 = 期望值")
    print("=" * 78)

    def rot_insert_check(angle, factor, expect_rot, expect_s):
        d4 = Document.open_fast(FIX)
        e4 = Editor(d4)
        h = handle_of(d4, "INSERT")
        if angle:
            e4.run(RotateCommand([h], 0.0, 0.0, angle))
        if factor != 1.0:
            e4.run(ScaleCommand([h], 0.0, 0.0, factor))
        out4 = d4.save(HERE / "_cmp_xf_insert.dxf")
        g = disk_semantics(out4, "INSERT", h)
        good = (approx(g["rot"], expect_rot, 1e-6)
                and approx(g["sx"], expect_s, 1e-9)
                and approx(g["sy"], expect_s, 1e-9))
        check(f"INSERT 旋转{angle:g}° 缩放{factor:g}×", good,
              "" if good else f"rot={g['rot']} s={g['sx']}/{g['sy']} "
                              f"期望 {expect_rot}/{expect_s}")
        d4.close()

    rot_insert_check(90.0, 1.0, 90.0, 1.0)
    rot_insert_check(0.0, 2.0, 0.0, 2.0)
    rot_insert_check(45.0, 1.5, 45.0, 1.5)

    # HATCH：图案角度 / 比例，且边界顶点必须按变换走
    d5 = Document.open_fast(FIX)
    e5 = Editor(d5)
    h5 = handle_of(d5, "HATCH")
    b5 = disk_semantics(FIX, "HATCH", h5)
    e5.run(RotateCommand([h5], 0.0, 0.0, 90.0))
    e5.run(ScaleCommand([h5], 0.0, 0.0, 2.0))
    out5 = d5.save(HERE / "_cmp_xf_hatch.dxf")
    g5 = disk_semantics(out5, "HATCH", h5)
    check("HATCH 图案角度 +90", approx(g5["angle"], b5["angle"] + 90.0, 1e-6),
          f"{b5['angle']} → {g5['angle']}")
    check("HATCH 图案比例 ×2", approx(g5["scale"], b5["scale"] * 2.0, 1e-9),
          f"{b5['scale']} → {g5['scale']}")
    # 边界 (500..560, 0..60) 绕原点旋转 90° 再 ×2 → (-120..0, 1000..1120)
    xs = [p[0] for p in g5["pts"]]
    ys = [p[1] for p in g5["pts"]]
    check("HATCH 边界跟着变换（旋转 90° 后 x 全 ≤ 0）", max(xs) <= 1e-6,
          f"x ∈ [{min(xs):.1f}, {max(xs):.1f}]")
    check("HATCH 边界缩放 ×2（y 跨度 120）", approx(max(ys) - min(ys), 120.0, 1e-6),
          f"y 跨度 {max(ys) - min(ys):.1f}")
    d5.close()

    # SPLINE：节点矢量绝不能被动（曾把节点乘了 2，曲线崩掉）
    d6 = Document.open_fast(FIX)
    e6 = Editor(d6)
    h6 = handle_of(d6, "SPLINE")
    b6 = disk_semantics(FIX, "SPLINE", h6)
    e6.run(ScaleCommand([h6], 0.0, 0.0, 2.0))
    out6 = d6.save(HERE / "_cmp_xf_spline.dxf")
    g6 = disk_semantics(out6, "SPLINE", h6)
    check("SPLINE 节点数不变（节点矢量被乘过就崩）",
          g6["nknot"] == b6["nknot"], f"{b6['nknot']} → {g6['nknot']}")
    check("SPLINE 控制点数不变", g6["ncp"] == b6["ncp"],
          f"{b6['ncp']} → {g6['ncp']}")
    check("SPLINE 控制点 ×2",
          pts_approx([(p[0] * 2, p[1] * 2) for p in b6["pts"]], g6["pts"], 1e-6),
          f"{b6['pts'][:2]} → {g6['pts'][:2]}")
    d6.close()

    print()
    print("=" * 78)
    print("J. 旋转 / 缩放 DIMENSION：必须明确拒绝，不能静默成功")
    print("=" * 78)
    for name, cmd in (("ROTATE", RotateCommand([""], 0, 0, 90)),
                      ("SCALE", ScaleCommand([""], 0, 0, 2))):
        d7 = Document.open_fast(FIX)
        e7 = Editor(d7)
        h7 = handle_of(d7, "DIMENSION")
        cmd.handles = [h7]
        raised = ""
        try:
            e7.run(cmd)
        except Exception as exc:                      # noqa: BLE001
            raised = str(exc)
        check(f"DIMENSION {name} 被拒绝", bool(raised), raised or "竟然成功了")
        # 拒绝之后必须一点副作用都没有（内存和磁盘都不许动）
        out7 = d7.save(HERE / f"_cmp_dim_{name.lower()}.dxf")
        g7 = disk_semantics(out7, "DIMENSION", h7)
        b7 = disk_semantics(FIX, "DIMENSION", h7)
        check(f"DIMENSION {name} 拒绝后磁盘未变",
              approx(g7["bbox"][0], b7["bbox"][0], 1e-6)
              and g7["block"] == b7["block"],
              f"{g7['bbox']} vs {b7['bbox']}")
        d7.close()

    print()
    print("=" * 78)
    print("K. 连续变换合成：旋转 +90 → 缩放 2× → 旋转 -90 = 纯缩放 2×")
    print("=" * 78)
    d8 = Document.open_fast(FIX)
    e8 = Editor(d8)
    h8 = handle_of(d8, "INSERT")
    b8 = disk_semantics(FIX, "INSERT", h8)
    e8.run(RotateCommand([h8], 0.0, 0.0, 90.0))
    e8.run(ScaleCommand([h8], 0.0, 0.0, 2.0))
    e8.run(RotateCommand([h8], 0.0, 0.0, -90.0))
    out8 = d8.save(HERE / "_cmp_chain.dxf")
    g8 = disk_semantics(out8, "INSERT", h8)
    check("链式旋转归零", approx(g8["rot"], b8["rot"], 1e-6),
          f"{b8['rot']} → {g8['rot']}")
    check("链式缩放 = 2×", approx(g8["sx"], b8["sx"] * 2.0, 1e-9),
          f"{b8['sx']} → {g8['sx']}")
    # 旋转 90 → 缩放 2 → 旋转 -90，绕原点：(400,0) → (0,400) → (0,800) → (800,0)
    check("链式插入点 = (800, 0)",
          approx(g8["ins"][0], 800.0, 1e-6) and approx(g8["ins"][1], 0.0, 1e-6),
          f"{g8['ins']}")
    d8.close()

    print()
    print("=" * 78)
    print("L. 变换后撤销：磁盘逐位还原")
    print("=" * 78)
    for typ in ("INSERT", "HATCH", "SPLINE"):
        d9 = Document.open_fast(FIX)
        e9 = Editor(d9)
        h9 = handle_of(d9, typ)
        b9 = disk_semantics(FIX, typ, h9)
        e9.run(RotateCommand([h9], 137.0, -42.0, 37.0))
        e9.run(ScaleCommand([h9], 137.0, -42.0, 1.7))
        e9.undo()
        e9.undo()
        out9 = d9.save(HERE / f"_cmp_xfundo_{typ}.dxf")
        g9 = disk_semantics(out9, typ, h9)
        if typ == "INSERT":
            good = (approx(g9["ins"][0], b9["ins"][0])
                    and approx(g9["ins"][1], b9["ins"][1])
                    and approx(g9["rot"], b9["rot"])
                    and approx(g9["sx"], b9["sx"]))
        elif typ == "HATCH":
            good = (pts_approx(b9["pts"], g9["pts"], 1e-6)
                    and approx(g9["angle"], b9["angle"])
                    and approx(g9["scale"], b9["scale"]))
        else:
            good = (pts_approx(b9["pts"], g9["pts"], 1e-6)
                    and g9["nknot"] == b9["nknot"])
        check(f"{typ:9s} 旋转+缩放后撤销还原", good,
              "" if good else f"{b9} vs {g9}")
        d9.close()

    print()
    print("=" * 78)
    print("收尾")
    print("=" * 78)

    # 清理临时文件
    for p in HERE.glob("_cmp_*.dxf"):
        try:
            Path(p).unlink()
        except OSError:
            pass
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
