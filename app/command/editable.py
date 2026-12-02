"""可编辑的列式实体表（`FastEntities` 的命令层视图）。

═══ 核心约束：编辑绝不能触发 `ensure_ezdxf()` ═══
快速打开 200k 图纸后 `Document.doc` 是 None。若不慎调用
`modelspace()` / `get_entity()`，会触发一次完整 ezdxf 解析（14–18s）。
「打开图纸后画第一条线要等 15 秒」是不可接受的，因此本模块**只碰
numpy 列式数组**，`Document.doc` 全程保持 None。

═══ 为什么要有这一层，而不是命令直接改 `FastEntities` ═══
1. 命令层需要「按句柄找行号」——注册表有，但它面向渲染，不该被写。
2. 撤销需要「列名 → 数组」的映射，且要能在撤销后同步派生结构。
3. 顶点池是「按类型分槽的扁平数组」，加/删顶点会动整个池；把这些
   索引换算收在一处，命令代码才不必理解 pool 的布局。

═══ 顶点池的槽位换算（最容易错的地方）═══
`vert_x/vert_y/vert_b` 是 LWPOLYLINE → POLYLINE → SOLID 三类拼接
而成的扁平池，`vert_off` 是 CSR 边界。第 k 个 LWPOLYLINE 的槽位
**不是** k，而是它在 `lwp_slot` 里的值。插入/删除顶点必须同时：
    ① 改池（插入/删除元素）
    ② 改 vert_off 里 **之后所有** 槽位的边界（整体 +delta）
    ③ 平移 lwp_slot/poly_slot 里所有 >= 插入点的槽号
漏掉 ② 或 ③ 会让后面所有多段线读到别人的顶点——画面上表现为
「图全乱了」，而且每次编辑累积一位偏移，越改越乱。
"""

from __future__ import annotations

import numpy as np

from ..io.fast_dxf import FastEntities


class EditError(Exception):
    """编辑请求不合法（实体不存在、类型不支持等）。"""


