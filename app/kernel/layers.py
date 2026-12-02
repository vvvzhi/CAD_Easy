"""图层表封装：开关、冻结、锁定、颜色、线型、线宽。

只做"查询与解析"——真正修改走命令层（command/props.py）。
"""

from __future__ import annotations

from dataclasses import dataclass

from .. import config


@dataclass
class LayerState:
    """图层的可见性与样式快照。"""

    name: str
    color: int = 7                 # ACI
    true_color: tuple[int, int, int] | None = None
    linetype: str = "CONTINUOUS"
    lineweight: int = -3           # -3 = DEFAULT
    on: bool = True                # 开关（关闭不显示）
    frozen: bool = False           # 冻结（不显示、不参与重生成）
    locked: bool = False           # 锁定（可见、不可编辑）
    plot: bool = True              # 是否打印

    @property
    def visible(self) -> bool:
        return self.on and not self.frozen

    @property
    def editable(self) -> bool:
        return self.visible and not self.locked


class LayerTable:
    """图层名 → LayerState。"""

    def __init__(self) -> None:
        self._layers: dict[str, LayerState] = {}
        self._current: str = "0"
        #: 可见性/样式版本号。**任何**影响绘制的图层字段变化都必须递增，
        #: 凡是以它为缓存键的（`select._visible_rows`、渲染的光栅有效性）
        #: 都靠它失效。忘了递增的症状是「关了图层，点选仍能选中它」。
        self._visible_version = 0

    def touch(self) -> None:
        """显式标脏可见性版本（命令层改完图层字段后调用）。

        ═══ 为什么不是自动的 ═══
        `LayerState` 是可变 dataclass，命令层直接用 `setattr` 改字段
        （这是有意的：记录 Delta 时只存真正变了的字段）。要自动捕获
        就得把 `LayerState` 换成带 `__setattr__` 的类，那会给每层加一次
        函数调用开销，而图层操作远比实体操作少 —— 显式 touch 更划算。
        """
        self._visible_version += 1

    # ------------------------------------------------------------ 加载

    def load_from(self, doc) -> None:
        """从 ezdxf 文档同步图层表。"""
        self._layers.clear()
        try:
            for layer in doc.layers:
                name = layer.dxf.name
                st = LayerState(name=name, color=int(layer.dxf.get("color", 7)))
                st.linetype = layer.dxf.get("linetype", "Continuous")
                st.lineweight = int(layer.dxf.get("lineweight", -3))
                st.on = not bool(layer.is_off())
                st.frozen = bool(layer.is_frozen())
                st.locked = bool(layer.is_locked())
                st.plot = not bool(layer.dxf.get("plot", 1) == 0)
                rgb = layer.rgb
                if rgb is not None:
                    st.true_color = (rgb >> 16 & 255, rgb >> 8 & 255, rgb & 255)
                self._layers[name] = st
        except Exception:
            pass
        if "0" not in self._layers:
            self._layers["0"] = LayerState(name="0")
        self._visible_version += 1

    def load_from_records(self, records: dict, current: str | None = None) -> None:
        """从 `fast_tables.LayerRec` 字典建图层表（快速打开路径）。

        records: {图层名: LayerRec}
        current: `$CLAYER` 头变量（当前图层）。None 表示文件里没读到。
        """
        self._layers.clear()
        for name, r in records.items():
            st = LayerState(name=name, color=int(r.color))
            st.true_color = r.true_color
            st.linetype = r.linetype or "Continuous"
            st.lineweight = int(r.lineweight)
            st.on = bool(r.on)
            st.frozen = bool(r.frozen)
            st.locked = bool(r.locked)
            self._layers[name] = st
        if "0" not in self._layers:
            self._layers["0"] = LayerState(name="0")
        # ═══ 恢复当前图层 ═══
        # 只在名字确实存在时才采用：指向已删除图层的 `$CLAYER` 会让
        # 「当前图层」显示一个不存在的名字，后续按它取样式就落到缺省值。
        if current and current in self._layers:
            self._current = current
        else:
            self._current = "0"
        self._visible_version += 1

    def load_names_only(self, names) -> None:
        """仅按图层名建表（快速打开路径的兜底）。

        不含开关/冻结/颜色，只保证「实体能解析到图层」。
        正常应由 `load_from_records` 提供完整属性。
        """
        self._layers.clear()
        for nm in names:
            self._layers[nm] = LayerState(name=nm)
        if "0" not in self._layers:
            self._layers["0"] = LayerState(name="0")
        self._visible_version += 1

    def merge_from(self, doc) -> None:
        """用 ezdxf 的真实图层属性覆盖占位值（保留已有的可见性改动）。"""
        try:
            for layer in doc.layers:
                name = layer.dxf.name
                st = self._layers.get(name) or LayerState(name=name)
                st.color = int(layer.dxf.get("color", 7))
                st.linetype = layer.dxf.get("linetype", "Continuous")
                st.lineweight = int(layer.dxf.get("lineweight", -3))
                st.on = not bool(layer.is_off())
                st.frozen = bool(layer.is_frozen())
                st.locked = bool(layer.is_locked())
                rgb = layer.rgb
                if rgb is not None:
                    st.true_color = (rgb >> 16 & 255, rgb >> 8 & 255, rgb & 255)
                self._layers[name] = st
        except Exception:
            pass
        self._visible_version += 1

    # ------------------------------------------------------------ 查询

    def get(self, name: str) -> LayerState:
        st = self._layers.get(name)
        if st is None:
            st = LayerState(name=name)
            self._layers[name] = st
        return st

    def names(self) -> list[str]:
        return sorted(self._layers)

    def is_visible(self, name: str) -> bool:
        st = self._layers.get(name)
        return st.visible if st else True

    def visibility_mask(self, layer_ids, layer_names: list[str]) -> "np.ndarray":
        """给定图层 id 数组，返回布尔的可见性掩码（numpy 向量化）。"""
        import numpy as np

        n = len(layer_names)
        vis = np.ones(n, dtype=bool)
        for i, nm in enumerate(layer_names):
            st = self._layers.get(nm)
            if st is not None:
                vis[i] = st.visible
        if len(layer_ids) == 0:
            return np.zeros(0, dtype=bool)
        return vis[layer_ids]

    # ------------------------------------------------------------ 当前层

    @property
    def current(self) -> str:
        return self._current

    def set_current(self, name: str) -> None:
        if name in self._layers:
            self._current = name

    # ------------------------------------------------------------ 解析样式

    def resolve_color(self, layer: str, aci: int) -> tuple[int, int, int]:
        """ACI 颜色解析：256=BYLAYER，0=BYBLOCK。"""
        if aci == 256:
            st = self._layers.get(layer)
            if st is None:
                return config.DEFAULT_COLOR
            if st.true_color:
                return st.true_color
            return config.ACI_BASIC.get(st.color, config.DEFAULT_COLOR)
        if aci == 0:
            st = self._layers.get(layer)
            return config.ACI_BASIC.get(st.color, config.DEFAULT_COLOR) if st else config.DEFAULT_COLOR
        return aci_to_rgb(aci)

    def resolve_linetype(self, layer: str, ltype: str) -> str:
        if ltype.upper() in ("BYLAYER", ""):
            st = self._layers.get(layer)
            return st.linetype if st else "CONTINUOUS"
        return ltype

    def resolve_lineweight(self, layer: str, lw: int) -> float:
        """返回毫米线宽；-1=BYLAYER，-2=BYBLOCK，-3=DEFAULT。"""
        from ..io.lineweight import normalize_lineweight

        if lw < 0:
            st = self._layers.get(layer)
            if st and st.lineweight >= 0:
                return normalize_lineweight(st.lineweight)
            return 0.0
        return normalize_lineweight(lw)


def aci_to_rgb(aci: int) -> tuple[int, int, int]:
    """ACI 索引色转 RGB。前 10 个用手工表，其余用 ezdxf 换算。"""
    if aci in config.ACI_BASIC:
        return config.ACI_BASIC[aci]
    try:
        from ezdxf.colors import aci2rgb

        c = aci2rgb(aci)
        return (c.r, c.g, c.b)
    except Exception:
        return config.DEFAULT_COLOR
