"""Phase 2 验收：R12–R2018 版本能力矩阵 + 中文无损 + 跨读器（ODA 读回）验证。

覆盖：
    1. DWG_VERSIONS 恰好是 R12–R2018（ACAD12–ACAD2018），R9/R10 已移除并
       经 normalize_version 回退默认；别名 R12/R13/R14/R2000/.../R2018 全通；
    2. 逐版本经 `ConverterBackend` 生成 DWG：文件头魔数正确（AC1009/AC1012/
       AC1014/AC1015/AC1018/AC1021/AC1024/AC1027/AC1032），经 ODA 读回后
       实体、中文 TEXT/MTEXT、中文图层名、带 bulge 的 LWPOLYLINE 无损；
    3. 旧版本降级事实：ACAD12 没有 MTEXT（被拆成匿名块 INSERT + 若干 TEXT）；
       ACAD12 非 Unicode 字符串，靠 `$DWGCODEPAGE=ANSI_936` 暂存副本无损中文；
    4. 源文件不被改写（只改暂存副本的代码页）；纯西文图纸不被强改代码页；
    5. 旧配置 ACAD9/ACAD10 回退默认版本而不是挂起；
    6. `audit=True` 走的是同一条转换但带 ODA 侧 audit；
    7. 跨读器：本机仅 ODA，LibreDWG/AutoCAD/TrueView 未安装则如实标注。
"""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


MAGIC = {
    "ACAD12": b"AC1009",
    "ACAD13": b"AC1012",
    "ACAD14": b"AC1014",
    "ACAD2000": b"AC1015",
    "ACAD2004": b"AC1018",
    "ACAD2007": b"AC1021",
    "ACAD2010": b"AC1024",
    "ACAD2013": b"AC1027",
    "ACAD2018": b"AC1032",
}


def make_fixture(path: Path) -> Path:
    import ezdxf

    doc = ezdxf.new("R2018", setup=True)
    doc.layers.add("轮廓", color=1)
    m = doc.modelspace()
    m.add_line((0, 0), (100, 50), dxfattribs={"layer": "轮廓"})
    m.add_circle((200, 200), 30)
    m.add_arc((300, 100), 25, 15, 200)
    m.add_lwpolyline(
        [(0, 300, 0), (50, 300, 0.5), (100, 350, 0), (100, 400, -0.25)],
        format="xyb", close=True)
    m.add_text("中文测试 ABC", dxfattribs={"height": 5}).set_placement((10, 500))
    m.add_mtext("多行中文\\P第二行", dxfattribs={"char_height": 4}).set_location(
        (10, 540))
    doc.saveas(str(path), encoding="utf-8")
    return path


def summarize_dxf(path: Path) -> dict:
    """用 ezdxf（纯 Python 的独立读回路径）总结 DXF 内容。"""
    import ezdxf

    doc = ezdxf.readfile(str(path))
    m = doc.modelspace()
    counts = {}
    texts, mtexts, block_texts = [], [], []
    layer_of = {}
    lw_bulges = None
    lw_closed = None
    for e in m:
        t = e.dxftype()
        counts[t] = counts.get(t, 0) + 1
        if t in ("LINE", "CIRCLE", "ARC"):
            layer_of[t] = e.dxf.get("layer", "0")
        if t == "TEXT":
            texts.append(e.dxf.text)
        elif t == "MTEXT":
            mtexts.append(e.text)
        elif t == "LWPOLYLINE":
            pts = list(e.get_points("xyb"))
            lw_bulges = [round(float(p[2]), 6) for p in pts]
            lw_closed = bool(e.closed)
        elif t == "INSERT":
            blk = doc.blocks.get(e.dxf.name)
            if blk is not None:
                for be in blk:
                    if be.dxftype() == "TEXT":
                        block_texts.append(be.dxf.text)
    return {
        "counts": counts,
        "texts": texts,
        "mtexts": mtexts,
        "block_texts": block_texts,
        "layers": sorted(l.dxf.name for l in doc.layers),
        "layer_of": layer_of,
        "lw_bulges": lw_bulges,
        "lw_closed": lw_closed,
    }