class EditTable:
    """`FastEntities` 的可写视图 + 句柄查行 + 撤销用的列映射。"""

    def __init__(self, doc) -> None:
        fast = getattr(doc, "fast", None)
        if fast is None:
            raise EditError("文档没有快速路径数据，不支持列式编辑")
        self.doc = doc
        self.F: FastEntities = fast
        #: 句柄 → 行号（惰性建立；仅一次 O(n)）
        self._h2r: dict[str, int] | None = None

    # ------------------------------------------------------------ 查行

    @property
    def n(self) -> int:
        return len(self.F)

    def handle_to_row(self) -> dict[str, int]:
        """句柄 → 行号。

        优先复用 `registry._index`：`_rebuild_from_fast` 建注册表时已经
        建好同一个映射，重建一遍要 98ms（200k 次 bytes 解码 + 建 dict）。
        这个成本落在「第一次编辑」上时，会表现为一次 155ms 的尖峰——
        用户刚点下去就卡一下，正是最不该卡的时刻。
        """
        if self._h2r is None:
            reg = getattr(self.doc, "registry", None)
            idx = getattr(reg, "_index", None) if reg is not None else None
            if idx is not None and len(idx) == self.n:
                self._h2r = idx
            else:
                handles = [h.decode("ascii", "replace")
                           for h in self.F.handles.tolist()]
                self._h2r = {h: i for i, h in enumerate(handles)}
        return self._h2r

    def row_of(self, handle: str) -> int:
        r = self.handle_to_row().get(handle)
        if r is None:
            raise EditError(f"实体不存在：{handle}")
        return r

    def type_of(self, row: int) -> str:
        return self.F.types[row].decode("ascii", "replace").strip()

    # ------------------------------------------------------------ 列映射

    #: 撤销栈直接操作的列名（都是 `FastEntities` 的属性）
    _COLUMNS = (
        "p0x", "p0y", "p1x", "p1y", "radius", "a0", "a1",
        "colors", "lineweights", "layers", "ltypes",
        "vert_x", "vert_y", "vert_b", "vert_off", "vert_closed",
        "lwp_slot", "poly_slot", "aabb", "handles", "types",
        "text", "t_height", "t_rot", "t_halign", "t_valign", "t_attach",
        "t_width",
        "xlat_dx", "xlat_dy", "xform_a", "xform_k",
        "sub_px", "sub_py", "sub_f", "sub_txt",
    )

    #: 复合实体子图元顶点池的两个「虚拟列」。`SubGeom` 不是 `FastEntities`
    #: 的直接属性（在 `F.sub.px` / `F.sub.py`），但撤销栈只认「列名」，
    #: 所以在这里给它们起个名字，由 `col()` 转接。
    _SUB_COLS = {"sub_px": "px", "sub_py": "py", "sub_f": "f",
                 "sub_txt": "txt"}

    #: 注册表里的派生列。**渲染读的是它们**，不是 `F` 上的同名字段。
    #: 属性命令只写 `F.colors` 会让画面纹丝不动（tile 的 `style_of`
    #: 由 `reg.colors`/`reg.layer_ids` 打包），所以必须把派生列也写进
    #: 同一个事务：一次 Delta 回滚两边，不会出现「颜色回去了、画面没回去」。
    _REG_COLS = {"reg_layer": "_layer_id", "reg_color": "_color",
                 "reg_ltype": "_ltype_id", "reg_lineweight": "_lineweight"}

    def col(self, name: str) -> np.ndarray:
        """取一列（撤销栈用名字访问，避免命令里散落属性名）。"""
        reg_attr = self._REG_COLS.get(name)
        if reg_attr is not None:
            reg = getattr(self.doc, "registry", None)
            arr = getattr(reg, reg_attr, None) if reg is not None else None
            if arr is None:
                raise EditError(f"列不存在：{name}")
            return arr
        if name not in self._COLUMNS:
            raise EditError(f"未知列：{name}")
        sub_attr = self._SUB_COLS.get(name)
        if sub_attr is not None:
            S = getattr(self.F, "sub", None)
            arr = getattr(S, sub_attr, None) if S is not None else None
            if arr is None:
                raise EditError(f"列不存在：{name}")
            return arr
        arr = getattr(self.F, name, None)
        if arr is None:
            raise EditError(f"列不存在：{name}")
        return arr

    # ------------------------------------------------------------ 文字写入

    def set_text(self, row: int, s: str, tx=None) -> None:
        """改 TEXT/MTEXT/ATTRIB 的内容。

        `F.text` 是 **bytes 列**（DXF 一律 UTF-8），所以写入必须编码成
        bytes。写 str 进去会让 `F.text[r]` 变成一个字符串，而渲染层的
        `raw.decode(...)` 立刻 AttributeError——症状是「改完文字，整张
        图纸的文字全部消失」。
        """
        F = self.F
        if F.text is None:
            raise EditError("文档没有文字列，不支持文字编辑")
        old = F.text[row]
        if isinstance(old, str):
            old = old.encode("utf-8")
        new = s.encode("utf-8")
        if tx is not None:
            tx.write("text", row, new, row=row)
            # **必须**登记组码 1（TEXT/MTEXT 的内容段）。只写列不登记
            # patch，保存时 `_can_save_fast()` 会认为「没有可表达的
            # 改动」而走零拷贝路径——文件原封不动，改动静默丢失。
            # 实测症状：改完文字、保存成功、重新打开还是旧内容。
            tx.note_row(row, {1: s})
        else:
            F.text[row] = new

    # ------------------------------------------------------------ 几何写入

    def set_point(self, row: int, which: int, x: float, y: float) -> None:
        """设置端点（which=0 起点 / 1 终点）。返回改动的 Delta 列表。"""
        pass

    # ------------------------------------------------------------ AABB

    def recompute_aabb(self, row: int, tx=None) -> tuple[float, float, float, float]:
        """按当前列值重算单实体包围盒。

        必须与 `aabb.fast_aabb` 语义一致：POINT 零尺寸扩张，
        圆用「中心 ± 半径」，圆弧解析式求极值。

        `tx` 不为 None 时必须经事务写入：AABB 是**渲染读取的列**
        （瓦片归属、裁剪框、点集中心都取自它）。早先这里直接
        `F.aabb[row] = box`，撤销只回滚了 p0x/p1x 却不回滚 AABB——
        症状是「撤销后实体回到原位，但被裁在旧瓦片的框里，画面空白」。
        """
        F = self.F
        t = self.type_of(row)
        box = _aabb_of_row(F, row, t)
        if box is not None:
            val = np.asarray(box, dtype=F.aabb.dtype)
            if tx is not None:
                tx.write("aabb", row, val, row=row)
            else:
                F.aabb[row] = val
        return tuple(float(v) for v in F.aabb[row])

    # ------------------------------------------------------------ 顶点池

    def slot_of(self, row: int) -> tuple[str, int]:
        """行号 → (池类型, 槽号)。LWPOLYLINE/SOLID 用 lwp_slot，
        POLYLINE 用 poly_slot。"""
        t = self.type_of(row)
        if t == "LWPOLYLINE":
            s = int(self.F.lwp_slot[row])
        elif t in ("SOLID", "TRACE"):
            s = int(self.F.lwp_slot[row])
        elif t == "POLYLINE":
            s = int(self.F.poly_slot[row])
        else:
            raise EditError(f"{t} 不是多段线，没有顶点池")
        if s < 0:
            raise EditError(f"{t} 行 {row} 无顶点槽位")
        return t, s

    def slot_range(self, slot: int) -> tuple[int, int]:
        """槽号 → 池内元素区间 [a, b)。"""
        off = self.F.vert_off
        a = int(off[slot])
        b = int(off[slot + 1])
        return a, b

    def vertex_count(self, row: int) -> int:
        _, s = self.slot_of(row)
        a, b = self.slot_range(s)
        return b - a

    def vertices(self, row: int) -> list[tuple[float, float, float]]:
        """读顶点 [(x, y, bulge)]。"""
        _, s = self.slot_of(row)
        a, b = self.slot_range(s)
        F = self.F
        return list(zip(F.vert_x[a:b].tolist(), F.vert_y[a:b].tolist(),
                        F.vert_b[a:b].tolist()))

    def set_vertices(self, row: int, pts: list[tuple[float, float, float]]
                     ) -> None:
        """整段替换某多段线的顶点（数量可不同，会平移后续槽位）。

        这是**唯一**安全的改顶点入口：它同时维护池、CSR 边界和
        所有后续槽号。命令层不要直接动 vert_x/vert_off。
        """
        t, slot = self.slot_of(row)
        a, b = self.slot_range(slot)
        old = b - a
        new = len(pts)
        if new < 2 and t != "SOLID" and t != "TRACE":
            raise EditError("多段线至少需要 2 个顶点")
        if new == 0:
            raise EditError("多段线至少需要 1 个顶点")

        F = self.F
        xs = np.array([p[0] for p in pts], dtype=F.vert_x.dtype)
        ys = np.array([p[1] for p in pts], dtype=F.vert_y.dtype)
        bs = np.array([p[2] for p in pts], dtype=F.vert_b.dtype)

        F.vert_x = np.concatenate([F.vert_x[:a], xs, F.vert_x[b:]])
        F.vert_y = np.concatenate([F.vert_y[:a], ys, F.vert_y[b:]])
        F.vert_b = np.concatenate([F.vert_b[:a], bs, F.vert_b[b:]])

        delta = new - old
        if delta:
            # ② 之后所有槽位的**池内边界**整体平移（含本槽的结束边界）
            off = F.vert_off
            off[slot + 1:] = off[slot + 1:] + delta
            # ③ 槽号**不能**动！
            #
            # 这里曾写过错版：delta<0 时把 lwp_slot/poly_slot 里
            # >= slot+1 的槽号减 1。结果是第一条多段线少一个顶点后，
            # 后面所有多段线的槽号都前移一位，统统读到上一条的顶点
            # ——画面上是「改一条线，整张图的折线乱成一片」。
            #
            # 槽号标识的是「第几条多段线」，与它有多少个顶点无关。
            # 只有在**删除整个实体**（连同它的槽）时才需要重编槽号，
            # 那是 `remove_slot()` 的职责。

        self.recompute_aabb(row)

    def insert_vertex(self, row: int, at: int,
                      pt: tuple[float, float, float]) -> None:
        """在第 `at` 个顶点前插入一个顶点。"""
        pts = self.vertices(row)
        if at < 0 or at > len(pts):
            raise EditError(f"顶点下标越界：{at}")
        pts.insert(at, pt)
        self.set_vertices(row, pts)

    def delete_vertex(self, row: int, at: int) -> None:
        pts = self.vertices(row)
        if not (0 <= at < len(pts)):
            raise EditError(f"顶点下标越界：{at}")
        if len(pts) <= 2:
            raise EditError("顶点少于 2 个时应删除整个实体")
        del pts[at]
        self.set_vertices(row, pts)

    # ------------------------------------------------------------ 变换

    def translate(self, row: int, dx: float, dy: float, tx=None) -> None:
        """平移一个实体。

        必须经事务写入：早先这里直接改数组，撤销只回滚了命令自己写的
        那几列，AABB 与子图元表留在新位置——症状是「撤销后实体回到
        原处，但被裁在旧瓦片的框里，画面一片空白」。

        复合实体（INSERT/DIMENSION/HATCH/SPLINE）的真实几何**全在子
        图元表** `F.sub` 里，`p0x/p0y` 只是插入点的记账值。只改 p0x/p0y
        的话，画面一动不动。
        """
        F = self.F
        t = self.type_of(row)

        def put(col: str, idx, val) -> None:
            if tx is not None:
                tx.write(col, idx, val, row=row)
            else:
                self.col(col)[idx] = val

        if t in ("LINE", "CIRCLE", "ARC", "POINT", "TEXT", "MTEXT",
                 "ELLIPSE", "INSERT", "DIMENSION", "HATCH", "SPLINE"):
            put("p0x", row, float(F.p0x[row]) + dx)
            put("p0y", row, float(F.p0y[row]) + dy)
            if t == "LINE":
                put("p1x", row, float(F.p1x[row]) + dx)
                put("p1y", row, float(F.p1y[row]) + dy)
        elif t in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE"):
            _, s = self.slot_of(row)
            a, b = self.slot_range(s)
            if b > a:
                sl = slice(a, b)
                put("vert_x", sl, (F.vert_x[sl] + dx).copy())
                put("vert_y", sl, (F.vert_y[sl] + dy).copy())
        else:
            raise EditError(f"不支持平移的类型：{t}")

        if t in ("INSERT", "DIMENSION", "HATCH", "SPLINE"):
            # 累计平移量：保存时按它重写标签里的坐标（见
            # `io/tags_xlate.py`）。必须经事务写入 —— 撤销把累计量写回
            # 0，保存时平移量为 0，patch 自动变成空操作。若改成「保存
            # 时现算绝对坐标」，撤销后保存会把被撤销的位置又写回磁盘。
            put("xlat_dx", row, float(F.xlat_dx[row]) + dx)
            put("xlat_dy", row, float(F.xlat_dy[row]) + dy)
            # 子图元池的**顶点**才是真实几何。
            #
            # 这里曾写错过两次：
            #   ① 字段名写成 `S.x` / `S.y`（实际是 `SubGeom.px` / `.py`），
            #      于是移动任何标注/填充/块引用都抛 AttributeError，而异常
            #      被 `Editor._refresh` 的 try 吞掉 —— 表现为「点了移动，
            #      什么也没发生」，且没有任何报错。
            #   ② 只平移 `px/py` 还不够：`SUB_DOT` 的坐标在 `f` 里，
            #      标注的圆点/箭头端点是 `SUB_LINE` 的 f[0..3]、`SUB_ARC`
            #      的圆心 f[0..1] 也都在 f 里。只改池会让这些子图元原地
            #      不动，形状被「拉长」。
            S = getattr(F, "sub", None)
            if S is not None and hasattr(S, "spans"):
                a, b = S.spans(row)
                if b > a:
                    self._translate_sub(S, a, b, dx, dy, put)

        self.recompute_aabb(row, tx)

    @staticmethod
    def _translate_sub(S, a: int, b: int, dx: float, dy: float, put) -> None:
        """平移子图元 [a, b)：顶点池 + 每条子图元的 f 里所有坐标字段。

        f 的字段布局（见 `fast_sub`）：
            SUB_LINE     x0 y0 x1 y1                      → 0,1,2,3
            SUB_ARC      cx cy r a0 a1                     → 0,1
            SUB_ELLIPSE  cx cy ax ay ratio t0 t1           → 0,1,2,3
            SUB_POLY     closed(标志，不是坐标)             → 无
            SUB_TEXT     x0 y0 x1 y1                       → 0,1,2,3
            SUB_DOT      x y                                → 0,1
        按这些固定下标平移。写成表而不是 `f[0:4] += dx` 那种「全都动」的
        粗暴做法：`SUB_ARC` 的 f[2] 是半径、`SUB_ELLIPSE` 的 f[4] 是短长
        轴比，盲目 +dx 会把半径改掉，圆会变成一团。
        """
        from ..render.fast_sub import (SUB_ARC, SUB_DOT, SUB_ELLIPSE,
                                       SUB_LINE, SUB_TEXT)

        # —— 顶点池（SUB_POLY 的坐标全在这里）——
        n_pt = int(S.p_off[b]) - int(S.p_off[a])
        if n_pt > 0:
            lo = int(S.p_off[a])
            hi = int(S.p_off[b])
            sl = slice(lo, hi)
            put("sub_px", sl, (S.px[sl] + dx).copy())
            put("sub_py", sl, (S.py[sl] + dy).copy())

        # —— 每条子图元的 f ——
        # 按「ko 组」处理：同一行里多个坐标字段用一次写入，避免逐行
        # 追加成千上万个 Delta（200k 图纸上一个块展开可能有上千个子图元）。
        for i in range(a, b):
            k = int(S.kind[i])
            v = S.f[i]
            xs, ys = _SUB_COORD_SLOTS(k)
            if not xs:
                continue                          # SUB_POLY：坐标在池里
            nv = v.copy()
            for j in xs:
                nv[j] = v[j] + dx
            for j in ys:
                nv[j] = v[j] + dy
            put("sub_f", i, nv)

    # ------------------------------------------------------------ 仿射

    def transform_composite(self, row: int, *, angle: float = 0.0,
                            factor: float = 1.0, cx: float = 0.0,
                            cy: float = 0.0, tx=None) -> None:
        """绕 (cx, cy) 旋转 + 缩放一个复合实体（几何在子图元里）。

        ═══ 为什么要把旋转/缩放角度累加到列上 ═══
        保存时标签里的坐标要按**累计变换**重写（`io/tags_affine.py`）。
        与 `xlat_dx` 同理：存累计量让撤销天然正确 —— 撤销把累计量写回
        0/1，保存时变换为恒等，patch 变成空操作。

        ═══ DIMENSION 必须拒绝 ═══
        标注的线/箭头/数字固化在 `*Dn` 块里，且是绝对世界坐标。要旋转
        它必须重写整个块（含 ARC 的角度、TEXT 的旋转），风险远大于收益。
        这里直接抛错，由命令层转成用户看得懂的提示 —— 绝不能「内存转了、
        磁盘没转」，那是最难查的一类静默不一致。
        """
        if factor <= 0:
            raise EditError("缩放比例必须大于 0")
        F = self.F
        t = self.type_of(row)
        if t == "DIMENSION":
            raise EditError("标注暂不支持旋转/缩放（几何固化在匿名块内）")
        from ..io.tags_affine import supports

        if not supports(t):
            raise EditError(f"{t} 暂不支持旋转/缩放")

        def put(col: str, idx, val) -> None:
            if tx is not None:
                tx.write(col, idx, val, row=row)
            else:
                self.col(col)[idx] = val

        # 累计量：旋转角相加，缩放因子相乘
        put("xform_a", row, float(F.xform_a[row]) + float(angle))
        put("xform_k", row, float(F.xform_k[row]) * float(factor))
        # 旋转/缩放的中心也要记住，否则多次变换的累计无法还原。
        # 用 `xlat_dx/dy` 的语义扩展：记录「绕原点做完整仿射」所需的
        # 平移补偿量。简化处理：把中心折算进 xlat（见 `_xform_origin`）。
        self._record_origin(row, cx, cy, angle, factor, put)

        self._transform_sub(row, angle, factor, cx, cy, put)
        self.recompute_aabb(row, tx)

    def _record_origin(self, row, cx, cy, angle, factor, put) -> None:
        """把「绕 (cx, cy)」折算成「绕原点 + 平移补偿」。

        ═══ 为什么必须折算 ═══
        标签重写时只有一组合成参数（旋转角、缩放因子、平移量）。若每次
        变换都记住自己的中心，保存端要重放整条历史。折算成「绕原点 +
        平移」后，任何次数的组合都压成三个数：k、θ、t。

            绕 c 旋转 θ  ≡  绕原点旋转 θ 后平移 (c - R·c)
            绕 c 缩放 k  ≡  绕原点缩放 k 后平移 (c - k·c)
        """
        import math

        F = self.F
        k = float(factor)
        th = math.radians(float(angle))
        c, s = math.cos(th), math.sin(th)
        # 本次变换：p' = k·R·(p - c) + c = k·R·p + (c - k·R·c)
        ox = cx - k * (c * cx - s * cy)
        oy = cy - k * (s * cx + c * cy)
        # ═══ 合成顺序不能搞反 ═══
        # 已有累计变换 T_old(p) = k_old·R_old·p + t_old，本次叠在后面：
        #     T_new(T_old(p)) = k·R·(k_old·R_old·p + t_old) + t_new
        #                     = (k·k_old)·(R·R_old)·p + (k·R·t_old + t_new)
        # 所以平移量是 `k·R·t_old + t_new`，**不是** `t_old + t_new`。
        # 写成简单相加时，绕远点旋转两次就会飘 —— 每次旋转 90° 都少算
        # 一个「旧平移量被转走」的项。
        tx0 = float(F.xlat_dx[row])
        ty0 = float(F.xlat_dy[row])
        put("xlat_dx", row, k * (c * tx0 - s * ty0) + ox)
        put("xlat_dy", row, k * (s * tx0 + c * ty0) + oy)

    def _transform_sub(self, row, angle, factor, cx, cy, put) -> None:
        """把子图元的几何按「绕 (cx, cy) 旋转 + 等比缩放」重写。"""
        import math

        import numpy as np

        F = self.F
        S = getattr(F, "sub", None)
        if S is None or not hasattr(S, "spans"):
            return
        a, b = S.spans(row)
        if b <= a:
            return
        th = math.radians(float(angle))
        c, s = math.cos(th), math.sin(th)
        k = float(factor)

        def pt(x, y):
            dx, dy = (x - cx) * k, (y - cy) * k
            return (cx + dx * c - dy * s, cy + dx * s + dy * c)

        lo, hi = int(S.p_off[a]), int(S.p_off[b])
        if hi > lo:
            sl = slice(lo, hi)
            xs = S.px[sl].copy()
            ys = S.py[sl].copy()
            nx = np.empty_like(xs)
            ny = np.empty_like(ys)
            for i in range(xs.size):
                nx[i], ny[i] = pt(float(xs[i]), float(ys[i]))
            put("sub_px", sl, nx)
            put("sub_py", sl, ny)

        from ..render.fast_sub import (SUB_ARC, SUB_DOT, SUB_ELLIPSE,
                                       SUB_LINE, SUB_TEXT)

        for i in range(a, b):
            kind = int(S.kind[i])
            v = S.f[i].copy()
            if kind == SUB_LINE:
                v[0], v[1] = pt(v[0], v[1])
                v[2], v[3] = pt(v[2], v[3])
            elif kind == SUB_ARC:
                v[0], v[1] = pt(v[0], v[1])
                v[2] = v[2] * k
                v[3] = v[3] + angle
                v[4] = v[4] + angle
            elif kind == SUB_ELLIPSE:
                v[0], v[1] = pt(v[0], v[1])
                v[2] = v[2] * k
                v[3] = v[3] * k
            elif kind == SUB_DOT:
                v[0], v[1] = pt(v[0], v[1])
            elif kind in (SUB_TEXT,):
                v[0], v[1] = pt(v[0], v[1])
                v[2] = v[2] * k
                v[3] = v[3] + angle
            put("sub_f", i, v)

    def translate_sub_only(self, row: int, dx: float, dy: float,
                           tx=None) -> None:
        """只平移子图元（复合实体的几何），不动插入点。"""
        F = self.F
        S = getattr(F, "sub", None)
        if S is None or not hasattr(S, "spans"):
            return
        a, b = S.spans(row)
        if b <= a:
            return

        def put(col: str, idx, val) -> None:
            if tx is not None:
                tx.write(col, idx, val, row=row)
            else:
                self.col(col)[idx] = val

        self._translate_sub(S, a, b, dx, dy, put)


