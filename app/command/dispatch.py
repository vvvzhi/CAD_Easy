"""统一命令调度器：文本命令 → 画布工具 或 直接执行。

═══ 为什么必须是「一层调度」═══
命令行输入 `L` 与工具栏按钮「直线」走同一条路，否则会出现两套状态机抢
同一个 `canvas.tool` —— 用户敲了 `L`，按钮还以为在选择模式。这一层只做
两件事：
    1. 解析命令名（正式名 + 别名）与随行参数
    2. 参数齐全 → 直接调 `Editor`；参数不全 → 进入画布取点工具

═══ 为什么不在这一层 import Qt ═══
调度器返回 `DispatchResult`，由 UI 层决定「切工具」还是「刷提示」。
纯 Python 意味着可以在无 GUI 的测试里把 20 条命令全跑一遍，不必模拟鼠标。

═══ 参数语法 ═══
    点      "x,y"（也接受 "(x,y)"）
    数值    普通浮点数
    MOVE    `M 10,20`（位移）或 `M 0,0 10,20`（基点 → 目标点）
    OFFSET  `OF 5`（距离；正负按实体方向左侧为正）
    ARRAY   `AR-R 3 2 10 10` / `AR-P 4 360`
    不带参数 → 进入交互式取点工具（和按钮完全一样）
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from .base import CommandError
from .draw import DrawCommand


@dataclass(frozen=True)
class DispatchResult:
    """一次命令解析的结果。

    kind:
        tool      切到画布工具（`tool` 是工具名）
        executed  已直接执行（`message` 是给用户看的回执）
        special   UI 层自己处理（`tool` 是动作名：fit/clear）
        help      `message` 是帮助文本
        error     `message` 是错误提示
        noop      空操作（空输入且没有上一条命令）
    """

    kind: str
    message: str = ""
    tool: str = ""
    #: 工具参数（如填充的 pattern/scale/angle），UI 层进入工具时读取
    params: dict = None


#: 正式名 → 别名。别名刻意选 AutoCAD 习惯，老用户不必重新学。
_ALIASES: dict[str, tuple[str, ...]] = {
    "LINE": ("L",),
    "CIRCLE": ("C",),
    "ARC": ("A",),
    "LWPOLYLINE": ("PL", "POLYLINE"),
    "TEXT": ("T",),
    "INSERT": ("I",),
    "BLOCKS": ("BL", "BLOCKLIST"),
    "HATCH": ("H", "BH"),
    "PATTERNS": ("HP",),
    "DIMLINEAR": ("DLI",),
    "DIMALIGNED": ("DAL",),
    "DIMANGULAR": ("DAN",),
    "DIMRADIUS": ("DRA",),
    "DIMDIAMETER": ("DDI",),
    "DIMORDINATE": ("DOR",),
    "MOVE": ("M",),
    "COPY": ("CO", "CP"),
    "ROTATE": ("RO",),
    "SCALE": ("SC",),
    "MIRROR": ("MI",),
    "OFFSET": ("OF",),
    "TRIM": ("TR",),
    "RECTARRAY": ("AR-R",),
    "POLARARRAY": ("AR-P",),
    "DELETE": ("E", "DEL"),
    "UNDO": ("U",),
    "REDO": ("RE",),
    "FIT": ("Z", "ZOOM"),
    # `H` 是 AutoCAD 的 HATCH 快捷键，让给填充；帮助用 `?` / `HELP`。
    "HELP": ("?", "HELP"),
    "CLEAR": ("CLS",),
}

#: 命令名 → 画布工具。没有参数的命令走这里，与按钮共用同一套状态机。
_TOOLS: dict[str, str] = {
    "LINE": "line", "CIRCLE": "circle", "ARC": "arc",
    "LWPOLYLINE": "polyline", "HATCH": "hatch",
    # 标注：与「绘制」菜单一一对应，命令行与按钮共用画布状态机。
    "DIMLINEAR": "dimlinear", "DIMALIGNED": "dimaligned",
    "DIMANGULAR": "dimangular", "DIMRADIUS": "dimradius",
    "DIMDIAMETER": "dimdiameter", "DIMORDINATE": "dimordinate",
    "MOVE": "move", "COPY": "copy", "ROTATE": "rotate", "SCALE": "scale",
    "MIRROR": "mirror", "OFFSET": "offset", "TRIM": "trim",
}

#: 反向索引：别名 → 正式名。
_LOOKUP: dict[str, str] = {}
for _canonical, _names in _ALIASES.items():
    _LOOKUP[_canonical] = _canonical
    for _alias in _names:
        _LOOKUP[_alias] = _canonical

#: 帮助文本（HELP / ? 的输出）。按使用频率排，不是按字母序。
_HELP = """命令（别名）  用法
LINE (L)      L [起点 终点]        不跟参数 = 鼠标取点
CIRCLE (C)    C [圆心 半径]
ARC (A)       A [圆心 起点 终点]
PL (PL)       PL                  依次点顶点，右键结束
TEXT (T)      T                   画布点插入位置后输入文字
INSERT (I)    I 块名 x,y [比例] [旋转]；只输入 I 从列表选块
BLOCKS (BL)   BL                  列出可插入的块
HATCH (H)     H [图案名] [比例] [角度]
                                       点闭合边界顶点，右键完成填充；
                                       不跟图案名 = 实心填充
