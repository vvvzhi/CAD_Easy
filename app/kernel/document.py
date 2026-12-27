"""文档：ezdxf Drawing 的封装，提供注册表、空间索引、几何转换入口。

设计要点：
    - 文档是"真相"，任何修改都必须经过命令层
    - registry / spatial 是渲染用的派生结构，可随时重建
    - 几何转换集中在此（`geom_to_path`），渲染层不碰 ezdxf API
    - 几何以世界坐标 + 原生曲线表达，与缩放无关，可永久缓存
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PySide6.QtGui import QPainterPath

from ..kernel.layers import LayerTable
from ..kernel.registry import EntityRecord, GeometryRegistry
from ..kernel.spatial import SpatialIndex
from ..render.builder import GeometryBuilder

#: 注意：**不在模块顶层 import ezdxf**。
#: 实测 `import ezdxf` 需 1252ms，而它只在 `Document.__init__` 与
#: 需要完整语义的路径上用到。放在顶层会让进程启动就被拖慢 1.25s
#: （P10 冷启动 ≤1.5s 因此超标，实测 1.6–1.9s）。
#: 打开文件走 `open_fast()` 时压根不需要 ezdxf，所以必须惰性导入。
def _tick(cancel) -> None:
    """在长操作的阶段边界检查取消（cancel 为 None 时什么都不做）。"""
    if cancel is not None:
        cancel.check()


def _ezdxf():
    """惰性导入 ezdxf 模块（首次调用约 1.25s，之后是模块缓存命中）。"""
    import ezdxf

    return ezdxf


#: 代表坐标的组码（含它们的重复出现）。这些码**绝不能**按组码整体
#: 替换：HATCH/SPLINE 的顶点、DIMENSION 的多个定义点都是重复组码，
#: `{10: x}` 会把它们全部改成同一个值 —— 几何塌成一点，而文件合法。
_POINT_CODES = frozenset(
    {10, 20, 30, 11, 21, 31, 12, 22, 32, 13, 23, 33, 14, 24, 34,
     15, 25, 35, 16, 26, 36, 43, 44})


#: 新建图纸用的最小 ASCII DXF（R2018 风格，仅结构骨架）。
#: 必须有 ENTITIES 段的 ENDSEC：`parse_entities_section` 依赖它定位
#: 实体区间，缺了它 `build_source` 会返回 None → 新建图纸又退回不可编辑。
_BLANK_DXF = (
    b"  0\r\nSECTION\r\n  2\r\nHEADER\r\n"
    b"  9\r\n$ACADVER\r\n  1\r\nAC1032\r\n"
    b"  0\r\nENDSEC\r\n"
    b"  0\r\nSECTION\r\n  2\r\nTABLES\r\n"
    b"  0\r\nTABLE\r\n  2\r\nLAYER\r\n 70\r\n1\r\n"
    b"  0\r\nLAYER\r\n  2\r\n0\r\n 70\r\n0\r\n 62\r\n7\r\n  6\r\nContinuous\r\n"
    b"  0\r\nENDTAB\r\n"
    b"  0\r\nTABLE\r\n  2\r\nBLOCK_RECORD\r\n 70\r\n1\r\n"
    b"  0\r\nBLOCK_RECORD\r\n  2\r\n*Model_Space\r\n 70\r\n0\r\n"
    b"  0\r\nBLOCK_RECORD\r\n  2\r\n*Paper_Space\r\n 70\r\n0\r\n"
    b"  0\r\nENDTAB\r\n"
    b"  0\r\nENDSEC\r\n"
    b"  0\r\nSECTION\r\n  2\r\nBLOCKS\r\n"
    b"  0\r\nBLOCK\r\n  2\r\n*Model_Space\r\n 70\r\n0\r\n"
    b"  0\r\nENDBLK\r\n"
    b"  0\r\nBLOCK\r\n  2\r\n*Paper_Space\r\n 70\r\n0\r\n"
    b"  0\r\nENDBLK\r\n"
    b"  0\r\nENDSEC\r\n"
    b"  0\r\nSECTION\r\n  2\r\nENTITIES\r\n  0\r\nENDSEC\r\n"
    b"  0\r\nSECTION\r\n  2\r\nOBJECTS\r\n  0\r\nENDSEC\r\n"
    b"  0\r\nEOF\r\n"
)


def _is_point_code(code) -> bool:
    """组码是否是坐标（含按序号键 `(code, k)` 的形式）。"""
    if isinstance(code, tuple):
        code = code[0]
    return code in _POINT_CODES


def _patch_from_columns(F, row: int, codes) -> dict:
    """按当前列式数组的值，重建一行的完整组码补丁。

    撤销/重做之后 `_pending_patch` 里缓存的绝对值可能已经过期——保存
    会把这些值写进磁盘，使「相对原文的改动」基准前移。「移动 +10 →
    保存 → 撤销 → 再保存」只重建几何码就够了；但「改文字/颜色 →
    保存 → 撤销」若还只重建几何码，patch 会把组码 1/62 整段丢掉，
    磁盘停留在撤销前的值——界面已回退、文件没回退，最隐蔽的数据错。

    因此这里把**所有能从列式数组还原的组码**都重建一遍（几何 + 文字
    + 颜色/线型/线宽/图层），列值即真相。无法从列还原的码（DIMENSION
    的组码 1 覆盖、块名等）仍沿用 `base`。缺省值转成 `RemoveCode`，
    使撤销到缺省时在磁盘上真正删掉保存时写进去的组码。
    """
    from ..io.fast_write import RemoveCode

    out: dict = {}
    typ = bytes(F.types[row]).decode("ascii", "replace").strip("\0 ")
    derivable: set = set()
    if typ == "LINE":
        out = {10: float(F.p0x[row]), 20: float(F.p0y[row]),
               11: float(F.p1x[row]), 21: float(F.p1y[row])}
        derivable |= {10, 20, 11, 21}
    elif typ in ("CIRCLE", "ARC", "POINT", "TEXT", "MTEXT",
                 "ELLIPSE", "INSERT", "DIMENSION", "HATCH", "SPLINE"):
        out = {10: float(F.p0x[row]), 20: float(F.p0y[row])}
        derivable |= {10, 20}
        if typ in ("CIRCLE", "ARC") and F.radius is not None:
            out[40] = float(F.radius[row]); derivable.add(40)
        if typ == "ARC" and F.a0 is not None:
            out[50] = float(F.a0[row]); out[51] = float(F.a1[row])
            derivable |= {50, 51}
    elif typ in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE") \
            and F.vert_x is not None:
        out = {}
        # 端点池通过 slot 数组间接寻址：`save_dxf` 也用同样的槽位。
        # 早期误用 `off[row]`，当行号与槽位号不同（逻辑删除 / 复合实体
        # 展开）时会写出别的多段线的顶点 —— 撤销后保存损坏数据。
        off = F.vert_off
        slot_arr = F.lwp_slot if typ in ("LWPOLYLINE", "SOLID", "TRACE") \
            else F.poly_slot
        if off is not None and slot_arr is not None:
            s0 = int(slot_arr[row])
            if 0 <= s0 and s0 + 1 < len(off):
                a, b = int(off[s0]), int(off[s0 + 1])
                for k, (x, y) in enumerate(zip(F.vert_x[a:b], F.vert_y[a:b])):
                    out[(10, k)] = float(x); out[(20, k)] = float(y)

    # ---- 公共属性：每个实体都有图层，缺省色/线型/线宽用 RemoveCode ----
    if F.layers is not None:
        layer = bytes(F.layers[row]).decode("utf-8", "replace").strip("\0 ")
        out[8] = layer or "0"; derivable.add(8)
    if F.colors is not None:
        aci = int(F.colors[row])
        out[62] = aci if aci != 256 else RemoveCode(62); derivable.add(62)
    if F.ltypes is not None:
        ltype = bytes(F.ltypes[row]).decode("utf-8", "replace").strip("\0 ")
        out[6] = ltype if ltype and ltype != "BYLAYER" \
            else RemoveCode(6); derivable.add(6)
    if F.lineweights is not None:
        lw = int(F.lineweights[row])
        out[370] = lw if lw >= 0 else RemoveCode(370); derivable.add(370)

    # ---- 文字属性：保存后撤销必须按当前列值写回（含内容） ----
    if typ in ("TEXT", "MTEXT", "ATTRIB"):
        if F.text is not None:
            raw = F.text[row]
            s = (bytes(raw).decode("utf-8", "replace")
                 if isinstance(raw, (bytes, bytearray, np.void)) else str(raw))
            out[1] = s; derivable.add(1)
        if F.t_height is not None:
            h = float(F.t_height[row])
            out[40] = h if h > 0 else RemoveCode(40); derivable.add(40)
        if typ == "TEXT" and F.t_rot is not None:
            rot = float(F.t_rot[row])
            out[50] = rot if rot else RemoveCode(50); derivable.add(50)
        if typ == "TEXT":
            for code, arr in ((72, F.t_halign), (73, F.t_valign)):
                if arr is not None:
                    v = int(arr[row])
                    out[code] = v if v else RemoveCode(code)
                    derivable.add(code)
        elif typ == "MTEXT":
            if F.t_attach is not None:
                a = int(F.t_attach[row])
                out[71] = a if a else RemoveCode(71); derivable.add(71)
            if F.t_width is not None:
                w = float(F.t_width[row])
                out[41] = w if w else RemoveCode(41); derivable.add(41)

    # 保留无法从列还原的码（DIMENSION 覆盖文字、块名等）；坐标码一律
    # 由上面的几何重建负责，base 里的旧坐标绝不能混进来。
    if codes:
        out.update({c: v for c, v in codes.items()
                    if not _is_point_code(c) and c not in derivable})
    return out


class Document:
    """一个 CAD 文档。"""

    def __init__(self) -> None:
        # 惰性创建 ezdxf 文档：`Document.new()` 在 GUI 启动时就会调用，
        # 而 `ezdxf.new()` + `import ezdxf` 合计约 1.1s。
        # 空文档在第一次真正需要语义时（加实体/保存）才建。
        self.doc = None
        self.path: Path | None = None
        self.modified = False

        self.registry = GeometryRegistry()
        self.spatial = SpatialIndex()
        self.layers = LayerTable()
        #: 文字样式表（STYLE）：`fast_styles.StyleTableData`，首次绘制文字
        #: 时用于字体族解析；空文档为空表。
        from ..io.fast_styles import StyleTableData

        self.styles = StyleTableData()
        self.style_of_handle: dict[str, str] = {}

        #: 快速路径的列式实体表（None 表示走 ezdxf 对象）
        self.fast = None

        #: 待重写的实体行号（G2 增量保存）。空集 = 全部干净 = 零拷贝。
        self.dirty_rows: set[int] = set()
        #: 结构性改动（增删实体、改图层表）：源字节布局不再成立，必须完整写出。
        self.structural_change = False
        #: 快速保存失败退回完整路径时的原因（诊断用，单据失败时会写）。
        self.fast_save_fallback = None

        #: 图层表被改过（开关/冻结/颜色/新建/删除/当前图层）。
        #: ═══ 为什么单独一个标记 ═══
        #: 图层在 TABLES 段，不在增量保存的实体字节区间里。早先改图层后
        #: 保存，快速路径照常走完、文件合法、图层却回到原状 —— 第三次
        #: 遇到「UI 改了某个不在增量路径上的东西」。这个标记让
        #: `_layer_transform()` 在写出末尾做一次字节级重写。
        self._layer_dirty = False
        #: 图层改动**影响绘制**（可见性/颜色/线型/线宽/增删），需要清光栅。
        #: 与 `_layer_dirty` 分开：后者是「保存时要重写 TABLES 段」，
        #: 一直留到保存为止；这个是一次性的，`Editor._refresh` 消费后即清。
        #: 混用一个标记会导致「改完图层后，之后的每次空行刷新都去清光栅」。
        self._layer_paint = False
        #: 新建的图层对象（撤销「新建」时要用同一个对象，不能重建）
        self._new_layers: dict = {}
        #: 已删除的图层对象（撤销「删除」时放回）
        self._deleted_layers: dict = {}

        self._revision = 0
        #: **只**在「瓦片网格整体失效」时自增（重建索引/换文档）。
        #: 编辑命令不碰它 —— 编辑走局部瓦片重填，若也让这个值变，
        #: `RenderPipeline.ensure_built` 会在下一帧判定「网格过期」，
        #: 把 200k 图纸整张重建一遍（实测 2.4s），单实体编辑也就没法
        #: 满足 P6（≤30ms）了。实测该缺陷让一帧从 16ms 变成 2781ms。
        self._geom_revision = 0
        # 空文档无需遍历实体，索引与图层表保持空即可

    # ------------------------------------------------------------ 生命周期

    @classmethod
    def new(cls) -> "Document":
        """新建空白图纸：复制随包模板，走与打开相同的快速路径。

        ═══ 为什么不再用 `ezdxf.new()` ═══
        早先这里 `ezdxf.new("R2018")` + `saveas()` 现造空模板：实测
        986–1210ms（首次还含 `import ezdxf` 的 1.25s），而 P10 冷启动判据
        是 1.5s —— 光新建一张空图就用掉大半预算。而每次造出来的模板逐字节
        相同，等于每次启动都重算一个常量。

        现在改为复制随包的 `app/data/blank_r2018.dxf`（18KB，R2018/UTF-8/
        无实体/含 LAYER 0 与 *Model_Space/*Paper_Space），再走 `open_fast()`
        的同一条读取链路：实测 23.5ms，且 **`ezdxf` 全程不加载**。

        模板缺失（有人只拷了 .py 没拷 data/）时退回旧行为，保证功能不丢。
        """
        import shutil
        import tempfile

        from ..io.fast_dxf import read_entities
        from ..resources import blank_template

        tmp_dir = Path(tempfile.mkdtemp(prefix="cadeasy_new_"))
        tmp = tmp_dir / "blank.dxf"
        tpl = blank_template()
        if tpl is not None:
            try:
                shutil.copyfile(tpl, tmp)
            except OSError:
                tpl = None
        if tpl is None:
            # 兜底：没有随包模板就现造一份（慢，但功能等价）
            doc = _ezdxf().new("R2018")
            doc.saveas(tmp, encoding="utf-8")

        d = cls()
        d.path = tmp
        d._saved_path = None
        d._new_template = tmp          # 首次另存为后可清理
        d._ezdxf_loaded = False
        d.dxf_source = None
        d.fast = read_entities(tmp)
        d._rebuild_from_fast()
        from ..io.fast_styles import parse_entity_styles, parse_styles

        raw = d.fast.raw
        d.styles = parse_styles(raw)
        d.style_of_handle = parse_entity_styles(d.fast, raw)
        return d

    @classmethod
    def open(cls, path: str | Path) -> "Document":
        from ..io.dxf_codec import load_document

        d = cls.__new__(cls)
        d.doc = load_document(Path(path))
        d.path = Path(path)
        d.modified = False
        d.registry = GeometryRegistry()
        d.spatial = SpatialIndex()
        d.layers = LayerTable()
        from ..io.fast_styles import StyleTableData

        d.styles = StyleTableData()
        d.style_of_handle = {}
        d._revision = 0
        d._geom_revision = 0
        d.fast = None
        d.dirty_rows = set()
        d.structural_change = False
        d.fast_save_fallback = None
        d._layer_dirty = False
        d._layer_paint = False
        d._new_layers = {}
        d._deleted_layers = {}
        d._rebuild_all()
        return d

    @classmethod
    def open_fast(cls, path: str | Path, progress=None,
                  cancel=None) -> "Document":
        """快速打开：索引与几何都由列式数组提供，不构造 ezdxf 实体对象。

        P1 的关键路径。实测 200k 实体 DXF（30.8 MB）：
            open()       24,979 ms（ezdxf 解析 20,975 + 瓦片 4,003）
            open_fast()   6,885 ms（向量化解析 4,225 + 瓦片 2,661）

        `.dwg` 会先经 ODA 转成临时 DXF 再走同一条路；转换结果缓存在
        `self.dxf_source`，后续 `ensure_ezdxf` 复用它，不重复转换。

        `self.doc` 仍然保留（保存、块展开、标注等需要完整语义时用），
        但**推迟到第一次真正需要时才加载**（见 `ensure_ezdxf`）。
        """
        from ..io.fast_dxf import read_entities

        d = cls.__new__(cls)
        d.path = Path(path)
        d.modified = False
        d.registry = GeometryRegistry()
        d.spatial = SpatialIndex()
        d.layers = LayerTable()
        from ..io.fast_styles import StyleTableData

        d.styles = StyleTableData()        # 下方 read_entities 后填充
        d.style_of_handle = {}             # 句柄 → STYLE 名（文字实体）
        d._revision = 0
        d._geom_revision = 0
        d.doc = None                       # 惰性：需要时才解析
        d._ezdxf_loaded = False
        d.dxf_source = None                # DWG 转换出的临时 DXF（需清理）
        d._saved_path = None               # 原始 DWG 路径（保存时转回去）
        d.dirty_rows = set()               # G2 增量保存：待重写的实体行号
        d.structural_change = False        # 结构变了，源字节布局失效
        d.fast_save_fallback = None

        src = Path(path)
        if src.suffix.lower() == ".dwg":
            from ..io.dwg import dwg_to_dxf

            _tick(cancel)
            if progress:
                # ODA 转换时长随文件大小线性变化但不可预估 → 负值表示未知
                progress(-1.0, f"转换 DWG：{src.name}")
            d._saved_path = src
            d.dxf_source = dwg_to_dxf(src, cancel=cancel)
            src = d.dxf_source

        _tick(cancel)
        if progress:
            progress(0.55, "扫描标签")
        d.fast = read_entities(src, progress=progress, cancel=cancel)
        _tick(cancel)
        if progress:
            progress(0.75, "建立索引")
        d._rebuild_from_fast()
        # 文字样式表（STYLE）：标量解析 <1ms，只用于字体族解析。
        # 不放在启动路径上 —— 首次绘制文字时才由 font_resolve 查询字体库。
        from ..io.fast_styles import parse_entity_styles, parse_styles

        raw = d.fast.raw if d.fast.raw is not None else src
        d.styles = parse_styles(raw)
        d.style_of_handle = parse_entity_styles(d.fast, raw)
        if progress:
            progress(1.0, "完成")
        return d
    # ------------------------------------------------------------ 惰性 ezdxf

    def ensure_ezdxf(self):
        """确保 ezdxf 文档可用（保存、块展开、标注等需要完整语义时调用）。

        三种情况：
            - 已有 doc          → 直接返回
            - 有快速列式数组     → 按路径重新解析（DWG 用转换出的临时 DXF）
            - 全新空文档        → 现场建一个空 R2018 文档
        """
        if getattr(self, "doc", None) is not None:
            return self.doc

        from ..io.dxf_codec import load_document

        if getattr(self, "fast", None) is None and getattr(self, "path", None) is None:
            self.doc = _ezdxf().new("R2018", setup=True)
            self.layers.load_from(self.doc)
            self._ezdxf_loaded = True
            return self.doc

        self.doc = load_document(self.dxf_path)
        self._ezdxf_loaded = True
        return self.doc

    @property
    def has_ezdxf(self) -> bool:
        return getattr(self, "doc", None) is not None

    # ------------------------------------------------------------ 逻辑删除

    @property
    def dead_rows(self) -> set[int]:
        """已逻辑删除的行号集合（删除实体后仍占列式数组一行）。"""
        dead = getattr(self, "_dead_rows", None)
        if dead is None:
            dead = set()
            self._dead_rows = dead
        return dead

    def dead_mask(self, n: int) -> np.ndarray:
        """`(n,)` bool 掩码，True = 已删除。结果带缓存，删除集变了才重建。

        ═══ 为什么不按 `len(dead)` 判失效 ═══
        「删 1 条 → 撤销 → 删另一条」后 `len` 又回到 1，按长度判会命中
        上一份陈旧掩码（里面是**另一行**）。所以用单调自增的版本号，
        由 `mark_dead` / `unmark_dead` 各自 +1。
        """
        n = int(n)
        rev = getattr(self, "_dead_rev", 0)
        cache = getattr(self, "_dead_mask_cache", None)
        if cache is not None and cache[0] == n and cache[1] == rev:
            return cache[2]
        m = np.zeros(n, dtype=bool)
        dead = getattr(self, "_dead_rows", None)
        if dead:
            idx = np.fromiter((r for r in dead if 0 <= r < n),
                              dtype=np.int64, count=len(dead))
            if idx.size:
                m[idx] = True
        self._dead_mask_cache = (n, rev, m)
        return m

    def is_dead_row(self, row: int) -> bool:
        """该行是否已被逻辑删除（渲染/选择/捕捉都必须跳过）。"""
        dead = getattr(self, "_dead_rows", None)
        return bool(dead and int(row) in dead)

    def mark_dead(self, rows) -> list[int]:
        """把行号标为已删除，并同步空间索引。返回本次**新增**的行号。"""
        dead = self.dead_rows
        sp = getattr(self, "spatial", None)
        newly = []
        for r in rows:
            i = int(r)
            if i not in dead:
                dead.add(i)
                newly.append(i)
            if sp is not None:
                sp.remove_override(i)
        if newly:
            # 掩码缓存失效（`dead_mask` 的回调）
            self._dead_rev = getattr(self, "_dead_rev", 0) + 1
        return newly

    def unmark_dead(self, rows) -> None:
        """撤销删除：把行号恢复为存活，并让空间索引重新收录当前 AABB。"""
        dead = self.dead_rows
        sp = getattr(self, "spatial", None)
        F = getattr(getattr(self, "fast", None), "aabb", None)
        changed = False
        for r in rows:
            i = int(r)
            if i in dead:
                dead.discard(i)
                changed = True
            if sp is not None:
                if F is not None and 0 <= i < len(F):
                    sp.add_override(i, F[i])
                else:
                    sp._dead.discard(i)
                    sp._dead_arr = None
                    sp._drop_override(i)
        if changed:
            self._dead_rev = getattr(self, "_dead_rev", 0) + 1

    def save(self, path: str | Path | None = None, progress=None,
             cancel=None, dwg_version: str | None = None) -> Path:
        """保存到 DXF 或 DWG（按扩展名决定），原子写入。

        **三条路径**，按「要不要完整语义」排序（P9 目标 6s）：

        1. 快速路径（默认）：`fast.src` 可用且没有结构性改动 →
           复用源文件字节，**不触发 `ensure_ezdxf()`**。
           零修改保存 = 一次文件拷贝（200k/30MB 约 30ms）。
        2. DWG 快速路径：先按 (1) 写出临时 DXF，再交给 ODA 转 DWG。
           省掉两次 ezdxf 全量解析（原本占 33.5s 中的 32s）。
        3. 完整路径：没有 `fast.src`（新建文档、或做过结构性编辑）→
           退回 `ensure_ezdxf()` + `saveas()`，行为与旧版一致。

        DWG 打开时 `self.dxf_source` 是转换出的临时 DXF；
        保存会先写临时 DXF，再由 ODA 转成 DWG，失败不覆盖原文件。
        Phase 1 起 DWG 写出（两条路径）统一经 `app.gen.ConverterBackend`，
        快速路径的 DXF 写出消费 `scene_snapshot()`，数值与重构前逐字节一致。
        """
        target = Path(path) if path is not None else (
            getattr(self, "_saved_path", None) or self.path)
        if target is None:
            raise ValueError("没有保存路径")
        target = Path(target)
        is_dwg = target.suffix.lower() == ".dwg"

        # ---------- 快速路径 ----------
        if self._can_save_fast():
            # 场景快照（Phase 1）：一次性收集增量写出计划，DXF 写出与状态闭环
            # 消费同一份快照；数值与重构前逐字节一致（golden / P-1 护栏）。
            scene = self.scene_snapshot()
            append_parts = scene.append_parts or []
            layout: dict = {}
            if progress:
                progress(0.15, f"写入 {target.name}")
            try:
                _tick(cancel)
                rebind_path = None
                if is_dwg:
                    import tempfile

                    from ..gen.converter import ConverterBackend
                    from ..gen.scene import Scene

                    # ODA 转换完就不再需要临时目录，但 `_rebind_source`
                    # 只能解析 DXF。把中间 DXF 留在 temp 目录里作为
                    # 下次增量保存的源（与 open_fast 处理 DWG 一致），
                    # 由 `close()` 统一清理，不能在 finally 里删掉。
                    tmp_dir = Path(tempfile.mkdtemp(prefix="cadeasy_save_"))
                    tmp_dxf = tmp_dir / (target.stem + ".dxf")
                    scene.write_dxf(tmp_dxf, out_layout=layout)
                    _tick(cancel)
                    if progress:
                        progress(-1.0, f"转换为 DWG：{target.name}")
                    # 唯一的 DWG 写出路径：DwgBackend（ConverterBackend）。
                    # 进度已由上面两行报告，这里不再传 progress 以免提前到 100%。
                    ConverterBackend().write(
                        Scene.from_dxf(tmp_dxf), target, version=dwg_version,
                        cancel=cancel)
                    if getattr(self, "dxf_source", None) is not None:
                        old = Path(self.dxf_source)
                        try:
                            old.unlink(missing_ok=True)
                            old.parent.rmdir()
                        except OSError:
                            pass
                    self.dxf_source = tmp_dxf
                    rebind_path = tmp_dxf
                else:
                    scene.write_dxf(target, out_layout=layout)
                self._after_save(target, rebind_path=rebind_path,
                                 layout=layout or None,
                                 append_parts=append_parts)
                if progress:
                    progress(1.0, "已保存")
                return target
            except Exception as exc:
                if not self._fast_save_recoverable(exc):
                    raise
                # P0-3：完整路径会 `ensure_ezdxf()` 从磁盘**重新加载**，
                # 内存里的 `_pending_patch` 改动不在 ezdxf doc 里 ——
                # 有未保存改动时静默 fallback 等于丢改动，绝不许可。
                if (self.modified or self.dirty_rows
                        or getattr(self, "_pending_patch", None)):
                    from .. import log
                    log.error(f"快速保存失败且有未保存改动，拒绝回退以防丢数据："
                              f"{type(exc).__name__}: {exc}")
                    raise
                # 无未保存改动：退回完整路径只是重存一遍磁盘原文，安全。
                from .. import log
                log.warn(f"快速保存失败（无未保存改动），退回完整路径："
                         f"{type(exc).__name__}: {exc}")
                self.fast_save_fallback = f"{type(exc).__name__}: {exc}"

        # ---------- 完整路径 ----------
        from ..io.dxf_codec import save_document

        if self.doc is None:
            # 完整路径的第一步就是把整个文件重新解析一遍（200k 约 16s）
            if progress:
                progress(-1.0, "解析文档结构")
            _tick(cancel)
        doc = self.ensure_ezdxf()
        _tick(cancel)
        if progress:
            progress(0.2, f"写入 {target.name}")

        if is_dwg:
            import tempfile

            from ..gen.converter import ConverterBackend
            from ..gen.scene import Scene

            tmp_dir = Path(tempfile.mkdtemp(prefix="cadeasy_save_"))
            try:
                tmp_dxf = tmp_dir / (target.stem + ".dxf")
                save_document(doc, tmp_dxf)
                _tick(cancel)
                if progress:
                    progress(-1.0, f"转换为 DWG：{target.name}")
                ConverterBackend().write(
                    Scene.from_dxf(tmp_dxf), target, version=dwg_version,
                    cancel=cancel)
            finally:
                import shutil

                shutil.rmtree(tmp_dir, ignore_errors=True)
        else:
            save_document(doc, target)

        self._after_save(target)
        if progress:
            progress(1.0, "已保存")
        return target

    # ------------------------------------------------------------ 快速保存辅助

    def scene_snapshot(self, *, freeze: bool = False):
        """生成内核的场景快照（`app.gen.Scene`）；不能增量写出时返回 None。

        与 `_can_save_fast()` 同口径：有 `fast.src` 且脏行有 patch 时可用。
        快照在构造时冻结脏实体的 patch 值与图层表副本（COW），之后继续
        编辑（甚至再保存触发 `_bake_transforms`）不会改变快照写出的内容；
        源文件被外部改写时仍会被 `DxfSource.check_fresh` 拦下。
        `freeze=True` 进一步把 DXF 物化成独立临时文件（`Scene.freeze()`），
        供后台线程/并发生成使用（用完 `close()` 或 `with`）。
        """
        from ..gen.scene import Scene

        if not self._can_save_fast():
            return None
        return Scene.from_document(self, freeze=freeze)

    def _can_save_fast(self) -> bool:
        """快速保存的前提：有源字节布局，且改动能被增量表达。

        三条否决条件，每条都对应一种「保存后会丢数据」的情形：

        1. 没有源字节布局（新建文档）——无从增量。
        2. 结构性改动（增删实体、改图层表）——源文件的实体区间不再对应。
        3. 有脏实体但没有 patch 生成器——列式数组改过了，但我们不知道
           怎么把改动写回原始标签。此时**必须**退回完整路径，否则改动
           会被静默丢弃（最危险的失败模式）。G3 接上 `_patch_provider`
           后这条自动放行。
        """
        if getattr(self, "fast", None) is None:
            return False
        if getattr(self.fast, "src", None) is None:
            return False
        if self.dirty_rows and self._patch_provider is None:
            return False
        # 结构性改动（增删实体）现在也能走快速路径：`save_dxf` 支持
        # `drop`（剔掉被删实体的字节）与 `append`（把新增实体写成标签）。
        # 早先这里直接返回 False → 退回完整路径，而完整路径会**从磁盘重新
        # 解析源文件**，内存里新增的实体根本不在那份文件里。症状是「画了
        # 50 条线，保存成功、文件合法、重开后全没了」——数据静默丢失。
        return True

    #: G3 命令层接上后由它提供：callable(row) -> dict[组码, 新值] | None。
    #: 返回 None 表示该行整体重写（届时需要额外的块生成器）。
    _patch_provider = None

    def _fast_src(self):
        return self.fast.src

    def _source_index(self, mem_rows) -> np.ndarray:
        """内存行号 → 源条目号（过滤掉追加行/映射失败的行）。

        保存后重绑源时，文件里的实体顺序可能与列式数组行号不同（逻辑
        删除的行仍在内存里、追加的行在文件里）。`src.rows[j]` 是源条目
        j 对应的内存行号，这里反查得到内存行对应的源条目。
        """
        import numpy as np

        src = self.fast.src
        n = int(src.eb0.size)
        if not mem_rows:
            return np.zeros(0, dtype=np.int64)
        mem2src = np.full(len(self.fast), -1, dtype=np.int64)
        if src.rows is None:
            mem2src[:n] = np.arange(n, dtype=np.int64)
        else:
            valid = (src.rows >= 0) & (src.rows < len(self.fast))
            mem2src[src.rows[valid]] = np.flatnonzero(valid)
        idx = mem2src[np.fromiter(mem_rows, dtype=np.int64,
                                 count=len(mem_rows))]
        return idx[idx >= 0]

    def _dirty_mask(self):
        """返回长度 = 存活实体数的 bool 掩码：True 表示该实体需重写。"""
        import numpy as np

        n = self.fast.src.eb0.size
        rows = getattr(self, "dirty_rows", None)
        if not rows:
            return None                     # None = 全部干净
        idx = self._source_index(rows)
        if idx.size == 0:
            return None
        mask = np.zeros(n, dtype=bool)
        mask[idx] = True
        return mask

    def _drop_mask(self):
        """返回长度 = 存活实体数的 bool 掩码：True 表示该实体已被删除。

        逻辑删除的实体（`_dead_rows`）仍占着列式数组的一行，但它对应的
        源文件字节必须从输出里剔掉。不剔的后果是「删了实体，保存后它
        又回来了」。
        """
        import numpy as np

        dead = self.dead_rows
        n = self.fast.src.eb0.size
        if not dead:
            return None
        idx = self._source_index(dead)
        if idx.size == 0:
            return None
        mask = np.zeros(n, dtype=bool)
        mask[idx] = True
        return mask

    def _append_rows(self) -> list[int]:
        """追加实体（当前源文件里没有对应条目的内存行）的行号。

        原先靠「行号 ≥ 源实体数」判断新增，但保存后重绑源时，追加的
        实体已经写进文件、有了源条目，只是 `src.rows[j]` 通过句柄映射到
        那个内存行。若还按行号判断，保存过的追加实体会被再次 append，
        下一版文件里出现重复实体。改为「没被任何源条目映射到的行」
        才是真正未落盘的追加行。
        """
        F = getattr(self, "fast", None)
        src = getattr(F, "src", None) if F is not None else None
        if F is None or src is None:
            return []
        n_now = len(F)
        if src.rows is None:
            n_src = int(src.eb0.size)
            if n_now <= n_src:
                return []
            rows = range(n_src, n_now)
        else:
            # 向量化求「未被任何源条目映射到的行」。旧实现每次保存都建一个
            # 20 万项的 Python set（约 40ms）；这里用一次 bool 掩码代替。
            mapped = np.zeros(n_now, dtype=bool)
            r = src.rows
            valid = (r >= 0) & (r < n_now)
            mapped[r[valid]] = True
            rows = np.flatnonzero(~mapped).tolist()
        # 必须剔掉逻辑删除的行：否则「画一个标注 → 删掉 → 保存」
        # 会把它重新写回文件（追加列表只按行号范围枚举，看不到
        # `_dead_rows`）。实测症状：删了标注，保存成功，重开还在。
        dead = self.dead_rows
        return [r for r in rows if r not in dead]

    def _append_text(self) -> bytes | None:
        """把追加实体序列化成 DXF 标签（没有新增则返回 None）。"""
        return self._append_parts()[0]

    def _append_parts(self) -> tuple[bytes | None, list[tuple[int, int]]]:
        """把追加实体序列化成 DXF 标签，并返回每条的字节区间。

        普通实体走 `append_entities_text`（一次生成标签）；标注**不在**
        那里生成——它的字节在 `DrawCommand` 里就备好了（见
        `_dim_payloads`），这里只要把两类拼起来。

        返回值第二项是 `[(内存行号, 字节长度)]`，顺序与写进 ENTITIES 段
        的顺序一致。保存后推导新源布局必须用它：追加实体不在源文件里，
        没有偏移可继承，只能从「追加区起点 + 累计长度」算出来（P-1）。
        """
        rows = self._append_rows()
        if not rows:
            return None, []
        from ..io.fast_write import append_entities_text

        store = getattr(self, "_dim_payloads", None) or {}
        clones = getattr(self, "_clone_payloads", None) or {}
        # 两类「自带完整标签」的行都跳过 `append_entities_text`：
        #   `_dim_payloads`   标注（DIMENSION + 匿名块 + 表记录）
        #   `_clone_payloads` 复制的 INSERT/HATCH/SPLINE
        # 后者的块名、图案线、节点矢量都不在列式数组里，重建只能造出
        # 一个「看起来对、打开缺定义」的实体。
        plain = [r for r in rows if r not in store and r not in clones]
        chunks: list[bytes] = []
        parts: list[tuple[int, int]] = []
        if plain:
            row_parts: list[tuple[int, int]] = []
            chunks.append(append_entities_text(self.fast, plain,
                                               parts=row_parts))
            parts.extend(row_parts)
        for r in rows:
            blob = clones.get(r)
            if blob:
                chunks.append(blob)
                parts.append((r, len(blob)))
        # 标注的 DIMENSION 实体本身也要写进 ENTITIES 段。
        # ═══ 必须在这里应用 patch ═══
        # 追加行的行号 ≥ 源实体数，`_dirty_mask` 会把它们全部过滤掉
        # （见那里的 `idx < n`），所以「改追加标注的尺寸文字」如果只靠
        # `_pending_patch`，改动永远不会落盘 —— 实测症状：改完文字、
        # 画面已变、保存成功、重开还是旧值。这是最危险的那种静默丢失，
        # 所以追加的字节必须自己消化 patch。
        pending = getattr(self, "_pending_patch", None) or {}
        F = self.fast
        for r in rows:
            p = store.get(r)
            if p is None:
                continue
            tags = p["dim_tags"]
            vals = pending.get(r)
            # ═══ 追加的标注同样要应用平移量 ═══
            # 走 `_make_patch` 的是**源文件里的**标注；追加的标注没有源
            # 字节，它的 DIMENSION 标签由 `DrawCommand` 现生成后存在
            # `_dim_payloads` 里。若这里不补平移，症状是「新建的标注
            # 移动后保存，重开回到原位」——而源文件里的标注却是好的，
            # 两条路径行为不一致，最难查。
            if F is not None and F.xlat_dx is not None and r < len(F):
                dx = float(F.xlat_dx[r])
                dy = float(F.xlat_dy[r])
                if dx != 0.0 or dy != 0.0:
                    from ..io.tags_xlate import translate_entity

                    tags = translate_entity(tags, "DIMENSION", dx, dy)
                    # 坐标已由 translate_entity 处理，剩下的只留非坐标码
                    if vals:
                        vals = {c: v for c, v in vals.items()
                                if not _is_point_code(c)}
            if vals:
                from ..io.fast_write import patch_tags

                tags = patch_tags(tags, vals)
            chunks.append(tags)
            parts.append((r, len(tags)))
        if not chunks:
            return None, []
        return b"".join(chunks), parts

    def _append_blocks_text(self) -> bytes | None:
        """追加的**块定义**（标注的匿名块），插到 BLOCKS 段末尾。"""
        store = getattr(self, "_dim_payloads", None) or {}
        if not store:
            return None
        rows = self._append_rows()
        parts = [store[r]["block_tags"] for r in rows
                 if r in store and store[r].get("block_tags")]
        return b"".join(parts) or None

    def _append_records_text(self) -> bytes | None:
        """追加的 **BLOCK_RECORD 表条目**，插到该表 ENDTAB 之前。

        ═══ 缺了它会发生什么 ═══
        实测：不写这条记录时，DXF 本身语法正确、ezdxf 能读回、`audit`
        0 错 0 修 —— 但 **ODA 转 DWG 直接失败**。用户的标注在 DWG 里
        根本存不下来，而所有 DXF 侧的检查都显示「一切正常」。
        这条记录是硬需求，不是可选优化。
        """
        store = getattr(self, "_dim_payloads", None) or {}
        if not store:
            return None
        rows = self._append_rows()
        parts = [store[r]["record_tags"] for r in rows
                 if r in store and store[r].get("record_tags")]
        return b"".join(parts) or None

    def _make_patch(self):
        """构造 patch 回调给 `fast_write.save_dxf`；构造时冻结每个脏实体的决策。

        脏实体按组码替换，未涉及的标签（XDATA/扩展字典/代理对象）原样
        保留。

        ═══ 复合实体必须走「按平移量重写坐标」，不能只用组码替换 ═══
        `patch_tags` 的 `{10: x}` 是**整组码替换**（该组码的所有出现位置
        都改成同一个值）。对简单实体（位置就存在唯一的 10/20 里）正确，
        但对复合实体是灾难：

        * HATCH 的边界顶点是重复出现的 10/20 → 全部压成同一个坐标，
          填充塌成一点；
        * SPLINE 的拟合点在 11/21 → patch 10/20 改不到；
        * DIMENSION 的几何固化在 `*Dn` 块 → 定义点动了、块不动。

        三者的共同症状都是「移动后保存，重开回到原位」，而且文件语法
        合法、audit 0 错 —— 最难查的那一类。所以这里按实体类型分流：
        复合实体交给 `tags_xlate.translate_entity`（按 `xlat_dx/dy` 累计
        平移量逐码相加），其余仍用组码替换。

        ═══ Phase 2：COW 冻结（构造即拍板） ═══
        早先闭包在写出时才读 `_pending_patch` 与 `F.xlat_* / baked_*`：
        快照之后继续编辑（移动、撤销、改属性）或保存（`_bake_transforms`
        原地改写 baked 列）都会改变快照写出的内容。现在在这里就把每个
        脏源条目的组码值与有效变换冻结进 `entries`：之后对文档的任何
        编辑都不影响这个快照，代价只与脏实体数成正比。
        """
        prov = self._patch_provider
        if prov is None:
            return None

        import numpy as np

        from ..io.fast_write import patch_tags
        from ..io.tags_xlate import TRANSLATABLE, translate_entity

        F = self.fast
        types = F.types
        src = self.fast.src

        # 源条目号 k → (可仿射, 类型名, 组码值, dx, dy, ang, kk) | None
        entries: dict[int, tuple | None] = {}
        mask = self._dirty_mask()
        if mask is not None:
            for k in np.flatnonzero(mask).tolist():
                # k 是**源条目号**；保存后重绑源时它不等于内存行号。
                r = src.row(k)
                values = prov(r)
                if values is None:
                    entries[k] = None
                    continue
                typ = bytes(types[r]).decode("ascii", "replace").strip("\0 ")
                if typ in TRANSLATABLE:
                    # 有效变换 = 当前累计 ∘ 已烘焙的逆。字节里已经包含的
                    # 变换不能重复施加，否则「保存 → 撤销 → 再保存」会
                    # 把已落盘的量又加一遍（实例：移动 +7 → 保存 → 撤销 →
                    # 保存，文件里还是 +7）。
                    dx = (float(F.xlat_dx[r]) if F.xlat_dx is not None else 0.0) \
                        - (float(F.baked_dx[r]) if F.baked_dx is not None else 0.0)
                    dy = (float(F.xlat_dy[r]) if F.xlat_dy is not None else 0.0) \
                        - (float(F.baked_dy[r]) if F.baked_dy is not None else 0.0)
                    ang = (float(F.xform_a[r]) if F.xform_a is not None else 0.0) \
                        - (float(F.baked_a[r]) if F.baked_a is not None else 0.0)
                    bk = float(F.baked_k[r]) if F.baked_k is not None else 1.0
                    kk = (float(F.xform_k[r]) if F.xform_k is not None else 1.0) \
                        / bk if bk else 1.0
                    # 复合实体的组码替换里**不能**含坐标：那会把重复出现的
                    # 点码压平。只允许非坐标码（如 DIMENSION 的组码 1 覆盖
                    # 文字）走 patch_tags，坐标全部由下面的仿射处理。
                    vals = {c: v for c, v in values.items()
                            if not _is_point_code(c)}
                    entries[k] = (True, typ, vals, dx, dy, ang, kk)
                else:
                    entries[k] = (False, typ, dict(values), 0.0, 0.0, 0.0, 1.0)

        def patch(k: int, block: bytes) -> bytes:
            entry = entries.get(k)
            if entry is None:
                return block              # 无改动
            translatable, typ, vals, dx, dy, ang, kk = entry
            if not translatable:
                return patch_tags(block, vals)
            out = block
            if typ != "DIMENSION" and (ang != 0.0 or kk != 1.0):
                # 绕原点旋转/缩放 + 平移补偿。`xlat_dx/dy` 已把
                # 「绕某点」折算成「绕原点 + 平移」（见
                # `EditTable._record_origin`），所以这里顺序是
                # 先变换、后平移。
                from ..io.tags_affine import transform_entity

                scaled = transform_entity(out, typ, factor=kk)
                rotated = transform_entity(scaled, typ, angle=ang)
                out = rotated
            out = translate_entity(out, typ, dx, dy)
            return patch_tags(out, vals) if vals else out

        # 冻结内容的稳定摘要：供 Scene.fingerprint / 结果缓存区分「同一修订
        # 号、不同改动」的快照（例如多次移动后脏集合与摘要都不同）。
        import hashlib

        h = hashlib.blake2b(digest_size=16)
        h.update(repr(sorted(entries.items(), key=lambda kv: kv[0]))
                 .encode("utf-8", "backslashreplace"))
        patch.digest = h.hexdigest()
        return patch

    def _layer_transform(self):
        """构造图层表的字节级重写回调（没有改动就返回 None）。

        ═══ 只在 `_layer_dirty` 时返回，代价可控 ═══
        无改动时返回 None，`save_dxf` 便走零拷贝路径（一次文件复制）。
        有改动时必须读整份字节做一次变换（30MB 约 12ms + 定位），
        比完整路径的 16s 便宜三个数量级。
        """
        if not getattr(self, "_layer_dirty", False):
            return None
        if getattr(self, "fast", None) is None:
            return None

        from dataclasses import replace as _dc_replace

        from ..io.fast_layers import patch_layer_table

        lt = self.layers
        # COW：LayerState 是可变对象，`lt.get` 返回的是文档正在用的实例；
        # `patch_layer_table` 还会原地写 `rec.name`。快照必须持有副本，否则
        # 快照之后的图层编辑（改颜色/开关/新建图层）会改变快照写出的字节。
        snapshot = {}
        for nm in lt.names():
            st = lt.get(nm)
            snapshot[nm] = _dc_replace(st) if st is not None else None
        current = lt.current
        # 新建图层同时也在 `snapshot` 里；`new_layers` 只用于「需要插新记录」
        new_layers = {nm: _dc_replace(st) for nm, st in
                      (getattr(self, "_new_layers", None) or {}).items()
                      if nm in snapshot}

        def transform(blob: bytes) -> bytes:
            return patch_layer_table(blob, snapshot,
                                     new_layers=new_layers,
                                     current=current)

        import hashlib

        h = hashlib.blake2b(digest_size=16)
        h.update(repr((sorted(snapshot.items(), key=lambda kv: kv[0]),
                       sorted(new_layers.items(), key=lambda kv: kv[0]),
                       current)).encode("utf-8", "backslashreplace"))
        transform.digest = h.hexdigest()
        return transform

    def _fast_save_recoverable(self, exc: Exception) -> bool:
        """哪些异常可以安全地退回完整路径。"""
        from ..io.fast_write import WriteError

        return isinstance(exc, (WriteError, FileNotFoundError, OSError))

    def _rebind_source(self, target: Path, layout: dict | None = None,
                       append_parts: list | None = None) -> None:
        """把增量保存的产物变成下一次保存的源（状态闭环）。

        ═══ P-1：优先消费写器返回的布局 ═══
        `save_dxf()` 写出时知道每个字节落在哪，`out_layout` 已经给出新文件
        的 `eb0/eb1`、保留下来的源条目下标、追加区起点。用它重建
        `DxfSource` 只需几毫秒；旧做法是把刚写出的文件重新分词 + 建句柄
        映射（200k 约 1.3s），那 1.3s 纯属浪费。

        `layout` 缺失（图层表整份变换、写器走了不可推导的路径）时才重扫。
        重扫路径必须保留：它是「布局推导有 bug」时唯一能让下一次保存回到
        正确状态的安全网。

        ═══ 为什么必须重绑 ═══
        `_after_save` 早先只改 `self.path`，`fast.src` 仍指向**打开时**的
        文件。于是「另存为 → 再编辑 → 再保存」时，第二次从旧文件读字节，
        只叠加第二次的 patch —— 第一次的改动被静默回退。
        """
        F = getattr(self, "fast", None)
        if F is None:
            return
        old_src = getattr(F, "src", None)
        if layout and old_src is not None:
            try:
                self._rebind_from_layout(target, old_src, layout, append_parts)
                return
            except Exception as exc:                # pragma: no cover
                from .. import log

                log.warn(f"增量布局不可用，保存后重扫源文件：{exc}")
        self._rebind_source_scan(target)

    def _rebind_from_layout(self, target: Path, old_src, layout: dict,
                            append_parts: list | None) -> None:
        """用写器返回的布局重建 `DxfSource`（不重扫文件）。"""
        from ..io.fast_write import DxfSource

        F = self.fast
        keep = np.asarray(layout["keep"], dtype=np.int64)
        eb0 = np.asarray(layout["eb0"], dtype=np.int64)
        eb1 = np.asarray(layout["eb1"], dtype=np.int64)
        # 源条目 j → 内存行号：保留的条目直接沿用旧映射；追加条目按写器
        # 的输出顺序接在尾部。不需要句柄字典（那是旧实现最贵的部分）。
        old_rows = (old_src.rows if old_src.rows is not None
                    else np.arange(int(old_src.eb0.size), dtype=np.int64))
        rows = np.asarray(old_rows, dtype=np.int64)[keep]
        types = np.asarray(old_src.types)[keep]

        if append_parts:
            pos = layout.get("append_pos")
            if pos is None:
                raise ValueError("布局缺少追加区起点")
            n_add = len(append_parts)
            app_eb0 = np.empty(n_add, dtype=np.int64)
            app_eb1 = np.empty(n_add, dtype=np.int64)
            app_rows = np.empty(n_add, dtype=np.int64)
            p = int(pos)
            for i, (r, ln) in enumerate(append_parts):
                ln = int(ln)
                app_eb0[i] = p
                p += ln
                app_eb1[i] = p
                app_rows[i] = int(r)
            app_types = np.asarray(F.types[app_rows], dtype=types.dtype)
            eb0 = np.concatenate([eb0, app_eb0])
            eb1 = np.concatenate([eb1, app_eb1])
            rows = np.concatenate([rows, app_rows])
            types = np.concatenate([types, app_types])

        # 便宜的一致性检查：偏移必须落在文件内、单调且长度对齐。任一不
        # 成立就抛给调用方走重扫，绝不用错位偏移写出下一版文件。
        st = target.stat()
        if not (eb0.size == eb1.size == rows.size == types.size):
            raise ValueError("布局数组长度不一致")
        if eb0.size and (int(eb0[0]) < 0 or int(eb1[-1]) > st.st_size
                         or bool((np.diff(eb0) < 0).any())):
            raise ValueError("布局偏移越界或非单调")
        sec_bytes = (int(layout["sec_bytes"][0]), int(layout["sec_bytes"][1]))
        if not (0 <= sec_bytes[0] <= sec_bytes[1] <= st.st_size):
            raise ValueError("ENTITIES 段区间越界")

        F.src = DxfSource(
            path=Path(target), size=st.st_size, mtime_ns=st.st_mtime_ns,
            eb0=eb0, eb1=eb1, sec_bytes=sec_bytes, types=types, rows=rows)
        self._bake_transforms()
        # `_source_tags()` / 文字样式 / 块表都直接读 `F.raw`，必须换成新
        # 文件的字节，否则下次克隆复合实体时读到的是旧位置的内容。
        F.raw = np.fromfile(target, dtype=np.uint8)

    def _rebind_source_scan(self, target: Path) -> None:
        """兜底：重扫写出的文件，按句柄重建「源条目 → 内存行号」。"""
        from ..io.fast_dxf import parse_entities_section
        from ..io.fast_write import build_source

        F = self.fast
        ts = parse_entities_section(target)
        src = build_source(ts, np.arange(ts.n_ent, dtype=np.int64))
        if src is None:
            # 无法建立布局：下一帧退回完整路径前至少要把旧 src 失效，
            # 避免用过期偏移写出错文件。
            F.src = None
            return

        # 句柄 → 内存行号（内存里可能有逻辑删除行，句柄仍唯一）
        h2row: dict[str, int] = {}
        for r, h in enumerate(getattr(F, "handles", ())):
            try:
                key = bytes(h).decode("ascii", "replace").strip("\0 ")
            except Exception:                       # pragma: no cover
                continue
            if key:
                h2row[key] = r

        # 源条目 j → 内存行号。用 `ts` 已分好词的 codes/vpos/vlen 取每条
        # 实体的 5 号组码（句柄），完全向量化，不做逐字节 find。
        #
        # 早先这里 `for j in range(n): flatnonzero(is5 & (ent_id == j))`
        # —— 每次扫一遍 200k 长的 ent_id，总复杂度 O(n²)，200k 实体要跑
        # 好几小时（实测 P9' 零修改保存卡死）。现在一次性取出所有组码 5，
        # 按 ent_id 分组取第一条即可，总复杂度 O(n)。
        n = int(src.eb0.size)
        rows = np.full(n, -1, dtype=np.int64)
        # 源文件里实体顺序与 `src.eb0` 一致（build_source 用 arange）；
        # `ts.ent_id` 可能含子记录，但这里 keep_ids=arange，故逐条对应。
        if n and ts.codes is not None and ts.ent_id is not None:
            is5 = np.flatnonzero(ts.codes == 5)
            if is5.size:
                eids = ts.ent_id[is5]
                valid = (eids >= 0) & (eids < n)
                is5, eids = is5[valid], eids[valid]
                # 每个源条目只取第一条组码 5（实体句柄；子记录的句柄忽略）。
                order = np.argsort(eids, kind="stable")
                first = np.flatnonzero(np.r_[True, eids[order][1:] != eids[order][:-1]])
                idx = is5[order][first]
                jdx = eids[order][first]
                for i, j in zip(idx.tolist(), jdx.tolist()):
                    h = bytes(ts.raw[ts.vpos[i]:ts.vpos[i] + ts.vlen[i]]) \
                        .decode("ascii", "replace").strip()
                    rows[j] = h2row.get(h, -1)
        src.rows = rows
        F.src = src
        self._bake_transforms()
        # `_source_tags()` / 文字样式解析从 `F.raw` 取原文，必须同步换成
        # 新文件的字节，否则克隆复合实体时读的是旧文件。
        # `ts.raw` 就是 parse_entities_section 刚读的 target 全文字节，复用
        # 它可省一次读盘（30MB 约 20ms）。
        F.raw = ts.raw

    def _bake_transforms(self) -> None:
        """保存成功后，当前累计变换已经写进文件 → 成为新的基准（baked）。

        之后撤销把 xlat 写回 0，有效变换 = 0 - baked = -baked，恰好抵消
        文件里的那一份，重开后回到原位。
        """
        F = self.fast
        if F.xlat_dx is not None and F.baked_dx is not None:
            F.baked_dx[:] = F.xlat_dx
            F.baked_dy[:] = F.xlat_dy
            F.baked_a[:] = F.xform_a
            F.baked_k[:] = F.xform_k

    def _after_save(self, target: Path, rebind_path: Path | None = None,
                    layout: dict | None = None,
                    append_parts: list | None = None) -> None:
        self.path = target
        self._saved_path = target if target.suffix.lower() == ".dwg" else None
        # 保存产物成为下一次增量保存的源。必须在清 dirty 之前做——
        # 映射用的是「保存后的文件」，与本次 dirty 无关。
        # DWG 的 target 是二进制，改用它转换前的中间 DXF。
        self._rebind_source(rebind_path or target, layout=layout,
                            append_parts=append_parts)
        self.modified = False
        self.structural_change = False
        self.dirty_rows = set()
        # 图层改动已落盘：清标记，否则下一次零修改保存还会多付一次
        # 整份字节变换。`_new_layers` 保留 —— 撤销「新建图层」仍要用
        # 那些对象；它们本来就在 `layers` 里，重建也不会有差别。
        self._layer_dirty = False

    def close(self) -> None:
        """释放临时转换文件（DWG 打开/保存产生的中间 DXF）。"""
        src = getattr(self, "dxf_source", None)
        if src is not None:
            p = Path(src)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
            # 中间 DXF 在 mkdtemp 出来的独立目录里，文件删掉后把
            # 空目录也收掉，避免每次保存 DWG 都留一个空壳。
            try:
                p.parent.rmdir()
            except OSError:
                pass
            self.dxf_source = None

    # ------------------------------------------------------------ 从快速数组建索引

    def _rebuild_from_fast(self) -> None:
        """从列式数组直接建注册表 + 空间索引，跳过 ezdxf 遍历。

        实测这段（100k）只需约 200ms，而遍历 ezdxf 实体要 2.4s。
        """
        F = self.fast
        n = len(F)

        # 图层表：ezdxf 的图层属性（开关/冻结/颜色）需要读 tables 段。
        # 这里先按实体里出现过的图层名建最小表，真实属性在 ensure_ezdxf 后合并。
        layer_ids, layer_names = F.layer_ids()
        ltype_ids, ltype_names = F.ltype_ids()
        type_ids, type_names = F.type_ids()

        self.registry.reset()
        reg = self.registry
        # 直接灌入列式数据（避免 100k 次 EntityRecord 构造）
        reg._handles = [h.decode("ascii", "replace") for h in F.handles.tolist()]
        reg._index = {h: i for i, h in enumerate(reg._handles)}
        # AABB 直接绑定到列式表，不复制（见 GeometryRegistry.bind_fast）
        reg.bind_fast(F)
        reg._layer_id = layer_ids.astype(np.int32)
        reg._color = F.colors.astype(np.int32)
        reg._ltype_id = ltype_ids.astype(np.int32)
        reg._lineweight = F.lineweights.astype(np.int32)
        reg._dxftype = np.zeros(n, dtype=np.int8)
        reg._layer_names = layer_names
        reg._layer_map = {nm: i for i, nm in enumerate(layer_names)}
        reg._ltype_names = ltype_names
        reg._ltype_map = {nm: i for i, nm in enumerate(ltype_names)}
        # 类型名：int8 上限 127，正常图纸只有十几种
        reg._dxftype_names = []
        reg._dxftype_map = {}
        for i, nm in enumerate(type_names[:127]):
            reg._dxftype_names.append(nm)
            reg._dxftype_map[nm] = i
        reg._dxftype[:n] = np.minimum(type_ids, 127).astype(np.int8)

        self.spatial.build(F.aabb if n else np.zeros((0, 4), dtype=np.float64))

        # 图层表：从 TABLES 段读真实属性（颜色/线型/开关/冻结）。
        # 不读会让整张图按 ACI 7 画成白色：实测「轮廓」应为红、
        # 「中心线」应为绿，缺失时渲染 MAE 28.2、105 万像素偏差。
        #
        # 复用 `read_entities` 已经读进内存的字节：早先这里又调了一次
        # `tokenize()`，等于把 30MB 文件重新读盘 + 重新分词一遍（实测
        # 在 200k 上造成 419ms 的主线程停顿，异步打开时肉眼可见）。
        from ..io.fast_tables import parse_layers

        try:
            raw = getattr(F, "raw", None)
            if raw is None:
                from ..io.fast_dxf import tokenize as _tok

                raw, *_ = _tok(self.dxf_path)
            ldata = parse_layers(raw)
            self.layers.load_from_records(
                {nm: r for nm, r in ldata.layers.items()},
                current=ldata.current)
        except Exception:
            self.layers.load_names_only(layer_names)
        self._revision += 1
        self._geom_revision += 1

    @property
    def dxf_path(self) -> Path:
        """实际承载几何的文件路径（DWG 打开时是转换出的临时 DXF）。"""
        return getattr(self, "dxf_source", None) or self.path

    # ------------------------------------------------------------ 派生结构

    def _rebuild_all(self, progress=None) -> None:
        """重建注册表 + 空间索引 + 图层表。打开文件后调用一次。

        性能要点（tools/probe_bottleneck.py 实测）：
            ezdxf.bbox.extents(fast=True) 61µs/实体 → 200k 需 12.2s，不可用
            app.kernel.aabb.fast_aabb()   1.7µs/实体 → 200k 需 0.35s
        复杂实体（HATCH/DIMENSION/INSERT）自动回退到 ezdxf。
        """
        from .aabb import aabb_with_fallback

        # 索引改由 ezdxf 重建后，列式数组就过时了；
        # 必须清空，否则渲染会拿旧的快速几何去画新索引。
        self.fast = None

        self.layers.load_from(self.doc)
        msp = self.modelspace()

        n = len(msp)
        recs: list[EntityRecord] = []
        aabbs: list[tuple[float, float, float, float]] = []
        rec_append = recs.append
        box_append = aabbs.append

        for i, ent in enumerate(msp):
            if progress is not None and (i & 0x1FFF) == 0:
                progress(i / max(n, 1))

            aabb = aabb_with_fallback(ent)
            if aabb is None:
                continue

            d = ent.dxf
            rec_append(EntityRecord(
                handle=str(d.get("handle", "")),
                dxftype=ent.dxftype(),
                layer=str(d.get("layer", "0")),
                color=int(d.get("color", 256)),
                ltype=str(d.get("linetype", "BYLAYER")),
                lineweight=int(d.get("lineweight", -1)),
                aabb=aabb,
            ))
            box_append(aabb)

        self.registry.reset()
        self.registry.add_many(recs)
        self.spatial.build(np.array(aabbs, dtype=np.float64) if aabbs
                           else np.zeros((0, 4), dtype=np.float64))
        self._revision += 1
        self._geom_revision += 1
        if progress is not None:
            progress(1.0)

    def rebuild_index(self, progress=None) -> None:
        """几何变化后重建索引（批量修改用）。

        快速打开时 ezdxf 尚未加载；修改实体必然已经触发了
        `ensure_ezdxf`，但为稳妥这里再确认一次，避免 `self.doc` 为 None。
        """
        if getattr(self, "doc", None) is None:
            self.ensure_ezdxf()
        self._rebuild_all(progress)

    # ------------------------------------------------------------ 访问

    def modelspace(self):
        return self.ensure_ezdxf().modelspace()

    def get_entity(self, handle: str):
        """按句柄取 ezdxf 实体。

        快速打开时 `self.doc` 尚未加载；这里按需触发一次完整解析，
        否则所有依赖实体的功能（属性面板、修改、块展开）都会拿到 None。
        热路径（瓦片构建）不走这里——它直接用列式数组。
        """
        if getattr(self, "doc", None) is None:
            if getattr(self, "fast", None) is None:
                return None
            self.ensure_ezdxf()
        return self.doc.entitydb.get(handle)

    def bounds(self) -> tuple[float, float, float, float]:
        return self.registry.bounds()

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def geom_revision(self) -> int:
        """瓦片网格的世代号：只有整张图几何布局变了才自增。

        与 `revision`（任何改动都自增）分开的原因见 `__init__`：
        渲染管线用它判断「要不要整张重建」，编辑绝不能触发它。
        """
        return getattr(self, "_geom_revision", 0)

    def touch(self) -> None:
        self.modified = True
        self._revision += 1
        self._geom_revision += 1

    # ------------------------------------------------------------ 几何转换

    def geom_to_path(self, ent, builder: GeometryBuilder) -> QPainterPath | None:
        """把 ezdxf 实体转换成世界坐标 QPainterPath（分辨率无关）。

        这是渲染层与 ezdxf 的唯一接触点。返回的 path 与缩放无关，可永久缓存：
        圆/弧/椭圆用 Qt 原生曲线，凸度段用三次贝塞尔。
        """
        t = ent.dxftype()

        if t == "LINE":
            return _nonempty(builder.line(ent.dxf.start, ent.dxf.end))

        if t == "CIRCLE":
            return _nonempty(builder.circle(ent.dxf.center, ent.dxf.radius))

        if t == "ARC":
            return _nonempty(builder.arc(ent.dxf.center, ent.dxf.radius,
                                         ent.dxf.start_angle, ent.dxf.end_angle))

        if t == "ELLIPSE":
            return _nonempty(builder.ellipse(
                ent.dxf.center, ent.dxf.major_axis, ent.dxf.ratio,
                math.degrees(ent.dxf.start_param),
                math.degrees(ent.dxf.end_param)))

        if t == "LWPOLYLINE":
            # get_points("xyb") 只返回请求的 3 个字段，凸度在下标 2。
            # 旧代码用 p[4]，条件永不成立 → 凸度被静默丢弃（圆弧画成直线）。
            pts = [(p[0], p[1], p[2]) for p in ent.get_points("xyb")]
            return _nonempty(builder.lwpolyline(pts, bool(ent.closed)))

        if t == "POLYLINE":
            # 旧式多段线：2D（带凸度）、3D、多边形网格
            if bool(ent.is_3d_polyline):
                pts = [(v.dxf.location.x, v.dxf.location.y) for v in ent.vertices]
                return _nonempty(builder.polyline3d(pts))
            pts = [(v.dxf.location.x, v.dxf.location.y,
                    float(v.dxf.get("bulge", 0.0))) for v in ent.vertices]
            return _nonempty(builder.lwpolyline(pts, bool(ent.is_closed)))

        if t == "POINT":
            return _nonempty(builder.point(ent.dxf.location.x,
                                           ent.dxf.location.y))

        if t == "SPLINE":
            return _nonempty(builder.spline(ent))

        if t == "HATCH":
            return _nonempty(self._hatch_to_path(ent, builder))

        if t in ("SOLID", "TRACE"):
            pts = [ent.dxf.vtx0, ent.dxf.vtx1, ent.dxf.vtx3, ent.dxf.vtx2]
            return _nonempty(builder.solid_arrow(pts))

        if t in ("TEXT", "MTEXT", "ATTRIB"):
            # 文字用包围盒占位（M3 用真实字形渲染）
            return self._text_box(ent)

        if t == "DIMENSION":
            return self._dimension_path(ent, builder)

        if t == "INSERT":
            return self._insert_path(ent, builder)

        if t in ("XLINE", "RAY"):
            return _nonempty(self._infinite_line(ent))

        return None

    # ------------------------------------------------------------ 特殊实体

    def _hatch_to_path(self, ent, builder: GeometryBuilder) -> QPainterPath:
        """HATCH 的**描边**部分：图案线，或（无图案时）边界轮廓。

        AutoCAD 里 HATCH 的边界不可见，只有图案线可见。早先这里无条件
        描边界，于是每个墙体填充外面多出一圈实线——快速路径按图案线画、
        慢路径按边界画，G1 的逐像素审计直接把这种分叉抓了出来。

        实心填充（`solid_fill=1`）在这里返回空路径：它由填充通道
        （`pipeline.emit_fill_into`）单独用画刷画，混进描边会变成
        「一圈实线 + 中间空着」。
        """
        from ezdxf.path import from_hatch_boundary_path

        path = QPainterPath()
        try:
            if ent.dxf.solid_fill:
                return path
            ocs = ent.ocs()
            elev = ent.dxf.elevation.z if ent.dxf.hasattr("elevation") else 0.0
            polys = []
            for bp in ent.paths:
                p = from_hatch_boundary_path(bp, ocs=ocs, elevation=elev)
                pts = [(v.x, v.y) for v in p.flattening(0.05)]
                if len(pts) >= 3:
                    polys.append(([q[0] for q in pts], [q[1] for q in pts]))
            if not polys:
                return path

            pat = getattr(ent, "pattern", None)
            if pat is not None and len(pat.lines):
                from .hatch import generate, pattern_definition

                defs = [pattern_definition(
                    pl.angle, (pl.base_point.x, pl.base_point.y),
                    (pl.offset.x, pl.offset.y), pl.dash_length_items)
                    for pl in pat.lines]
                for x0, y0, x1, y1 in generate(polys, defs):
                    path.moveTo(x0, y0)
                    path.lineTo(x1, y1)
                return path

            # 既非实心又没有图案定义：空填充，什么都不画（理由见
            # `fast_expand._hatch_into` 的对应分支）。
            return path
        except Exception:
            pass
        return path

    def _text_box(self, ent) -> QPainterPath | None:
        """文字包围盒占位。真实字形在 M3 处理。

        用与几何注册表一致的快速估算，保证渲染与索引的包围盒吻合。
        """
        from .aabb import fast_aabb

        box = fast_aabb(ent)
        if box is None:
            return None
        x0, y0, x1, y1 = box
        path = QPainterPath()
        path.addRect(x0, y0, max(x1 - x0, 1e-9), max(y1 - y0, 1e-9))
        return path

    def _infinite_line(self, ent) -> QPainterPath:
        """XLINE / RAY：按全图包围盒尺寸截断为有限线段。

        注意：DXF 属性名是 `unit_vector`（带下划线），不是 `unitvector`。
        """
        p = ent.dxf.start
        d = ent.dxf.get("unit_vector") or (1.0, 0.0, 0.0)
        xmin, ymin, xmax, ymax = self.bounds()
        span = max(xmax - xmin, ymax - ymin, 1.0) * 2.0
        dx, dy = float(d[0]), float(d[1])
        n = math.hypot(dx, dy) or 1.0
        dx, dy = dx / n, dy / n
        k0, k1 = (0.0, span) if ent.dxftype() == "RAY" else (-span, span)
        path = QPainterPath()
        path.moveTo(float(p[0]) + dx * k0, float(p[1]) + dy * k0)
        path.lineTo(float(p[0]) + dx * k1, float(p[1]) + dy * k1)
        return path

    def _dimension_path(self, ent, builder: GeometryBuilder) -> QPainterPath | None:
        """标注的**几何**部分：尺寸线、箭头、界线（不含文字）。

        文字必须**跳过**：`geom_to_path` 对 TEXT 返回包围盒占位矩形，
        而文字现在由 `text_layer.items_from_tree` 用 drawText 画。若两处
        都画，画面上就是「方框里套着数字」——标注区域会糊成一团，
        而 M3 的判据要求尺寸文字可读。
        """
        path = QPainterPath()
        try:
            for v in ent.virtual_entities():
                if v.dxftype() in ("TEXT", "MTEXT", "ATTRIB"):
                    continue
                sub = self.geom_to_path(v, builder)
                if sub is not None and not sub.isEmpty():
                    path.addPath(sub)
        except Exception:
            return self._text_box(ent)
        return _nonempty(path)

    def _insert_path(self, ent, builder: GeometryBuilder) -> QPainterPath | None:
        """块引用：递归展开为几何（含嵌套块）。文字同样跳过。

        跳过文字的理由与 `_dimension_path` 相同：块内文字由
        `items_from_tree` 走 drawText 通道，这里再画占位框就是重复。
        """
        path = QPainterPath()
        try:
            count = 0
            for v in ent.virtual_entities():
                count += 1
                if count > 50_000:
                    break
                if v.dxftype() in ("TEXT", "MTEXT", "ATTRIB"):
                    continue
                sub = self.geom_to_path(v, builder)
                if sub is not None and not sub.isEmpty():
                    path.addPath(sub)
        except Exception:
            return self._text_box(ent)
        return _nonempty(path)

    # ------------------------------------------------------------ 统计

    def stats(self) -> str:
        return (f"{len(self.registry)} 实体  {self.spatial.stats()}  "
                f"图层 {len(self.layers.names())}")


def _nonempty(path: QPainterPath | None) -> QPainterPath | None:
    """空 path 统一返回 None，便于调用方用 `if not p` 判定。"""
    if path is None or path.isEmpty():
        return None
    return path