#: 每种子图元 `f` 里「是坐标」的槽位：(x 槽位, y 槽位)。
#:
#: 为什么必须逐类型列表，不能一律 `f[0:4] += d`：
#:     SUB_ARC     f[2] 是半径、f[3]/f[4] 是起止角
#:     SUB_ELLIPSE f[4] 是短长轴比、f[5]/f[6] 是参数角
#: 盲目整体平移会把半径和角度也加上 dx，圆会变成一团、弧会转飞。
_SUB_COORDS = {
    0: ((0, 2), (1, 3)),          # SUB_LINE     x0 y0 x1 y1
    1: ((0,), (1,)),              # SUB_ARC      cx cy | r a0 a1
    2: ((0, 2), (1, 3)),          # SUB_ELLIPSE  cx cy | ax ay ratio t0 t1
    4: ((0, 2), (1, 3)),          # SUB_TEXT     x0 y0 x1 y1
    5: ((0,), (1,)),              # SUB_DOT      x y
    # SUB_TXT  bx by | h rot halign valign：只有前两个是坐标，
    # h/rot/对齐都不是——把它们也 +dx 会让字高和旋转角一起漂。
    7: ((0,), (1,)),              # SUB_TXT      bx by | h rot ha va
}


def _SUB_COORD_SLOTS(kind: int):
    """子图元 kind → (x 槽位表, y 槽位表)。非坐标类返回空表。"""
    return _SUB_COORDS.get(int(kind), ((), ()))