MOVE (M)      M [dx,dy | 基点 目标点]
COPY (CO)     CO [dx,dy | 基点 目标点]
ROTATE (RO)   RO [圆心 角度 | 圆心 方向点]
SCALE (SC)    SC [基点 比例 | 基点 参考点 目标点]
MIRROR (MI)   MI [轴上点1 轴上点2]
OFFSET (OF)   OF 距离
TRIM (TR)     TR                  点目标、点边界、点保留侧
AR-R          AR-R 行 列 行距 列距
AR-P          AR-P 数量 角度
DLI / DAL     DLI / DAL           线性 / 对齐标注（鼠标取点）
DAN / DRA     DAN / DRA           角度 / 半径标注
DDI / DOR     DDI / DOR           直径 / 坐标标注
E (DEL)       E                   删除选中实体
U / RE        U / RE              撤销 / 重做
Z (FIT)       Z                   缩放至范围
? (H)         ?                   本帮助
空回车          重复上一条命令；Esc 取消当前取点"""


def canonical(name: str) -> str | None:
    """命令名/别名 → 正式名；未知返回 None。"""
    return _LOOKUP.get(str(name or "").strip().upper())


def commands() -> dict[str, tuple[str, ...]]:
    """返回命令表（给 UI 做补全 / 给测试做自检）。"""
    return {k: tuple(v) for k, v in _ALIASES.items()}


def _num(token: str) -> float:
    try:
        v = float(token)
    except (TypeError, ValueError) as exc:
        raise CommandError(f"需要数值，收到 {token!r}") from exc
    if v != v or v in (float("inf"), float("-inf")):
        raise CommandError(f"数值非法：{token!r}")
    return v


def _point(token: str) -> tuple[float, float]:
    """解析 "x,y" / "(x,y)"。"""
    s = str(token).strip()
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1]
    parts = s.replace("；", ",").split(",")
    if len(parts) != 2:
        raise CommandError(f"需要点坐标 x,y，收到 {token!r}")
    return (_num(parts[0]), _num(parts[1]))


class CommandDispatcher:
    """把文本命令翻译为工具切换或直接命令执行。

    `editor` 可以是 `Editor`，也可以是实现了同名方法的测试替身。
    `selection` 是可调用对象（返回句柄列表）或可迭代的句柄集合。
    """

    def __init__(self, editor, selection: Callable[[], Iterable[str]] | Iterable[str] | None = None,
                 last: str = ""):
        self.editor = editor
        self.selection = selection
        # `last` 可由调用方注入：GUI 每次回车都新建 dispatcher（selection
        # 是实时视图，不能缓存），若 last 只存在实例里，空回车重复上一条
        # 永远失效。MainWindow 负责跨命令保存它，这里只接收/回写。
        self.last: str = last
        self._history: list[str] = []

    # ------------------------------------------------------------ 选择集
    def _handles(self) -> list[str]:
        sel = self.selection
        try:
            if callable(sel):
                return list(sel() or ())
        except Exception:
            return []
        return list(sel or ())

    def _need_selection(self, what: str) -> list[str]:
        hs = self._handles()
        if not hs:
            raise CommandError(f"{what}：请先选中实体")
        return hs

    # ------------------------------------------------------------ 主入口
    def execute(self, text: str) -> DispatchResult:
        raw = str(text or "").strip()
        if not raw:
            if not self.last:
                return DispatchResult("noop")
            raw = self.last            # AutoCAD 习惯：空回车重复上一条
        parts = raw.split()
        name = canonical(parts[0])
        if name is None:
            return DispatchResult(
                "error", f"未知命令：{parts[0]}（输入 ? 查看命令表）")

        # 只有成功解析且不是纯帮助才记为「上一条」
        if name not in ("HELP", "CLEAR", "FIT"):
            self.last = raw
            self._history.append(raw)
            if len(self._history) > 100:
                self._history.pop(0)
        args = parts[1:]

        try:
            return self._dispatch(name, args)
        except CommandError as exc:
            return DispatchResult("error", str(exc))
        except Exception as exc:                      # noqa: BLE001
            # 命令层的意外异常不应炸掉 UI；把类型带出来便于报缺陷。
            return DispatchResult(
                "error", f"{name} 失败：{type(exc).__name__}: {exc}")

    # ------------------------------------------------------------ 分派
    def _dispatch(self, name: str, args: list[str]) -> DispatchResult:
        # ---- 纯 UI 动作 ----
        if name == "HELP":
            return DispatchResult("help", _HELP)
        if name == "CLEAR":
            return DispatchResult("special", tool="clear")
        if name == "FIT":
            return DispatchResult("special", "已缩放到范围", tool="fit")
        if name == "UNDO":
            return DispatchResult("executed", self.editor.undo())
        if name == "REDO":
            return DispatchResult("executed", self.editor.redo())
        if name == "DELETE":
            return DispatchResult("executed",
                                  self.editor.delete(self._need_selection("删除")))

        # ---- 不带参数时执行特殊入口 ----
        if not args and name == "INSERT":
            return self._cmd_insert([])
        if name == "BLOCKS":
            return self._cmd_blocks(args)
        if name == "PATTERNS":
            from ..kernel.hatch_patterns import names as pattern_names
            return DispatchResult(
                "help", "可用填充图案：\n" + "  ".join(pattern_names()))

        # ---- 参数齐全 → 直接执行 ----
        if args:
            handler = getattr(self, "_cmd_" + name.lower(), None)
            if handler is None:
                # 有参数但没有数值解析器：当成「命令 + 提示」，仍进工具
                return self._tool(name)
            return handler(args)

        # ---- 没参数 → 进入交互式取点工具 ----
        return self._tool(name)

    def _tool(self, name: str, params: dict | None = None) -> DispatchResult:
        tool = _TOOLS.get(name)
        if tool is None:
            # 不能被鼠标表达且没有参数的命令（如 AR-R）给出用法
            return DispatchResult(
                "error", f"{name} 需要参数（输入 ? 查看用法）")
        return DispatchResult("tool", f"{name}：{_tool_hint(tool)}", tool=tool,
                              params=params or {})

    # ------------------------------------------------------------ 绘图
    def _cmd_line(self, args):
        if not args:
            return self._tool("LINE")
        if len(args) != 2:
            raise CommandError("LINE 用法：L 起点x,起点y 终点x,终点y")
        return self._done(self.editor.draw_line(_point(args[0]), _point(args[1])))

    def _cmd_circle(self, args):
        if len(args) == 1:
            raise CommandError("CIRCLE 需要圆心与半径")
        c = _point(args[0])
        if "," in args[1]:
            p = _point(args[1])
            r = ((p[0] - c[0]) ** 2 + (p[1] - c[1]) ** 2) ** 0.5
        else:
            r = _num(args[1])
        return self._done(self.editor.draw_circle(c, r))

    def _cmd_arc(self, args):
        if len(args) == 3:
            import math
            c, p0, p1 = _point(args[0]), _point(args[1]), _point(args[2])
            r = ((p0[0] - c[0]) ** 2 + (p0[1] - c[1]) ** 2) ** 0.5
            a0 = math.degrees(math.atan2(p0[1] - c[1], p0[0] - c[0]))
            a1 = math.degrees(math.atan2(p1[1] - c[1], p1[0] - c[0]))
            return self._done(self.editor.draw_arc(c, r, a0, a1))
        return self._tool("ARC")

    def _cmd_lwpolyline(self, args):
        if not args:
            return self._tool("LWPOLYLINE")
        pts = [_point(a) for a in args]
        return self._done(self.editor.draw_polyline(pts, False))

    def _cmd_text(self, args):
        if len(args) >= 3:
            p = _point(args[0])
            h = _num(args[1])
            text = " ".join(args[2:]) or "TEXT"
            return self._done(self.editor.run(
                DrawCommand("TEXT", dict(insert=p, text=text,
                                         height=h, rotation=0.0))))
        raise CommandError("TEXT 用法：T x,y 字高 文字内容")

    def _cmd_hatch(self, args):
        """H：`H [图案名] [比例] [角度]` → 带参数进入填充工具。

        图案名省略即实心填充。图案名必须属于内置图案库（避免保存出
        ezdxf 无法识别的图案）；比例/角度仅图案填充有意义。
        """
        pattern = ""
        scale = 1.0
        angle = 0.0
        if args and "," in args[0]:
            # 旧语法「H 起点x,y ...」：仍退回画布取点工具，不误判为图案名
            return self._tool("HATCH")
        if args:
            from ..kernel.hatch_patterns import names as pattern_names

            pattern = args[0].strip().upper()
            if pattern not in pattern_names():
                raise CommandError(
                    f"未知填充图案：{args[0]}（输入 PATTERNS 查看列表）")
            if len(args) >= 2:
                scale = _num(args[1])
            if len(args) >= 3:
                angle = _num(args[2])
            if len(args) > 3:
                raise CommandError(
                    "HATCH 用法：H [图案名] [比例] [角度]")
        return self._tool("HATCH", dict(pattern=pattern, scale=scale,
                                        angle=angle))

    # ------------------------------------------------------------ 块
    def _block_names(self) -> list[str]:
        """当前图纸里可手工插入的块名（匿名块与空块已排除）。"""
        try:
            from ..kernel.blocks import block_infos

            doc = getattr(self.editor, "doc", None)
            if doc is None:
                return []
            return [b.name for b in block_infos(doc) if b.n_entities > 0]
        except Exception:                          # noqa: BLE001
            return []

    def _cmd_blocks(self, args):
        names = self._block_names()
        if not names:
            return DispatchResult("help", "图纸里没有可插入的块")
        return DispatchResult(
            "help", "可用块（%d 个）：\n%s" % (len(names), "\n".join(
                "  " + n for n in names)))

    def _cmd_insert(self, args):
        """INSERT：`I 块名 x,y [比例] [旋转]`，不带参数弹出块列表。"""
        if not args:
            return DispatchResult("special", "请选择要插入的块",
                                  tool="insert_menu")
        if len(args) < 2:
            raise CommandError(
                "INSERT 用法：I 块名 x,y [比例] [旋转角度]；"
                "只输入 I 从列表选块")
        name = args[0]
        p = _point(args[1])
        scale = _num(args[2]) if len(args) >= 3 else 1.0
        rot = _num(args[3]) if len(args) >= 4 else 0.0
        if not name.startswith("*"):
            names = self._block_names()
            if names and name not in names:
                near = [n for n in names if n.lower() == name.lower()]
                if not near:
                    raise CommandError(
                        f"图纸里没有块「{name}」"
                        f"（可用：{', '.join(names[:8])}"
                        f"{' …' if len(names) > 8 else ''}）")
                name = near[0]
        return self._done(self.editor.draw_insert(
            name, p, scale=scale, rotation=rot))

    # ------------------------------------------------------------ 变换
    def _cmd_move(self, args):
        hs = self._need_selection("移动")
        if len(args) == 1:
            d = _point(args[0])
            return self._done(self.editor.move(hs, d[0], d[1]))
        if len(args) == 2:
            a, b = _point(args[0]), _point(args[1])
            return self._done(self.editor.move(hs, b[0] - a[0], b[1] - a[1]))
        return self._tool("MOVE")

    def _cmd_copy(self, args):
        hs = self._need_selection("复制")
        if len(args) == 1:
            d = _point(args[0])
            return self._done(self.editor.copy(hs, d[0], d[1]))
        if len(args) == 2:
            a, b = _point(args[0]), _point(args[1])
            return self._done(self.editor.copy(hs, b[0] - a[0], b[1] - a[1]))
        return self._tool("COPY")

    def _cmd_rotate(self, args):
        hs = self._need_selection("旋转")
        if len(args) == 2:
            c = _point(args[0])
            try:
                ang = _num(args[1])
            except CommandError:
                p = _point(args[1])
                import math
                ang = math.degrees(math.atan2(p[1] - c[1], p[0] - c[0]))
            return self._done(self.editor.rotate(hs, c[0], c[1], ang))
        return self._tool("ROTATE")

    def _cmd_scale(self, args):
        hs = self._need_selection("缩放")
        if len(args) >= 2:
            c = _point(args[0])
            if len(args) == 2:
                k = _num(args[1])
            else:
                import math
                p0, p1 = _point(args[1]), _point(args[2])
                r0 = math.hypot(p0[0] - c[0], p0[1] - c[1])
                r1 = math.hypot(p1[0] - c[0], p1[1] - c[1])
                if r0 < 1e-12:
                    raise CommandError("参考点与基点重合")
                k = r1 / r0
            return self._done(self.editor.scale(hs, c[0], c[1], k))
        return self._tool("SCALE")

    def _cmd_mirror(self, args):
        hs = self._need_selection("镜像")
        if len(args) == 2:
            a, b = _point(args[0]), _point(args[1])
            return self._done(self.editor.mirror(hs, a[0], a[1], b[0], b[1]))
        return self._tool("MIRROR")

    def _cmd_offset(self, args):
        hs = self._need_selection("偏移")
        if len(args) == 1:
            return self._done(self.editor.offset(hs, _num(args[0])))
        return self._tool("OFFSET")

    def _cmd_trim(self, args):
        # 修剪需要「点哪一段留」，文本参数无法替代；强制走画布工具
        return self._tool("TRIM")

    # ------------------------------------------------------------ 阵列
    def _cmd_rectarray(self, args):
        hs = self._need_selection("矩形阵列")
        if len(args) != 4:
            raise CommandError("AR-R 用法：AR-R 行 列 行距 列距")
        rows, cols = int(_num(args[0])), int(_num(args[1]))
        return self._done(self.editor.array_rect(
            hs, rows=rows, cols=cols,
            row_spacing=_num(args[2]), col_spacing=_num(args[3])))

    def _cmd_polararray(self, args):
        hs = self._need_selection("环形阵列")
        if len(args) not in (1, 2):
            raise CommandError("AR-P 用法：AR-P 数量 [角度]")
        count = int(_num(args[0]))
        angle = _num(args[1]) if len(args) == 2 else 360.0
        # 环形中心取选择集包围盒中心（与对话框一致）
        F = self.editor.table.F
        rows = [self.editor.table.row_of(h) for h in hs]
        box = F.aabb[rows]
        cx = (float(box[:, 0].min()) + float(box[:, 2].max())) / 2.0
        cy = (float(box[:, 1].min()) + float(box[:, 3].max())) / 2.0
        return self._done(self.editor.array_polar(
            hs, cx, cy, count=count, angle=angle))

    # ------------------------------------------------------------ 辅助
    @staticmethod
    def _done(msg: str) -> DispatchResult:
        return DispatchResult("executed", str(msg))


#: 工具提示（与 canvas._TOOL_HINT 保持同源语义，这里只取简短版）。
_TOOL_HINTS = {
    "line": "点起点，再点终点", "circle": "点圆心，再点半径点",
    "arc": "点圆心、起点、终点", "polyline": "依次点顶点，右键结束",
    "text": "点插入位置", "hatch": "依次点填充边界顶点，右键完成",
    "dimlinear": "点第一点、第二点、尺寸线位置",
    "dimaligned": "点第一点、第二点、尺寸线位置",
    "dimangular": "点顶点、边1上一点、边2上一点",
    "dimradius": "点圆心、圆上一点、文字位置",
    "dimdiameter": "点圆心、圆上一点、文字位置",
    "dimordinate": "点标注点、引线终点",
    "move": "点基点，再点目标点", "copy": "点基点，再点目标点",
    "rotate": "点中心，再点方向", "scale": "点基点、参考点、目标点",
    "mirror": "点轴上两点", "offset": "点偏移起点，再点目标点",
    "trim": "点目标、点边界、点保留侧",
}


def _tool_hint(tool: str) -> str:
    return _TOOL_HINTS.get(tool, "按状态栏提示取点")