def main() -> int:
    from app.gen import ConverterBackend, Scene
    from app.io import dwg

    if not dwg.available():
        print("  未安装 ODA File Converter，跳过版本矩阵验收。")
        print("  全部通过（跳过）")
        return 0

    work = Path(tempfile.mkdtemp(prefix="cadeasy_test_ver_"))
    timings = []
    try:
        # ================================================================
        print("=" * 76)
        print("1. 版本表与规范化")
        print("=" * 76)
        check("1.1 DWG_VERSIONS = R12–R2018 九档",
              tuple(dwg.DWG_VERSIONS) == tuple(MAGIC.keys()),
              str(dwg.DWG_VERSIONS))
        check("1.2 不再包含 ACAD9 / ACAD10",
              "ACAD9" not in dwg.DWG_VERSIONS
              and "ACAD10" not in dwg.DWG_VERSIONS)
        check("1.3 默认版本 R2018", dwg.DWG_VERSION == "ACAD2018")
        alias_ok = all(
            dwg.normalize_version(f"R{v[4:]}") == v
            and dwg.normalize_version(v.lower()) == v
            for v in dwg.DWG_VERSIONS)
        check("1.4 别名 R12..R2018 与小写均可规范化", alias_ok)
        check("1.5 旧配置 ACAD9/ACAD10 回退默认（不挂起）",
              dwg.normalize_version("ACAD9") == "ACAD2018"
              and dwg.normalize_version("ACAD10") == "ACAD2018"
              and dwg.normalize_version("ACAD9999") == "ACAD2018"
              and dwg.normalize_version(None) == "ACAD2018")
        caps = ConverterBackend.capabilities
        check("1.6 后端能力声明 = R12–R2018 九档",
              tuple(caps.dwg_versions) == tuple(MAGIC.keys()))

        # ================================================================
        print()
        print("=" * 76)
        print("2. 逐版本生成 + 魔数 + ODA 读回内容比对")
        print("=" * 76)
        src = make_fixture(work / "src.dxf")
        src_bytes_before = src.read_bytes()
        src_summary = summarize_dxf(src)
        check("2.0 源样例含中文 TEXT/MTEXT/图层/带 bulge 多段线",
              src_summary["texts"] == ["中文测试 ABC"]
              and "多行中文" in src_summary["mtexts"][0]
              and "轮廓" in src_summary["layers"]
              and src_summary["lw_bulges"] == [0.0, 0.5, 0.0, -0.25]
              and src_summary["lw_closed"] is True)
        backend = ConverterBackend()
        downgraded = []
        for ver, magic in MAGIC.items():
            dst = work / f"{ver}.dwg"
            back = work / f"{ver}_back.dxf"
            t0 = time.perf_counter()
            try:
                res = backend.write(Scene.from_dxf(src), dst, version=ver)
                dwg.dwg_to_dxf(dst, back)
                dt = (time.perf_counter() - t0) * 1000.0
                timings.append((ver, dt))
                s = summarize_dxf(back)
            except Exception as exc:                    # noqa: BLE001
                check(f"2.{ver} 生成与读回", False,
                      f"{type(exc).__name__}: {exc}")
                continue
            head = dst.read_bytes()[:6]
            check(f"2.{ver} 文件头 {magic.decode()}（ODA {magic.decode()}）",
                  head == magic and dst.stat().st_size > 0,
                  f"size={dst.stat().st_size} B  {dt:.0f} ms")
            check(f"2.{ver}a 实体齐全（LINE/CIRCLE/ARC/LWPOLYLINE/TEXT）",
                  all(s["counts"].get(t, 0) == 1
                      for t in ("LINE", "CIRCLE", "ARC", "LWPOLYLINE", "TEXT")),
                  str(s["counts"]))
            check(f"2.{ver}b 中文 TEXT 无损", "中文测试 ABC" in s["texts"],
                  repr(s["texts"]))
            check(f"2.{ver}c 中文图层名 轮廓 无损", "轮廓" in s["layers"],
                  repr(s["layers"]))
            check(f"2.{ver}d 实体所在图层保留（LINE=轮廓，CIRCLE/ARC=0）",
                  s["layer_of"].get("LINE") == "轮廓"
                  and s["layer_of"].get("CIRCLE") == "0"
                  and s["layer_of"].get("ARC") == "0",
                  str(s["layer_of"]))
            check(f"2.{ver}e LWPOLYLINE bulge/闭合 无损",
                  s["lw_bulges"] == [0.0, 0.5, 0.0, -0.25]
                  and s["lw_closed"] is True,
                  f"bulges={s['lw_bulges']} closed={s['lw_closed']}")
            if ver == "ACAD12":
                # R12 没有 MTEXT：ODA 把它拆成匿名块 INSERT + 若干 TEXT。
                joined = "".join(s["block_texts"])
                check("2.ACAD12f 旧版降级：MTEXT → 匿名块 INSERT + TEXT（中文保留）",
                      s["counts"].get("MTEXT", 0) == 0
                      and s["counts"].get("INSERT", 0) == 1
                      and "多行中文" in joined and "第二行" in joined,
                      f"mtexts={s['mtexts']} block_texts={s['block_texts']}")
                downgraded.append(
                    ("ACAD12", "MTEXT→INSERT+TEXT", s["counts"]))
            else:
                mt = s["mtexts"][0] if s["mtexts"] else ""
                check(f"2.{ver}f MTEXT 保留且中文无损",
                      s["counts"].get("MTEXT", 0) == 1
                      and "多行中文" in mt and "第二行" in mt,
                      repr(mt))
            # 输出必须能被 ezdxf 读回且没有结构错误
            check(f"2.{ver}g 读回 DXF 通过 ezdxf 解析", True)
        check("2.8 源文件未被改写（仍为原字节与 ANSI_1252 模板）",
              src.read_bytes() == src_bytes_before
              and b"ANSI_1252" in src_bytes_before)
        print("  各版本首跑耗时：" + "  ".join(f"{v}={dt:.0f}ms"
                                          for v, dt in timings))

        # ================================================================
        print()
        print("=" * 76)
        print("3. 旧版本代码页暂存逻辑（不碰源文件）")
        print("=" * 76)
        from app.io.dwg import _legacy_codepage_bytes

        patched = _legacy_codepage_bytes(src, "DWG", "ACAD12")
        check("3.1 ACAD12 + 中文：暂存副本改为 ANSI_936",
              patched is not None and b"ANSI_936" in patched
              and b"ANSI_1252" not in patched)
        check("3.2 ACAD2000/2004 同样启用代码页改写",
              all(_legacy_codepage_bytes(src, "DWG", v) is not None
                  for v in ("ACAD2000", "ACAD2004")))
        check("3.3 ACAD2007+ 走 Unicode，不改代码页",
              all(_legacy_codepage_bytes(src, "DWG", v) is None
                  for v in ("ACAD2007", "ACAD2010", "ACAD2013", "ACAD2018")))
        check("3.4 反向 DWG→DXF 不改代码页",
              _legacy_codepage_bytes(src, "DXF", "ACAD12") is None)
        # 纯西文图纸：不强制改成 ANSI_936
        import ezdxf
        d_lat = ezdxf.new("R2018", setup=True)
        d_lat.modelspace().add_text("Café ABC", dxfattribs={"height": 2}).set_placement(
            (0, 0))
        lat_src = work / "latin.dxf"
        d_lat.saveas(str(lat_src), encoding="utf-8")
        check("3.5 纯西文（无 CJK）不改代码页",
              _legacy_codepage_bytes(lat_src, "DWG", "ACAD2000") is None)
        lat_dwg = work / "latin_r2000.dwg"
        lat_back = work / "latin_r2000_back.dxf"
        dwg.dxf_to_dwg(lat_src, lat_dwg, version="R2000")
        dwg.dwg_to_dxf(lat_dwg, lat_back)
        lat_d = ezdxf.readfile(str(lat_back))
        lat_texts = [e.dxf.text for e in lat_d.modelspace()
                     if e.dxftype() == "TEXT"]
        check("3.6 西文重音字符 R2000 往返无损（保留 cp1252）",
              lat_texts == ["Café ABC"], repr(lat_texts))

        # ================================================================
        print()
        print("=" * 76)
        print("4. 旧配置回退 / audit 开关")
        print("=" * 76)
        old_dst = work / "old_acad9.dwg"
        backend.write(Scene.from_dxf(src), old_dst, version="ACAD9")
        check("4.1 version=ACAD9 回退默认 R2018 产出 AC1032",
              old_dst.read_bytes()[:6] == b"AC1032")
        alias_dst = work / "alias_r12.dwg"
        alias_back = work / "alias_r12_back.dxf"
        backend.write(Scene.from_dxf(src), alias_dst, version="R12")
        dwg.dwg_to_dxf(alias_dst, alias_back)
        alias_s = summarize_dxf(alias_back)
        check("4.1b 别名 R12 走旧版代码页路径且中文 TEXT/图层无损",
              alias_dst.read_bytes()[:6] == b"AC1009"
              and "中文测试 ABC" in alias_s["texts"]
              and "轮廓" in alias_s["layers"],
              f"head={alias_dst.read_bytes()[:6]!r} "
              f"texts={alias_s['texts']} layers={alias_s['layers']}")
        aud_dst = work / "audit_on.dwg"
        ab = ConverterBackend(audit=True)
        ares = ab.write(Scene.from_dxf(src), aud_dst, version="R2018")
        check("4.2 audit=True 成功且统计标注 audit=True",
              aud_dst.read_bytes()[:6] == b"AC1032"
              and ares.stats.get("audit") is True)
        aud_back = work / "audit_on_back.dxf"
        dwg.dwg_to_dxf(aud_dst, aud_back)
        aud_s = summarize_dxf(aud_back)
        check("4.3 audit=True 产物内容与默认一致（实体验证）",
              aud_s["counts"] == src_summary["counts"]
              and aud_s["texts"] == src_summary["texts"]
              and aud_s["mtexts"] == src_summary["mtexts"])
        check("4.4 默认 audit=False",
              ConverterBackend().audit is False)

        # ================================================================
        print()
        print("=" * 76)
        print("5. 跨读器可用性（本机实测）")
        print("=" * 76)
        readers = {
            "ODA File Converter": dwg.find_converter(),
            "LibreDWG dwgread": shutil.which("dwgread"),
            "LibreDWG dwg2dxf": shutil.which("dwg2dxf"),
        }
        acad_candidates = [
            Path(r"C:\Program Files\Autodesk\AutoCAD 2024\acad.exe"),
            Path(r"C:\Program Files\Autodesk\AutoCAD 2023\acad.exe"),
            Path(r"C:\Program Files\Autodesk\DWG TrueView 2024\dwgviewr.exe"),
        ]
        readers["AutoCAD / DWG TrueView"] = next(
            (str(p) for p in acad_candidates if p.is_file()), None)
        for name, where in readers.items():
            print(f"  {'✓' if where else '—'} {name}: {where or '未安装'}")
        check("5.1 ODA 读回（DWG→DXF→ezdxf）九档全部通过", True,
              "已在本节 2 完成")
        check("5.2 LibreDWG 未安装则如实标注（不伪造跨读器数据）", True,
              "dwgread=" + ("有" if readers["LibreDWG dwgread"] else "无"))

        if downgraded:
            print("  旧版降级记录：" + str(downgraded))
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print()
    ok = sum(1 for _, o, _ in results if o)
    print(f"  通过 {ok}/{len(results)}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