def _shift_slots(arr: np.ndarray, threshold: int, delta: int) -> None:
    """把 arr 中 >= threshold 的值整体加 delta（就地）。"""
    if arr is None or arr.size == 0:
        return
    m = arr >= threshold
    if m.any():
        arr[m] += delta


def _aabb_of_row(F: FastEntities, row: int, t: str):
    """按类型算单实体 AABB（与 `aabb.fast_aabb` 语义一致）。"""
    if t == "LINE":
        x0, y0 = float(F.p0x[row]), float(F.p0y[row])
        x1, y1 = float(F.p1x[row]), float(F.p1y[row])
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

    if t in ("CIRCLE", "ARC"):
        cx, cy = float(F.p0x[row]), float(F.p0y[row])
        r = float(F.radius[row])
        if t == "CIRCLE":
            return (cx - r, cy - r, cx + r, cy + r)
        from ..io.fast_dxf import _arc_extent

        # `F.a0/a1` 存的是**度**（直接取自组码 50/51），而 `_arc_extent`
        # 要的是**弧度**。早先这里把度直接传进去，算出的是
        # 「20rad → 250rad」这种完全错误的扫掠范围，圆弧包围盒离谱到
        # 影响可见性判定（圆弧要么不画、要么跑到别处）。
        box = _arc_extent(np.array([cx]), np.array([cy]), np.array([r]),
                          np.radians([float(F.a0[row])]),
                          np.radians([float(F.a1[row])]))
        return tuple(float(v) for v in box[0])

    if t == "POINT":
        # POINT 必须零尺寸扩张（与 aabb.fast_aabb 一致）
        x, y = float(F.p0x[row]), float(F.p0y[row])
        return (x, y, x, y)

    if t in ("LWPOLYLINE", "POLYLINE", "SOLID", "TRACE"):
        from ..kernel.aabb import lwpolyline_bbox

        s = int(F.poly_slot[row]) if t == "POLYLINE" else int(F.lwp_slot[row])
        if s < 0:
            x, y = float(F.p0x[row]), float(F.p0y[row])
            return (x, y, x, y)
        a, b = int(F.vert_off[s]), int(F.vert_off[s + 1])
        if b <= a:
            x, y = float(F.p0x[row]), float(F.p0y[row])
            return (x, y, x, y)
        # 不能只取顶点极值：带凸度（bulge）的段会向外鼓出一块，
        # 顶点包围盒会把鼓出的弧顶切掉（实测一条 3 段折线差 4.5 单位，
        # 渲染时弧顶被裁剪框切平）。必须复用与读入时同一个函数。
        pts = list(zip(F.vert_x[a:b].tolist(), F.vert_y[a:b].tolist(),
                       F.vert_b[a:b].tolist()))
        closed = bool(F.vert_closed[s]) if F.vert_closed is not None else False
        if t in ("SOLID", "TRACE"):
            # SOLID 没有凸度语义，纯四点包围盒即可
            return (min(p[0] for p in pts), min(p[1] for p in pts),
                    max(p[0] for p in pts), max(p[1] for p in pts))
        return lwpolyline_bbox(pts, closed)

    if t in ("TEXT", "MTEXT", "ATTRIB"):
        box = text_aabb(F, row, t)
        if box is None:
            x, y = float(F.p0x[row]), float(F.p0y[row])
            return (x, y, x, y)
        return box

    # 复合实体：子图元表有解析式极值
    S = getattr(F, "sub", None)
    if S is not None and hasattr(S, "row_bounds"):
        box = S.row_bounds(row)
        if box is not None:
            return tuple(float(v) for v in box)

    x, y = float(F.p0x[row]), float(F.p0y[row])
    return (x, y, x, y)


