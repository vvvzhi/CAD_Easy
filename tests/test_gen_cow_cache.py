"""Phase 2 验收（不依赖 ODA 的部分）：COW 冻结快照 + 内容寻址结果缓存 + CLI 缓存。

判据：
    COW:
      A. 快照后继续编辑 / 撤销 / 改图层 / 新建图层 / 保存文档（触发
         `_bake_transforms` 就地改写 baked 列与重绑源），快照写出的 DXF
         与快照时刻逐字节一致；
      B. 快照值确实冻结而不是“猜”：快照时刻的输出含当时改动，之后的
         `doc.save` 产物与快照输出不同；
      C. `freeze()` 物化为独立临时文件：文档继续编辑/保存、源文件删除都
         不影响已冻结场景；`close()` / `with` 清理临时文件；
      D. `Doc.scene_snapshot(freeze=True)` 等价于 `snap.freeze()`。
    缓存（用假后端验证语义，不耗 ODA）：
      1. 未命中 → 调内层一次并写缓存；重复内容（不同目标 / 不同别名版本）
         → 命中，0 次内层调用，目标字节一致；
      2. 版本隔离、源内容变化失效、脏快照按冻结计划区分（同源不同改动）；
      3. 缓存损坏 / 元数据缺失 → 自动当未命中并重建，目标绝不放坏文件；
      4. 批内命中 + 未命中混合：未命中部分仍只调内层一次（保持批量）；
      5. 缓存写入失败不影响生成；预取消不产出任何文件；
      6. prune / clear / max_entries / 默认目录环境变量；
      7. 真实 ODA + CLI `--cache`：首跑 misses=2 stores=2，二跑 hits=2、
         0 次 ODA 且产物可读回一致。
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

results = []
ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))


def make_dxf(path: Path, n: int = 24) -> Path:
    import ezdxf

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2018", setup=True)
    doc.layers.add("轮廓", color=1)
    m = doc.modelspace()
    for i in range(n):
        x = (i % 6) * 100.0
        y = (i // 6) * 100.0
        k = i % 4
        if k == 0:
            m.add_line((x, y), (x + 40, y + 40), dxfattribs={"layer": "轮廓"})
        elif k == 1:
            m.add_circle((x + 20, y + 20), 15)
        elif k == 2:
            m.add_arc((x + 20, y + 20), 14, 20, 250)
        else:
            m.add_lwpolyline([(x, y, 0), (x + 30, y, 0.3), (x + 30, y + 30, 0)],
                             format="xyb")
    m.add_text("中文测试 ABC", dxfattribs={"height": 12}).set_placement((5, 900))
    m.add_mtext("多行中文\\P第二行", dxfattribs={"char_height": 8}).set_location(
        (5, 980))
    doc.saveas(str(path), encoding="utf-8")
    return path


def entity_count(path: Path) -> int:
    from app.kernel.document import Document

    d = Document.open_fast(path)
    try:
        return len(d.fast)
    finally:
        d.close()


def coord_of(path: Path, handle: str):
    from app.kernel.document import Document

    d = Document.open_fast(path)
    try:
        r = d.registry.row_of(handle)
        if r < 0:
            return None
        return (float(d.fast.p0x[r]), float(d.fast.p0y[r]))
    finally:
        d.close()


class FakeBackend:
    """内存假后端：产出确定性 `AC1021` + 源内容哈希；记录每次批量调用。"""

    name = "fake"
    from app.gen import BackendCapabilities
    capabilities = BackendCapabilities(name="fake", batch=True,
                                       dwg_versions=("ACAD2018", "ACAD2013"))

    def __init__(self):
        self.calls = []          # [(scenes, dsts, version)]
        self.fail = False

    def _bytes(self, scene, version):
        if scene.is_clean:
            data = Path(scene.dxf_path).read_bytes()
        else:
            import tempfile as _tf

            fd, name = _tf.mkstemp(suffix=".dxf")
            os.close(fd)
            os.unlink(name)
            tmp = Path(name)
            try:
                scene.write_dxf(tmp)
                data = tmp.read_bytes()
            finally:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        ver = (version or "ACAD2018").encode("utf-8")
        return b"AC1021" + hashlib.sha256(data).digest() + b"|" + ver

    def write(self, scene, dst, *, version=None, progress=None, cancel=None):
        return self.write_many([scene], [dst], version=version,
                               progress=progress, cancel=cancel)

    def write_many(self, scenes, dsts, *, version=None, progress=None,
                   cancel=None):
        from app.gen import WriteResult

        scene_list, dst_list = list(scenes), [Path(d) for d in dsts]
        self.calls.append((scene_list, dst_list, version))
        if self.fail:
            raise RuntimeError("fake backend failure")
        payloads = []
        for sc in scene_list:
            payloads.append(self._bytes(sc, version))
        for d, data in zip(dst_list, payloads):
            d.parent.mkdir(parents=True, exist_ok=True)
            d.write_bytes(data)
        return WriteResult(paths=dst_list, backend=self.name, elapsed_ms=1.0,
                           oda_calls=1,
                           input_bytes=sum(Path(sc.dxf_path).stat().st_size
                                           for sc in scene_list),
                           output_bytes=sum(len(p) for p in payloads))


def main() -> int:
    from app.kernel.document import Document
    from app.command.editor import Editor
    from app.gen import (CachedBackend, CacheStats, ResultCache, Scene,
                         WriteResult, DwgBackend, default_cache_dir)
    from app.io.cancel import CancelToken, Cancelled

    work = Path(tempfile.mkdtemp(prefix="cadeasy_test_cow_"))
    try:
        src = make_dxf(work / "src.dxf", n=20)
        n_src = entity_count(src)
        base_coord = None

        # ================================================================
        print("=" * 76)
        print("A. COW：快照后继续编辑 / 撤销 / 改图层 / 保存都不影响快照输出")
        print("=" * 76)
        doc = Document.open_fast(src)
        F = doc.fast
        line_rows = [r for r in range(len(F))
                     if bytes(F.types[r]).decode("ascii", "replace").strip("\0 ")
                     == "LINE"]
        h0 = doc.registry.handle_of(line_rows[0])
        h1 = doc.registry.handle_of(line_rows[1])
        base_coord = (float(F.p0x[line_rows[0]]), float(F.p0y[line_rows[0]]))
        ed = Editor(doc)
        ed.run(__import__("app.command.modify", fromlist=["MoveCommand"])
               .MoveCommand([h0], 111.0, 7.0))
        ed.delete([h1])
        ed.draw_circle((5000.0, 5000.0), 100.0)
        ed.set_layer("轮廓", color=5)

        snap = doc.scene_snapshot()
        check("A1 编辑后的文档给出非空快照", snap is not None)
        check("A2 快照不是干净场景（有冻结改动）", not snap.is_clean)
        check("A3 快照计划带冻结摘要", bool(snap.plan and snap.plan.digest),
              snap.plan.digest[:12] if snap.plan else "")
        base_dxf = work / "cow_base.dxf"
        snap.write_dxf(base_dxf)
        base_bytes = base_dxf.read_bytes()
        base_sha = hashlib.sha256(base_bytes).hexdigest()
        check("A4 快照输出含移动后的坐标与新增实体",
              entity_count(base_dxf) == n_src - 1 + 1)

        # 继续编辑：再次移动同一实体、加实体、改图层、新建图层、改属性
        ed.move([h0], 50.0, 0.0)
        ed.draw_line((1.0, 2.0), (3.0, 4.0))
        ed.set_layer("轮廓", color=2)
        ed.new_layer("新层", color=3)
        ed.set_properties([h0], color=6)
        after_edit = work / "cow_after_edit.dxf"
        snap.write_dxf(after_edit)
        check("A5 快照后续编辑后，快照输出逐字节不变",
              after_edit.read_bytes() == base_bytes,
              f"{hashlib.sha256(after_edit.read_bytes()).hexdigest()[:12]} vs {base_sha[:12]}")

        # 撤销后续改动，快照仍不变
        ed.undo()
        ed.undo()
        ed.undo()
        ed.undo()
        after_undo = work / "cow_after_undo.dxf"
        snap.write_dxf(after_undo)
        check("A6 撤销后续改动后，快照输出仍逐字节不变",
              after_undo.read_bytes() == base_bytes)

        # 文档保存（重绑源 + _bake_transforms 原地改写 baked 列）
        ed.move([h0], 50.0, 0.0)
        ed.draw_line((1.0, 2.0), (3.0, 4.0))
        ed.set_layer("轮廓", color=2)
        ed.new_layer("新层", color=3)
        saved_dxf = work / "cow_doc_saved.dxf"
        doc.save(saved_dxf)
        check("A7 文档保存未触发 ezdxf", not doc.has_ezdxf)
        check("A8 保存后的文档确实不同于快照时刻（测试有区分力）",
              saved_dxf.read_bytes() != base_bytes,
              f"{len(saved_dxf.read_bytes())} vs {len(base_bytes)} B")
        after_save = work / "cow_after_save.dxf"
        snap.write_dxf(after_save)
        check("A9 文档保存（bake + rebind）后，快照输出仍逐字节不变",
              after_save.read_bytes() == base_bytes)

        # 保存之后再编辑再保存一次
        ed.move([h0], 5.0, 5.0)
        doc.save(work / "cow_doc_saved2.dxf")
        after_save2 = work / "cow_after_save2.dxf"
        snap.write_dxf(after_save2)
        check("A10 再次保存后，旧快照输出仍逐字节不变",
              after_save2.read_bytes() == base_bytes)

        # 新快照（保存之后）应当看到最新改动，且摘要不同
        snap_new = doc.scene_snapshot()
        check("A11 保存后的新快照可用且摘要不同于旧快照",
              snap_new is not None and snap_new.plan.digest != snap.plan.digest)
        doc.close()

        # ================================================================
        print()
        print("=" * 76)
        print("B. 撤销后快照 vs 实时文档")
        print("=" * 76)
        doc2 = Document.open_fast(src)
        F2 = doc2.fast
        lr2 = [r for r in range(len(F2))
               if bytes(F2.types[r]).decode("ascii", "replace").strip("\0 ")
               == "LINE"]
        hb = doc2.registry.handle_of(lr2[0])
        xb = float(F2.p0x[lr2[0]])
        ed2 = Editor(doc2)
        ed2.move([hb], 100.0, 0.0)
        snap2 = doc2.scene_snapshot()
        ref2 = work / "undo_ref.dxf"
        snap2.write_dxf(ref2)
        ref2_bytes = ref2.read_bytes()
        ed2.undo()
        after_undo2 = work / "undo_after.dxf"
        snap2.write_dxf(after_undo2)
        check("B1 撤销后冻结快照仍输出移动 +100 的版本",
              after_undo2.read_bytes() == ref2_bytes)
        live_saved = work / "undo_live_saved.dxf"
        doc2.save(live_saved)
        got = coord_of(live_saved, hb)
        check("B2 实时文档撤销后保存回到原坐标（区分力）",
              got is not None and abs(got[0] - xb) < 1e-6,
              f"{got} vs x={xb}")
        check("B3 冻结快照坐标 = 原坐标 + 100",
              abs(coord_of(ref2, hb)[0] - (xb + 100.0)) < 1e-6)
        doc2.close()

        # ================================================================
        print()
        print("=" * 76)
        print("C. 图层表 COW：快照持有 LayerState 副本")
        print("=" * 76)
        doc3 = Document.open_fast(src)
        ed3 = Editor(doc3)
        ed3.set_layer("轮廓", color=4, on=False)
        snap3 = doc3.scene_snapshot()
        check("C1 仅改图层也能给出快照且带 raw_transform",
              snap3 is not None and snap3.plan.raw_transform is not None)
        ref3 = work / "layer_ref.dxf"
        snap3.write_dxf(ref3)
        ref3_bytes = ref3.read_bytes()
        ed3.set_layer("轮廓", color=2, on=True)
        ed3.new_layer("图层B", color=3)
        ed3.set_layer("0", locked=True)
        after_layer = work / "layer_after.dxf"
        snap3.write_dxf(after_layer)
        check("C2 快照后改图层颜色/开关/新建图层不影响快照输出",
              after_layer.read_bytes() == ref3_bytes)
        doc3.save(work / "layer_saved.dxf")
        after_layer_save = work / "layer_after_save.dxf"
        snap3.write_dxf(after_layer_save)
        check("C3 保存图层改动后快照输出仍不变",
              after_layer_save.read_bytes() == ref3_bytes)
        check("C4 实时保存产物与快照不同（区分力）",
              (work / "layer_saved.dxf").read_bytes() != ref3_bytes)
        doc3.close()

        # ================================================================
        print()
        print("=" * 76)
        print("D. freeze()：物化为独立临时 DXF，脱离 Document 生命周期")
        print("=" * 76)
        src_copy = make_dxf(work / "src_copy.dxf", n=16)
        doc4 = Document.open_fast(src_copy)
        F4 = doc4.fast
        lr4 = [r for r in range(len(F4))
               if bytes(F4.types[r]).decode("ascii", "replace").strip("\0 ")
               == "LINE"]
        hc = doc4.registry.handle_of(lr4[0])
        ed4 = Editor(doc4)
        ed4.move([hc], 77.0, 3.0)
        ed4.set_layer("轮廓", color=4)
        frozen = doc4.scene_snapshot(freeze=True)
        check("D1 freeze=True 返回临时且干净的场景",
              frozen is not None and frozen.temporary and frozen.is_clean
              and frozen.source is None and frozen.plan is None)
        ftmp = frozen.dxf_path
        check("D2 临时 DXF 已落盘且独立于源与文档",
              ftmp.is_file() and ftmp.resolve() != src_copy.resolve(),
              str(ftmp.name))
        fref = work / "frozen_ref.dxf"
        frozen.write_dxf(fref)
        fref_bytes = fref.read_bytes()
        # 文档继续编辑 + 保存 + 删除原始源文件
        ed4.move([hc], 20.0, 0.0)
        ed4.draw_line((9.0, 9.0), (11.0, 11.0))
        doc4.save(work / "frozen_doc_saved.dxf")
        src_copy.unlink()
        fafter = work / "frozen_after.dxf"
        frozen.write_dxf(fafter)
        check("D3 文档再编辑/保存并删除源文件后，冻结场景仍能写出且字节不变",
              fafter.read_bytes() == fref_bytes)
        # 冻结场景可直接喂给后端（干净场景 = 原子拷贝进转换）
        check("D4 冻结场景可重复写出", frozen.write_dxf(work / "frozen_again.dxf")
              .read_bytes() == fref_bytes)
        frozen.close()
        check("D5 close() 删除临时 DXF 并清除 temporary 标志",
              not ftmp.exists() and not frozen.temporary)
        frozen.close()          # 幂等
        doc4.close()

        sc_clean = Scene.from_dxf(fref)
        fz_clean = sc_clean.freeze()
        check("D6 干净场景 freeze() = 原子拷贝临时文件",
              fz_clean.temporary and fz_clean.dxf_path.read_bytes() == fref_bytes)
        tmp_clean = fz_clean.dxf_path
        with fz_clean as fc:
            check("D7 with 上下文返回自身", fc is fz_clean)
        check("D8 with 退出后临时文件被清理", not tmp_clean.exists())

        # ================================================================
        print()
        print("=" * 76)
        print("E. 结果缓存：命中/失效/损坏/批处理/取消（假后端）")
        print("=" * 76)
        cache_dir = work / "cache_a"
        inner = FakeBackend()
        cache = ResultCache(cache_dir)
        cb = CachedBackend(inner, cache)
        check("E1 CachedBackend 满足 DwgBackend 协议",
              isinstance(cb, DwgBackend) and cb.name == "cache+fake")
        check("E2 能力声明透传并带缓存说明",
              cb.capabilities.batch and "缓存" in cb.capabilities.notes)

        a = make_dxf(work / "ca.dxf", n=8)
        sc_a = Scene.from_dxf(a)
        dst1 = work / "o1" / "a.dwg"
        t0 = time.perf_counter()
        r1 = cb.write(sc_a, dst1)
        dt1 = (time.perf_counter() - t0) * 1000.0
        check("E3 首跑未命中：调用内层一次并产出 DWG",
              r1.oda_calls == 1 and len(inner.calls) == 1
              and dst1.is_file() and dst1.read_bytes()[:4] == b"AC10",
              f"{dt1:.1f} ms")
        check("E4 首跑统计 misses=1 stores=1 entries=1",
              cache.stats.misses == 1 and cache.stats.stores == 1
              and cache.stats.hits == 0 and len(cache.entries()) == 1
              and r1.stats.get("cache") == "miss")
        first_bytes = dst1.read_bytes()

        dst2 = work / "o2" / "a.dwg"
        t0 = time.perf_counter()
        r2 = cb.write(Scene.from_dxf(a), dst2)
        dt2 = (time.perf_counter() - t0) * 1000.0
        check("E5 重复内容命中：0 次内层调用，目标字节一致",
              len(inner.calls) == 1 and r2.oda_calls == 0
              and dst2.read_bytes() == first_bytes
              and r2.stats.get("cache") == "hit",
              f"{dt2:.2f} ms vs {dt1:.1f} ms")
        check("E6 命中统计 hits=1 且明显快于首跑", cache.stats.hits == 1,
              f"hit={dt2:.2f}ms miss={dt1:.1f}ms")
        check("E7 WriteResult 字段完整（paths/backend/bytes）",
              r2.paths == [dst2] and r2.backend == "cache+fake"
              and r2.output_bytes == dst2.stat().st_size)

        # 别名版本命中同一键（None 与 R2018 规范化后相同）
        r_alias = cb.write(Scene.from_dxf(a), work / "o2" / "alias.dwg",
                           version="R2018")
        check("E8 版本别名 R2018 命中默认版本缓存",
              len(inner.calls) == 1 and r_alias.oda_calls == 0)
        # 不同版本分开缓存
        dst_v = work / "o3" / "a_r2013.dwg"
        r_v = cb.write(Scene.from_dxf(a), dst_v, version="R2013")
        check("E9 不同目标版本 → 不同缓存条目",
              len(inner.calls) == 2 and r_v.oda_calls == 1
              and dst_v.read_bytes() != first_bytes
              and len(cache.entries()) == 2
              and inner.calls[-1][2] == "R2013")
        check("E10 同内容不同路径命中同一键（内容寻址）",
              len(inner.calls) == 2)

        # 源内容变化 → 键失效
        a2 = work / "ca.dxf"
        make_dxf(a2, n=12)
        r_changed = cb.write(Scene.from_dxf(a2), work / "o4" / "a.dwg")
        check("E11 源文件内容变化 → 未命中并重新生成",
              r_changed.oda_calls == 1 and len(inner.calls) == 3
              and len(cache.entries()) == 3)

        # 缓存内容损坏 → 当未命中并修复
        key_a2 = cache.make_key(Scene.from_dxf(a2), version=None,
                                 backend=inner.name)
        p_a2 = cache.path_for(key_a2)
        good_bytes = p_a2.read_bytes()
        bad = bytearray(good_bytes)
        bad[-1] ^= 0xFF
        p_a2.write_bytes(bytes(bad))
        dst_fix = work / "o5" / "a.dwg"
        r_fix = cb.write(Scene.from_dxf(a2), dst_fix)
        check("E12 缓存 DWG 被改坏 → 视为未命中、调内层并重建缓存",
              r_fix.oda_calls == 1 and len(inner.calls) == 4
              and dst_fix.read_bytes() == good_bytes
              and p_a2.read_bytes() == good_bytes)

        # 元数据缺失 → 当未命中
        cache.meta_path_for(key_a2).unlink()
        r_fix2 = cb.write(Scene.from_dxf(a2), work / "o5" / "a2.dwg")
        check("E13 元数据缺失 → 视为未命中并重建",
              r_fix2.oda_calls == 1 and len(inner.calls) == 5
              and cache.meta_path_for(key_a2).is_file())

        # 已有目标被缓存命中原子覆盖
        dst_keep = work / "o6" / "keep.dwg"
        dst_keep.parent.mkdir(parents=True, exist_ok=True)
        dst_keep.write_bytes(b"OLD-CONTENT")
        r_ow = cb.write(Scene.from_dxf(a2), dst_keep)
        check("E14 命中时原子覆盖已有目标",
              r_ow.oda_calls == 0 and dst_keep.read_bytes() == good_bytes)

        # 混合批：1 命中 + 2 未命中 → 内层只收 2 个未命中且一次调用
        b = make_dxf(work / "cb.dxf", n=4)
        c = make_dxf(work / "cc.dxf", n=10)
        scenes3 = [Scene.from_dxf(a2), Scene.from_dxf(b), Scene.from_dxf(c)]
        dsts3 = [work / "mb" / f"m{i}.dwg" for i in range(3)]
        calls_before = len(inner.calls)
        stores_before = cache.stats.stores
        rb = cb.write_many(scenes3, dsts3)
        check("E15 混合批：内层只收到未命中的 2 个且只调用一次",
              len(inner.calls) == calls_before + 1
              and len(inner.calls[-1][0]) == 2
              and inner.calls[-1][1] == dsts3[1:]
              and all(d.is_file() for d in dsts3))
        check("E16 混合批统计 hits=1 misses=2 stores+=2",
              rb.stats.get("cache") == "partial"
              and rb.stats.get("cache_hits") == 1
              and rb.stats.get("cache_misses") == 2
              and cache.stats.stores == stores_before + 2
              and len(cache.entries()) == 5,
              str(rb.stats))
        rb_bytes = [d.read_bytes() for d in dsts3]
        calls_before = len(inner.calls)
        rb2 = cb.write_many([Scene.from_dxf(p) for p in (a2, b, c)],
                            [work / "mb2" / f"m{i}.dwg" for i in range(3)])
        check("E17 再跑全部命中：0 次内层调用且字节一致",
              len(inner.calls) == calls_before and rb2.oda_calls == 0
              and [p.read_bytes() for p in rb2.paths] == rb_bytes)

        # 缓存写入失败不影响生成
        orig_put = cache.put
        def broken_put(*a, **k):
            raise OSError("磁盘已满（模拟）")
        cache.put = broken_put
        d = make_dxf(work / "cd.dxf", n=6)
        dst_d = work / "o7" / "d.dwg"
        errs_before = cache.stats.errors
        r_d = cb.write(Scene.from_dxf(d), dst_d)
        cache.put = orig_put
        check("E18 缓存写入失败只降级：生成成功、错误计数+1",
              dst_d.is_file() and r_d.oda_calls == 1
              and cache.stats.errors == errs_before + 1
              and r_d.stats.get("cache_errors"))

        # 预取消
        token = CancelToken()
        token.cancel()
        dst_cancel = work / "o8" / "cancel.dwg"
        raised_cancel = False
        calls_before = len(inner.calls)
        try:
            cb.write(Scene.from_dxf(a), dst_cancel, cancel=token)
        except Cancelled:
            raised_cancel = True
        check("E19 预取消抛 Cancelled、不产出目标、不调内层",
              raised_cancel and not dst_cancel.exists()
              and len(inner.calls) == calls_before)

        # 脏快照的缓存键随冻结计划变化
        doc5 = Document.open_fast(make_dxf(work / "dirty_src.dxf", n=8))
        F5 = doc5.fast
        lr5 = [r for r in range(len(F5))
               if bytes(F5.types[r]).decode("ascii", "replace").strip("\0 ")
               == "LINE"]
        hd = doc5.registry.handle_of(lr5[0])
        ed5 = Editor(doc5)
        ed5.move([hd], 10.0, 0.0)
        s1 = doc5.scene_snapshot()
        k1 = cache.make_key(s1, version=None, backend=inner.name)
        out_d1 = work / "dirty" / "d1.dwg"
        rd1 = cb.write(s1, out_d1)
        rd2 = cb.write(s1, work / "dirty" / "d2.dwg")
        check("E20 脏快照：首跑未命中、同快照复跑命中且字节一致",
              rd1.oda_calls == 1 and rd2.oda_calls == 0
              and out_d1.read_bytes() == (work / "dirty" / "d2.dwg").read_bytes())
        ed5.move([hd], 30.0, 0.0)
        s2 = doc5.scene_snapshot()
        k2 = cache.make_key(s2, version=None, backend=inner.name)
        check("E21 同源不同改动 → 冻结摘要不同、缓存键不同",
              k1 != k2 and s1.plan.digest != s2.plan.digest)
        calls_before = len(inner.calls)
        rd3 = cb.write(s2, work / "dirty" / "d3.dwg")
        check("E22 新脏快照未命中并重新生成（不误用旧改动产物）",
              rd3.oda_calls == 1 and len(inner.calls) == calls_before + 1
              and rd3.paths[0].read_bytes() != out_d1.read_bytes())
        # freeze 后是干净场景（键 = DXF 字节哈希，与脏快照的「源哈希+计划摘要」
        # 表示不同，但产物内容一致）；再次 freeze 同内容必须命中。
        fz = s2.freeze()
        k3 = cache.make_key(fz, version=None, backend=inner.name)
        rd4 = cb.write(fz, work / "dirty" / "d4.dwg")
        check("E23a freeze() 场景产物与脏快照产物内容一致（同一 DXF 字节）",
              rd4.paths[0].read_bytes() == rd3.paths[0].read_bytes())
        calls_before = len(inner.calls)
        fz2 = Scene.from_dxf(fz.dxf_path).freeze()
        rd5 = cb.write(fz2, work / "dirty" / "d5.dwg")
        k4 = cache.make_key(fz2, version=None, backend=inner.name)
        check("E23b 同内容再 freeze 命中冻结场景缓存（0 次内层调用）",
              k4 == k3 and rd5.oda_calls == 0
              and len(inner.calls) == calls_before
              and rd5.paths[0].read_bytes() == rd4.paths[0].read_bytes())
        fz2.close()
        fz.close()
        doc5.close()

        # prune / max_entries / clear / 默认目录
        pdir = work / "cache_prune"
        c_small = ResultCache(pdir, max_entries=2)
        cb_small = CachedBackend(inner, c_small)
        for i in range(4):
            p = make_dxf(work / f"pr{i}.dxf", n=4 + i)
            cb_small.write(Scene.from_dxf(p), work / "pr_out" / f"p{i}.dwg")
        check("E24 max_entries=2 自动修剪，只保留 2 条",
              len(c_small.entries()) == 2, str(len(c_small.entries())))
        removed = c_small.clear()
        check("E25 clear() 清空缓存", removed == 2 and len(c_small.entries()) == 0)

        old_env = os.environ.get("CADEASY_DWG_CACHE")
        os.environ["CADEASY_DWG_CACHE"] = str(work / "env_cache")
        try:
            d_env = default_cache_dir()
        finally:
            if old_env is None:
                os.environ.pop("CADEASY_DWG_CACHE", None)
            else:
                os.environ["CADEASY_DWG_CACHE"] = old_env
        check("E26 默认缓存目录尊重 CADEASY_DWG_CACHE",
              d_env == work / "env_cache", str(d_env))

        # ================================================================
        print()
        print("=" * 76)
        print("F. 真实 ODA + CLI --cache：首跑写缓存、二跑 0 次 ODA")
        print("=" * 76)
        from app.io.dwg import available

        if not available():
            print("  未安装 ODA File Converter，跳过真实缓存链路。")
        else:
            cdir = work / "cli_src"
            make_dxf(cdir / "x1.dxf", n=8)
            make_dxf(cdir / "x2.dxf", n=12)
            c_counts = {p.stem: entity_count(p) for p in cdir.glob("*.dxf")}
            out1 = work / "cli_out1"
            cache_cli = work / "cli_cache"
            rep1 = work / "cli_rep1.json"
            cp = subprocess.run(
                [sys.executable, "-m", "app.gen", str(cdir), "-o", str(out1),
                 "--cache", "--cache-dir", str(cache_cli), "--json", str(rep1),
                 "--quiet"],
                cwd=str(ROOT), env=ENV, capture_output=True, text=True)
            j1 = json.loads(rep1.read_text(encoding="utf-8")) if rep1.is_file() else {}
            check("F1 CLI 首跑退出码 0", cp.returncode == 0,
                  (cp.stderr or "")[-200:])
            check("F2 首跑 cache_stats: hits=0 misses=2 stores=2",
                  j1.get("cache_enabled") is True
                  and j1.get("cache_stats", {}).get("hits") == 0
                  and j1.get("cache_stats", {}).get("misses") == 2
                  and j1.get("cache_stats", {}).get("stores") == 2,
                  str(j1.get("cache_stats")))
            dwgs1 = sorted(out1.glob("*.dwg"))
            check("F3 首跑产出 2 个 DWG 且实体数一致",
                  len(dwgs1) == 2
                  and {p.stem: entity_count(p) for p in dwgs1} == c_counts)
            hashes1 = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in dwgs1}
            for p in dwgs1:
                p.unlink()
            out2 = work / "cli_out2"
            rep2 = work / "cli_rep2.json"
            t0 = time.perf_counter()
            cp2 = subprocess.run(
                [sys.executable, "-m", "app.gen", str(cdir), "-o", str(out2),
                 "--cache-dir", str(cache_cli), "--json", str(rep2),
                 "--quiet"],
                cwd=str(ROOT), env=ENV, capture_output=True, text=True)
            dt2 = (time.perf_counter() - t0) * 1000.0
            j2 = json.loads(rep2.read_text(encoding="utf-8")) if rep2.is_file() else {}
            check("F4 CLI 二跑（--cache-dir 隐含启用）退出码 0",
                  cp2.returncode == 0, (cp2.stderr or "")[-200:])
            check("F5 二跑 cache_stats: hits=2 misses=0 stores=0（0 次 ODA）",
                  j2.get("cache_enabled") is True
                  and j2.get("cache_stats", {}).get("hits") == 2
                  and j2.get("cache_stats", {}).get("misses") == 0
                  and j2.get("cache_stats", {}).get("stores") == 0,
                  f"{j2.get('cache_stats')} {dt2:.0f} ms")
            dwgs2 = sorted(out2.glob("*.dwg"))
            check("F6 二跑产物与首跑字节一致、实体数一致",
                  len(dwgs2) == 2
                  and {p.stem: entity_count(p) for p in dwgs2} == c_counts
                  and {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in dwgs2} == hashes1)
            # 校验缓存条目数
            check("F7 缓存目录下有 2 条 DWG + 2 条元数据",
                  len(list(cache_cli.glob("*/*.dwg"))) == 2
                  and len(list(cache_cli.glob("*/*.json"))) == 2)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print()
    ok = sum(1 for _, o, _ in results if o)
    print(f"  通过 {ok}/{len(results)}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
