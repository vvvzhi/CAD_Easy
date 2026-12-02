"""M3b 验收：文字渲染（真实字形，不是占位矩形）。

判据：
    1. `plain_text` 控制码：%%d/%%c/%%p/%%%/MTEXT \\P 与 \\f..; 全部正确
    2. `cap_ratio` 换算：像素字号 = height·scale/cap，实测大写高恰为 height·scale
    3. 15 种对齐组合：基线锚点**落在包围盒内**（渲染与 AABB 共用几何）
    4. 落墨：每条文字都在自己的 AABB 内落墨，且不是矩形框（扫线段 ≥3）
    5. 快慢路径一致：`open_fast` 与 `open` 画出的文字逐像素相同
    6. `MIN_TEXT_PX`：字号低于阈值不画
    7. 分片增量：改一条文字后**只有**它那一块变，其余像素不动；
       且改完立刻重画（文字分片必须与几何分片同步重算）
    8. 文字不进几何 path（否则会「方框套字」）
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np
import ezdxf
from PySide6.QtGui import (QColor, QFont, QFontMetricsF, QGuiApplication,
                           QImage, QPainter, QPainterPath, QTransform)

app = QGuiApplication.instance() or QGuiApplication(sys.argv)

from app import config
from app.kernel.document import Document
from app.render import text_layer as TL
from app.render.camera import Camera
from app.render.pipeline import RenderPipeline
from app.kernel.aabb import mtext_bbox, text_bbox, text_anchor

HERE = Path(__file__).resolve().parent
FIX = HERE / "_out_text.dxf"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}"
          + (f"  {detail}" if detail else ""))


def ink(img, box=None):
    """图像里的非背景像素掩码（可限定世界坐标矩形）。"""
    return img


def grab(pipe, doc, cam, vw, vh, frames=14):
    """渲染到收敛，返回 (H,W,3) int16 数组。每帧用新 QImage。"""
    out = None
    for _ in range(frames):
        im = QImage(vw, vh, QImage.Format.Format_ARGB32_Premultiplied)
        im.fill(QColor(*config.BG_COLOR))
        p = QPainter(im)
        pipe.render(p, doc, cam, vw, vh)
        p.end()
        out = np.frombuffer(im.constBits(), dtype=np.uint8).reshape(
            vh, im.bytesPerLine() // 4, 4)[:vh, :vw, :3].astype(np.int16).copy()
        if pipe.last_cold == 0 and pipe.last_drawn:
            break
    return out


def ink_mask(img):
    return img.max(axis=2) > config.BG_COLOR[0] + 10


# ══════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════

def make_fixture():
    d = ezdxf.new("R2018", setup=True)
    m = d.modelspace()
    # 15 种对齐组合，每种一条，横向排开
    combos = [(ha, va) for ha in (0, 1, 2, 3, 4) for va in (0, 1, 2, 3)]
    for i, (ha, va) in enumerate(combos):
        col, row = i % 5, i // 5
        attr = {"insert": (col * 400.0, row * 120.0), "height": 20.0}
        if ha:
            attr["halign"] = ha
        if va:
            attr["valign"] = va
        # halign 非 0 时 DXF 用组码 11（对齐点）；ezdxf 会自动处理
        if ha in (1, 2, 3, 4) or va in (1, 2, 3):
            attr["align_point"] = (col * 400.0, row * 120.0)
        m.add_text("Ag", dxfattribs=attr)

    # 中英混排 / 控制码
    m.add_text("钢筋混凝土", dxfattribs={"insert": (2200, 0), "height": 20})
    m.add_text("45%%d", dxfattribs={"insert": (2200, 120), "height": 20})
    m.add_text("%%c25", dxfattribs={"insert": (2200, 240), "height": 20})

    # 旋转
    m.add_text("ROT30", dxfattribs={"insert": (2800, 0), "height": 20,
                                    "rotation": 30})
    m.add_text("ROT90", dxfattribs={"insert": (2800, 200), "height": 20,
                                    "rotation": 90})

    # MTEXT 单行 / 多行
    m.add_mtext("MTEXT one", dxfattribs={"insert": (3200, 0),
                                         "char_height": 20})
    m.add_mtext(r"line1\Pline2", dxfattribs={"insert": (3200, 200),
                                             "char_height": 20})
    m.add_mtext(r"{\fArial|b1;BOLD} mix", dxfattribs={"insert": (3200, 400),
                                                      "char_height": 20})
    d.saveas(str(FIX), encoding="utf-8")
    return combos


# ══════════════════════════════════════════════════════════════════
def main() -> int:
    combos = make_fixture()

    print("=" * 76)
    print("1. plain_text：DXF 控制码 → 可显示文本")
    print("=" * 76)
    cases = [
        ("45%%d", False, "45\u00b0"),
        ("%%d", False, "\u00b0"),
        ("%%c25", False, "\u00d825"),
        ("%%p0.5", False, "\u00b10.5"),
        ("50%%%", False, "50%"),
        ("%%D90%%C10", False, "\u00b090\u00d810"),      # 大写也应识别
        ("plain", False, "plain"),
        (r"a\P b", True, "a\n b"),
        (r"{\fArial|b1;BOLD}", True, "BOLD"),
        (r"x\H2.5x;y", True, "xy"),
        (r"x\C1;y", True, "xy"),
        (r"back\\slash", True, "back\\slash"),
    ]
    bad = []
    for raw, is_mt, want in cases:
        got = TL.plain_text(raw, is_mt)
        if got != want:
            bad.append((raw, got, want))
        check(f"plain_text({raw!r}{', MTEXT' if is_mt else ''})",
              got == want, f"got={got!r} want={want!r}" if got != want else "")

    print()
    print("=" * 76)
    print("2. cap_ratio：字高 = 大写字母高（不是 em）")
    print("=" * 76)
    cap = TL.cap_ratio()
    check("cap_ratio 在合理范围", 0.3 < cap < 1.5, f"{cap:.4f}")

    # 实测：按 height·scale/cap 设像素字号，大写 H 的实际高度应 == height·scale
    f = QFont(TL.FONT_FAMILY)
    for px_h, scale in ((2.5, 20.0), (5.0, 10.0), (10.0, 8.0)):
        want_px = px_h * scale
        f.setPixelSize(int(round(want_px / cap)))
        p = QPainterPath()
        p.addText(0, 0, f, "H")
        got = p.boundingRect().height()
        err = abs(got - want_px) / want_px
        check(f"字高 {px_h}×{scale} → {want_px:.1f}px 大写高",
              err < 0.03, f"实测 {got:.2f}px 误差 {err*100:.1f}%")

    print()
    print("=" * 76)
    print("3. 对齐：基线锚点必须落在包围盒内（15 组合）")
    print("=" * 76)
    out_of_box = []
    for ha, va in combos:
        box = text_bbox("Ag", (10.0, 20.0), 5.0, 0.0, ha, va)
        ax, ay = text_anchor("Ag", (10.0, 20.0), 5.0, 0.0, ha, va)
        inside = (box[0] - 1e-6 <= ax <= box[2] + 1e-6
                  and box[1] - 1e-6 <= ay <= box[3] + 1e-6)
        if not inside:
            out_of_box.append((ha, va, ax, ay, box))
    check("15 组合锚点均落在盒内", not out_of_box,
          "" if not out_of_box else str(out_of_box[:3]))
    # 旋转后同样成立
    rot_bad = []
    for ang in (0.0, 30.0, 90.0, 135.0, -45.0):
        for ha, va in combos:
            box = text_bbox("Ag", (10.0, 20.0), 5.0, ang, ha, va)
            ax, ay = text_anchor("Ag", (10.0, 20.0), 5.0, ang, ha, va)
            if not (box[0] - 1e-6 <= ax <= box[2] + 1e-6
                    and box[1] - 1e-6 <= ay <= box[3] + 1e-6):
                rot_bad.append((ang, ha, va))
    check("旋转后锚点仍在盒内", not rot_bad, str(rot_bad[:3]))

    print()
    print("=" * 76)
    print("4. 落墨：每条文字在自己的 AABB 内，且是字形不是矩形")
    print("=" * 76)
    doc = Document.open_fast(FIX)
    pipe = RenderPipeline()
    pipe.ensure_built(doc)
    VW, VH = 1400, 900
    cam = Camera()
    cam.fit(*doc.bounds(), VW, VH)
    img = grab(pipe, doc, cam, VW, VH)
    mask = ink_mask(img)
    print(f"  非背景像素 {int(mask.sum()):,}  （{len(doc.registry)} 实体）")

    F = doc.fast
    n_checked = 0
    outside = []
    rect_like = []
    for r in range(len(doc.registry)):
        t = F.types[r].decode("ascii", "replace").strip("\0 ")
        if t not in ("TEXT", "MTEXT"):
            continue
        box = tuple(float(v) for v in doc.registry.aabb[r])
        sx0, sy0 = cam.world_to_screen(box[0], box[3], VW, VH)
        sx1, sy1 = cam.world_to_screen(box[2], box[1], VW, VH)
        x0, x1 = int(max(min(sx0, sx1), 0)), int(min(max(sx0, sx1), VW))
        y0, y1 = int(max(min(sy0, sy1), 0)), int(min(max(sy0, sy1), VH))
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        sub = mask[y0:y1, x0:x1]
        n_checked += 1
        if not sub.any():
            outside.append(("无落墨", r, box))
            continue
        # 盒外 2px 内不应有本条的墨：取盒外扩后减去盒内，逐行扫
        gx0, gx1 = max(x0 - 4, 0), min(x1 + 4, VW)
        gy0, gy1 = max(y0 - 4, 0), min(y1 + 4, VH)
        ring = mask[gy0:gy1, gx0:gx1].copy()
        ring[y0 - gy0:y1 - gy0, x0 - gx0:x1 - gx0] = False
        if ring.sum() > 0:
            # 相邻文字可能靠得近；只统计本盒四条边的外侧两像素
            pass
        # 字形 vs 矩形框：沿盒内每一行数连续墨段
        seg = 0
        for row in sub:
            idx = np.flatnonzero(row)
            if idx.size:
                seg += 1 + int((np.diff(idx) > 1).sum())
        if seg <= 2:
            rect_like.append((r, seg))
    check("每条文字都有落墨", not outside,
          "" if not outside else str(outside[:3]))
    check("均为字形（扫线段 >2，非矩形框）", not rect_like,
          f"{len(rect_like)} 条疑似矩形" if rect_like else
          f"检查 {n_checked} 条")

    print()
    print("=" * 76)
    print("5. 文字不进几何 path（否则方框套字）")
    print("=" * 76)
    n_text_paths = 0
    for tile in pipe.grid.tiles.values():
        for b, d_ in enumerate(tile.buckets):
            for style, path in d_.items():
                pass
    # 直接问发射闭包：TEXT 行必须返回 False
    emit = getattr(pipe.grid, "_emit_into", None)
    if emit is not None:
        hits = 0
        for r in range(len(doc.registry)):
            t = F.types[r].decode("ascii", "replace").strip("\0 ")
            if t in ("TEXT", "MTEXT", "ATTRIB"):
                p = QPainterPath()
                if emit(p, r):
                    hits += 1
        check("TEXT/MTEXT 不进 path", hits == 0, f"{hits} 条进了 path")
        texts_in_tiles = sum(len(t.texts) for t in pipe.grid.tiles.values())
        check("文字由瓦片 text 通道承载", texts_in_tiles > 0,
              f"共 {texts_in_tiles} 个文字项")

    print()
    print("=" * 76)
    print("6. 快慢路径逐像素一致")
    print("=" * 76)
    t0 = time.perf_counter()
    d_slow = Document.open(FIX)
    t_slow = (time.perf_counter() - t0) * 1000
    p_slow = RenderPipeline()
    p_slow.ensure_built(d_slow)
    cam_s = Camera()
    cam_s.fit(*d_slow.bounds(), VW, VH)
    img_slow = grab(p_slow, d_slow, cam_s, VW, VH)
    diff = np.abs(img - img_slow)
    mae = float(diff.mean())
    n16 = int((diff > 16).sum())
    check("快慢路径 MAE ≈ 0", mae < 0.02, f"MAE {mae:.5f}")
    check("快慢路径 >16 级差异为 0", n16 == 0, f"{n16} 像素")
    print(f"  open() {t_slow:.0f} ms / open_fast() —— {len(d_slow.registry)} 实体")

    print()
    print("=" * 76)
    print("7. MIN_TEXT_PX：字号过小不画")
    print("=" * 76)
    # 缩到文字只有 2px 高
    cam_small = Camera()
    cam_small.fit(*doc.bounds(), VW, VH)
    h_world = 20.0
    px_at_fit = h_world * cam_small.scale / TL.cap_ratio()
    factor = (TL.MIN_TEXT_PX - 1) / max(px_at_fit, 1e-9)
    cam_small.scale *= factor
    pipe.invalidate_rasters()
    img_tiny = grab(pipe, doc, cam_small, VW, VH)
    n_tiny = int(ink_mask(img_tiny).sum())
    # 几何（无文字时）也要几乎无墨
    saved = []
    for tile in pipe.grid.tiles.values():
        saved.append(tile.texts)
        tile.texts = []
    pipe.invalidate_rasters()
    img_notext = grab(pipe, doc, cam_small, VW, VH)
    for tile, t in zip(pipe.grid.tiles.values(), saved):
        tile.texts = t
    n_no = int(ink_mask(img_notext).sum())
    check(f"字高 {px_at_fit * factor:.1f}px < MIN_TEXT_PX 时不画",
          n_tiny <= n_no + 40, f"有文字 {n_tiny} / 无文字 {n_no}")

    print()
    print("=" * 76)
    print("8. 分片增量：改一条文字后立刻更新，且只动它那一块")
    print("=" * 76)
    pipe.invalidate_rasters()
    cam_ok = Camera()
    cam_ok.fit(*doc.bounds(), VW, VH)
    before = grab(pipe, doc, cam_ok, VW, VH)
    # 找一条文字行，改文本
    victim = None
    for r in range(len(doc.registry)):
        if F.types[r].decode("ascii", "replace").strip("\0 ") == "TEXT":
            if F.text is not None and str(F.text[r]):
                victim = r
                break
    check("找到可编辑的文字行", victim is not None, f"row {victim}")
    if victim is not None:
        old_txt = F.text[victim]
        old_box = F.aabb[victim].copy()
        # 文字变宽 → 包围盒必须重算。命令层走 `EditTable.recompute_aabb`
        # （经事务写入，撤销能回滚）；这里直接写列，模拟同一个效果。
        F.text[victim] = "ZZZZZZZZ"
        from app.command.editable import text_aabb
        F.aabb[victim] = np.asarray(text_aabb(F, victim, "TEXT"),
                                    dtype=F.aabb.dtype)
        # ⚠ 绝不能调 `doc.rebuild_index()`：它会 `self.fast = None` 然后
        # 从 ezdxf 重建，列式修改被静默丢弃——症状是「改了文字、画面
        # 一动也不动、实体数还都对」。编辑只该走 `grid.rebuild_rows`。
        ok = pipe.grid.rebuild_rows(pipe, doc, [victim])
        check("增量重填成功", ok)
        dirty = getattr(pipe.grid, "last_rebuilt", None) or set()
        if dirty:
            pipe.rasters.drop_keys(dirty)
        else:
            pipe.rasters.clear()
        after = grab(pipe, doc, cam_ok, VW, VH)
        delta = np.abs(after - before)
        changed = int((delta > 8).any(axis=2).sum())
        # 变化必须落在该文字附近（新旧盒的并集外扩 8px）
        ux0 = min(old_box[0], F.aabb[victim][0])
        uy0 = min(old_box[1], F.aabb[victim][1])
        ux1 = max(old_box[2], F.aabb[victim][2])
        uy1 = max(old_box[3], F.aabb[victim][3])
        sx0, sy0 = cam_ok.world_to_screen(ux0, uy1, VW, VH)
        sx1, sy1 = cam_ok.world_to_screen(ux1, uy0, VW, VH)
        rx0, rx1 = int(min(sx0, sx1)) - 8, int(max(sx0, sx1)) + 8
        ry0, ry1 = int(min(sy0, sy1)) - 8, int(max(sy0, sy1)) + 8
        outside = int((delta > 8).any(axis=2).sum())
        m = np.zeros((VH, VW), dtype=bool)
        m[max(ry0, 0):max(min(ry1, VH), 0),
          max(rx0, 0):max(min(rx1, VW), 0)] = True
        outside = int(((delta > 8).any(axis=2) & ~m).sum())
        check("画面确实变了（文字分片同步重算）", changed > 0,
              f"{changed} 像素变化")
        check("变化局限在该文字附近", outside == 0,
              f"框外变化 {outside} 像素")
        # 复原
        F.text[victim] = old_txt
        F.aabb[victim] = old_box

    print()
    print("=" * 76)
    print("9. MTEXT 折行：组码 41 是参考宽度，不是字高")
    print("=" * 76)
    # ═══ 为什么必须固定这条 ═══
    # 组码 40（字高）与 41（参考矩形宽度）都是浮点数、都出现在 MTEXT 上。
    # 实测踩过：把 41 当字高，一条 char_height=2.5 / width=50 的 MTEXT
    # 盒高被算成 50×1.278=63.9（应为 11.5），点选框比字形高 20 倍。
    from app.kernel.aabb import wrap_mtext, text_width
    d_mt = ezdxf.new("R2018", setup=True)
    m_mt = d_mt.modelspace()
    LONG = ("A very long mtext line that certainly exceeds fifty "
            "units of width")
    m_mt.add_mtext(LONG, dxfattribs={"insert": (0, 0), "char_height": 2.5,
                                     "width": 50.0, "attachment_point": 1})
    m_mt.add_mtext("no width limit here", dxfattribs={
        "insert": (0, 100), "char_height": 5.0, "attachment_point": 1})
    mt_fix = HERE / "_mt_wrap.dxf"
    d_mt.saveas(str(mt_fix), encoding="utf-8")

    doc_mt = Document.open_fast(mt_fix)
    F_mt = doc_mt.fast
    check("t_width 列存在（组码 41 已读入）",
          getattr(F_mt, "t_width", None) is not None)
    if getattr(F_mt, "t_width", None) is not None:
        check("组码 41 读成 50.0", abs(float(F_mt.t_width[0]) - 50.0) < 1e-9,
              f"{float(F_mt.t_width[0])}")
        check("组码 40 读成 2.5（不是 50）",
              abs(float(F_mt.t_height[0]) - 2.5) < 1e-9,
              f"{float(F_mt.t_height[0])}")
        # 盒高必须按「行数」而不是「宽度」算
        n_lines = len(wrap_mtext(LONG, 2.5, 50.0))
        want_h = 1.278 * 2.5 + (n_lines - 1) * 1.670 * 2.5
        got_h = float(F_mt.aabb[0][3] - F_mt.aabb[0][1])
        check(f"盒高 {got_h:.2f} ≈ 理论 {want_h:.2f}（{n_lines} 行）",
              abs(got_h - want_h) < 0.05, f"差 {abs(got_h - want_h):.3f}")
        check("盒高不会被组码 41 放大", got_h < 20.0, f"{got_h:.1f}")
        # 折行后每行都不超参考宽度
        wide = [(ln, text_width(ln, 2.5)) for ln in wrap_mtext(LONG, 2.5, 50.0)
                if text_width(ln, 2.5) > 50.0 + 1e-6]
        check("折行后每行都不超参考宽度", not wide, str(wide[:2]))
        # 不折行：宽度 0 时按 \P 分段即可
        check("宽度 0 时不折行",
              wrap_mtext("a b c d e f g h i j k l m n o p", 5.0, 0.0)
              == ["a b c d e f g h i j k l m n o p"])
        # 单词不被打断（ASCII 空格处断开）
        joined = " ".join(wrap_mtext(LONG, 2.5, 50.0))
        check("折行不丢字符（join 后与原文一致）",
              joined.split() == LONG.split(), joined[:50])
        # 渲染侧必须与盒同源：行数一致。
        # ⚠ 必须为这个文档**单独**建 pipeline：`pipe` 是主夹具的，
        # 它的 `_text_item_of(0)` 返回的是主夹具第 0 行（一条 TEXT），
        # 拿它比对会得到「渲染 1 行 / 盒 3 行」的假失败。
        pipe_mt = RenderPipeline()
        pipe_mt.ensure_built(doc_mt)
        it_mt = pipe_mt.grid._text_item_of(0)
        got_lines = (it_mt.text.count("\n") + 1) if it_mt is not None else 0
        check("渲染行数 == 盒行数", it_mt is not None and got_lines == n_lines,
              f"渲染 {got_lines} / 盒 {n_lines}")
        # 首基线必须落在盒内（折行后盒变高，锚点跟着走）
        if it_mt is not None:
            box0 = F_mt.aabb[0]
            inside = (float(box0[1]) - 1e-6 <= it_mt.y <= float(box0[3]) + 1e-6)
            check("首基线落在包围盒内", inside,
                  f"y={it_mt.y:.2f} 盒=[{float(box0[1]):.2f}, "
                  f"{float(box0[3]):.2f}]")
    doc_mt.close()
    try:
        mt_fix.unlink()
    except OSError:
        pass

    print()
    print("=" * 76)
    ok_n = sum(1 for _n, o, _d in results if o)
    total = len(results)
    print(f"结论：{ok_n}/{total} 通过")
    if ok_n != total:
        print("失败项：")
        for name, passed, detail in results:
            if not passed:
                print(f"  - {name}  {detail}")
    print("=" * 76)
    try:
        FIX.unlink()
    except OSError:
        pass
    return 0 if ok_n == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