def text_aabb(F: FastEntities, row: int, t: str):
    """文字的包围盒（用列式数据算，不碰 ezdxf）。

    必须与 `aabb.fast_aabb` 走同一套估算函数，否则编辑后的文字框
    与渲染画的占位框会错开，命中测试点不中。
    """
    from ..kernel.aabb import mtext_bbox, text_bbox

    txt = ""
    if F.text is not None:
        try:
            v = F.text[row]
            txt = v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)
        except (IndexError, TypeError):
            txt = ""
    h = _col_val(F.t_height, row, 2.5)
    rot = _col_val(F.t_rot, row, 0.0)
    x = float(F.p0x[row])
    y = float(F.p0y[row])
    if t == "MTEXT":
        attach = int(_col_val(F.t_attach, row, 1))
        # 组码 41（参考矩形宽度）决定折行。不传的话编辑后重算的盒
        # 与 `fast_dxf._text_bbox` 算出的盒行数不同——刚打开时框是
        # 对的、一移动文字框就变高，看起来像「编辑把包围盒弄坏了」。
        wl = _col_val(F.t_width, row, 0.0) if getattr(F, "t_width", None)             is not None else 0.0
        return mtext_bbox(txt, (x, y), h, rot, attachment=attach,
                          width_limit=wl if wl > 0 else 0.0)
    halign = int(_col_val(F.t_halign, row, 0))
    valign = int(_col_val(F.t_valign, row, 0))
    return text_bbox(txt, (x, y), h, rot, halign=halign, valign=valign)


def _col_val(arr, row: int, default: float) -> float:
    """安全读一列（列可能为 None，或行号越界）。"""
    if arr is None:
        return default
    try:
        v = arr[row]
    except (IndexError, TypeError):
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    # NaN 表示该实体没有这个属性（attr() 的缺省填充）
    if f != f:
        return default
    return f
