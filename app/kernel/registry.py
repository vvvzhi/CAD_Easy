"""几何注册表：句柄 ↔ 索引 ↔ 缓存属性。

ezdxf 的实体是 Python 对象，直接持有 20 万个对象的引用会拖慢一切。
这里用 numpy 数组存"轻量描述"，把实体对象留在 ezdxf 里按需取。

每个实体记录：
    handle      句柄字符串（唯一标识）
    aabb        世界包围盒
    layer       图层名（索引化）
    color       ACI 颜色（0=BYBLOCK, 256=BYLAYER）
    ltype       线型名（索引化）
    lineweight  线宽（-1=BYLAYER）
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


@dataclass(slots=True)
class EntityRecord:
    """单实体渲染所需的全部信息（不含几何）。"""

    handle: str
    dxftype: str
    layer: str
    color: int          # ACI，256 = BYLAYER
    ltype: str          # 线型名，"BYLAYER" 表示随层
    lineweight: int     # -1 = BYLAYER
    aabb: tuple[float, float, float, float]


class GeometryRegistry:
    """实体元数据的列式存储。

    设计要点：
        - 图层名、线型名等字符串用 intern table 索引化为 int，节省内存
        - 所有列用 numpy 数组，可直接参与向量化运算
        - handle → 行号 用 dict 映射（唯一必需的对象级索引）
    """

    def __init__(self) -> None:
        self._handles: list[str] = []
        self._index: dict[str, int] = {}

        self._aabb = np.zeros((0, 4), dtype=np.float64)
        #: 快速路径的列式表。绑定后 `aabb` 直接读它的列，**不再自带副本**。
        #: 早先这里在打开文件时把 `F.aabb` 复制一份，之后命令只改 `F.aabb`，
        #: 于是 registry 里的 AABB 永久停留在打开时的值：移动一个实体，
        #: 瓦片归属不变（`rebuild_rows` 用的是 `reg.aabb`），实体一旦移出
        #: 原瓦片就被裁剪框切掉——「移动后实体凭空消失」。
        self._fast = None
        self._layer_id = np.zeros(0, dtype=np.int32)
        self._color = np.zeros(0, dtype=np.int32)
        self._ltype_id = np.zeros(0, dtype=np.int32)
        self._lineweight = np.zeros(0, dtype=np.int32)
        self._dxftype = np.zeros(0, dtype=np.int8)

        self._layer_names: list[str] = []
        self._layer_map: dict[str, int] = {}
        self._ltype_names: list[str] = []
        self._ltype_map: dict[str, int] = {}

        self._dxftype_names: list[str] = []
        self._dxftype_map: dict[str, int] = {}

    # ------------------------------------------------------------ 索引化

    def layer_id(self, name: str) -> int:
        i = self._layer_map.get(name)
        if i is None:
            i = len(self._layer_names)
            self._layer_names.append(name)
            self._layer_map[name] = i
        return i

    def ltype_id(self, name: str) -> int:
        i = self._ltype_map.get(name)
        if i is None:
            i = len(self._ltype_names)
            self._ltype_names.append(name)
            self._ltype_map[name] = i
        return i

    def dxftype_id(self, name: str) -> int:
        i = self._dxftype_map.get(name)
        if i is None:
            i = len(self._dxftype_names)
            if i > 127:
                i = 127   # int8 上限，超出归为"其它"
            else:
                self._dxftype_names.append(name)
                self._dxftype_map[name] = i
        return i

    # ------------------------------------------------------------ 填充

    def reset(self) -> None:
        self.__init__()

    def add(self, rec: EntityRecord) -> int:
        row = len(self._handles)
        if len(self._aabb) <= row:
            self._grow(row + 1)
        self._handles.append(rec.handle)
        self._index[rec.handle] = row
        self._aabb[row] = rec.aabb
        self._layer_id[row] = self.layer_id(rec.layer)
        self._color[row] = rec.color
        self._ltype_id[row] = self.ltype_id(rec.ltype)
        self._lineweight[row] = rec.lineweight
        self._dxftype[row] = self.dxftype_id(rec.dxftype)
        return row

    def add_many(self, recs: list[EntityRecord]) -> np.ndarray:
        n = len(recs)
        if n == 0:
            return np.zeros(0, dtype=np.int32)
        base = len(self._handles)
        need = base + n
        if len(self._aabb) < need:
            self._grow(need)
        for k, rec in enumerate(recs):
            row = base + k
            self._handles.append(rec.handle)
            self._index[rec.handle] = row
            self._aabb[row] = rec.aabb
            self._layer_id[row] = self.layer_id(rec.layer)
            self._color[row] = rec.color
            self._ltype_id[row] = self.ltype_id(rec.ltype)
            self._lineweight[row] = rec.lineweight
            self._dxftype[row] = self.dxftype_id(rec.dxftype)
        return np.arange(base, need, dtype=np.int32)

    def _grow(self, need: int) -> None:
        cap = max(need, max(64, len(self._aabb) * 2))
        def grow(arr, dtype):
            out = np.zeros((cap,) + arr.shape[1:], dtype=dtype)
            out[:len(arr)] = arr
            return out
        self._aabb = grow(self._aabb, np.float64)
        self._layer_id = grow(self._layer_id, np.int32)
        self._color = grow(self._color, np.int32)
        self._ltype_id = grow(self._ltype_id, np.int32)
        self._lineweight = grow(self._lineweight, np.int32)
        self._dxftype = grow(self._dxftype, np.int8)

    # ------------------------------------------------------------ 访问

    def __len__(self) -> int:
        return len(self._handles)

    def row_of(self, handle: str) -> int:
        return self._index.get(handle, -1)

    def handle_of(self, row: int) -> str:
        return self._handles[row]

    @property
    def aabb(self) -> np.ndarray:
        f = self._fast
        if f is not None:
            return f.aabb[:len(self._handles)]
        return self._aabb[:len(self._handles)]

    def bind_fast(self, F) -> None:
        """把 AABB 列指向快速表（打开文件时调用）。

        绑定而不是复制：`Document.fast` 是**唯一**的几何真相，命令层只改
        它。复制一份会让「编辑后的 AABB」只存在于一边，而渲染读的是另一
        边——症状是移动/缩放后瓦片归属不更新，实体移出原瓦片即被裁掉。
        """
        self._fast = F

    @property
    def layer_ids(self) -> np.ndarray:
        return self._layer_id[:len(self._handles)]

    @property
    def colors(self) -> np.ndarray:
        return self._color[:len(self._handles)]

    @property
    def ltype_ids(self) -> np.ndarray:
        return self._ltype_id[:len(self._handles)]

    @property
    def lineweights(self) -> np.ndarray:
        return self._lineweight[:len(self._handles)]

    @property
    def dxftypes(self) -> np.ndarray:
        return self._dxftype[:len(self._handles)]

    def layer_name(self, lid: int) -> str:
        return self._layer_names[lid] if 0 <= lid < len(self._layer_names) else "0"

    def ltype_name(self, lid: int) -> str:
        return self._ltype_names[lid] if 0 <= lid < len(self._ltype_names) else "CONTINUOUS"

    def layer_names(self) -> list[str]:
        return list(self._layer_names)

    def bounds(self) -> tuple[float, float, float, float]:
        """全图包围盒。"""
        a = self.aabb
        if len(a) == 0:
            return (0.0, 0.0, 1.0, 1.0)
        return (float(a[:, 0].min()), float(a[:, 1].min()),
                float(a[:, 2].max()), float(a[:, 3].max()))
