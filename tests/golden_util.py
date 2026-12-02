"""golden 测试的公共设施：语料、语义快照、双读器交叉校验。

═══ 为什么是「语义快照」而不是字节比对 ═══
保存链路的正确性判据是「重开后图纸内容等价」，不是「字节相同」。
字节比对对三件事过敏，全都会让测试变成噪音：

  1. DXF 头里的 `$TDUPDATE` / `$TDUCREATE` 时间戳（每次保存都变）
  2. `$LASTSAVEDBY` 与 ezdxf 版本号附近的注释
  3. 增量保存只改脏实体的字节，其余是**源文件原样字节**；
     而完整路径会重新序列化整个文件 —— 两者字节必然不同，
     但语义必须一致。这正是 P-1 要保住的东西。

所以快照记录的是「按句柄索引的实体语义」：类型、图层、颜色、
该类型真正有意义的几何量（端点/圆心/半径/角度/顶点/文字），
外加包围盒。句柄作主键的好处：它跨保存、跨撤销、跨编辑器都稳定，
而**行号不稳定**（删除只是墓碑、追加在尾部、压缩会重排）。

═══ 两把锁，两种比对，别混用 ═══
`check_lock()`     同一读器（ezdxf）比「历史基准 vs 本次产物」。
                   两边的包围盒算法完全相同，近似误差互相抵消，
                   所以**包围盒可以比**，且它是最灵敏的整图漂移探针。

`diff_snapshots()` 两个不同读器（ezdxf vs 自家列式表）互比。
                   这里**绝不能比包围盒**：ARC 的象限点判定、文字字宽
                   表、标注的箭头拉伸三家算法本就不同，实测能差到
                   2 个图形单位。露出来的是假的差异，只会训练人忽略
                   失败。此路只比精确语义字段——而精确字段足以抓住
                   「少写一个组码 / 顶点写串 / 句柄错位 / 实体换错图层」。
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path

import ezdxf

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "golden"
CORPUS = GOLDEN / "in"
EXPECTED = GOLDEN / "expected"

#: 两个读器都**能逐字段建模**的类型。其余类型（INSERT 只比插入点；
#: DIMENSION / HATCH / SPLINE / ELLIPSE / POLYLINE / SOLID 只比
#: 类型/图层/颜色）在列式表里不保留块名、标注样式、填充边界这些语义。
SIMPLE = {"LINE", "CIRCLE", "ARC", "POINT", "LWPOLYLINE",
          "TEXT", "MTEXT"}


# ---------------------------------------------------------------- 归一化

def r6(v) -> float:
    """坐标取 6 位小数后归一。

    DXF 文本里的浮点位数由写器决定（ezdxf 与 `fast_write` 不同），
    直接比 float 会在 1e-12 级别抖动。6 位小数远小于工程精度（1e-6 mm
    已是纳米级），又足以区分任何真实错位。
    """
    f = float(v)
    if not math.isfinite(f):
        return f
    v2 = round(f, 6)
    return 0.0 if v2 == 0 else v2      # 消掉 -0.0


def _p(x, y) -> list[float]:
    return [r6(x), r6(y)]


def _pts_lwp(e) -> list[list[float]]:
    return [[r6(x), r6(y), r6(b)] for x, y, b in e.get_points("xyb")]


def _is_closed(e) -> bool:
    """LWPOLYLINE 的闭合标志。

    ═══ 为什么不是 `e.dxf.closed` ═══
    DXF 里没有单独的「闭合」组码，它压在组码 70 的 bit0 上。
    `e.dxf.closed` 会抛 `DXFAttributeError: Invalid DXF attribute`，
    而 `e.closed` 是解析 70 之后的属性——踩过一次，记在这里。
    """
    try:
        return bool(e.closed)
    except Exception:                                  # noqa: BLE001
        return bool(int(getattr(e.dxf, "flags", 0)) & 1)


def _box_ezdxf(e):
    """ezdxf 求包围盒。

    `fast=False` 走精确路径。`fast=True` 用粗略近似（ARC 直接用圆包围盒），
    在基准锁里会造成跨 ezdxf 版本的漂移，不能用。
    """
    try:
        from ezdxf import bbox as _bbox

        ext = _bbox.extents([e], fast=False)
        if not ext.has_data:
            return None
        return [r6(ext.extmin.x), r6(ext.extmin.y),
                r6(ext.extmax.x), r6(ext.extmax.y)]
    except Exception:                                  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 快照：ezdxf

def _rec_ezdxf(e) -> dict:
    """把一个 ezdxf 实体压成可比对的最小语义记录。"""
    d = e.dxf
    t = e.dxftype()
    rec: dict = {"t": t,
                 "layer": str(getattr(d, "layer", "0")),
                 "color": int(getattr(d, "color", 256)),
                 "box": _box_ezdxf(e),
                 "g": {}}
    g = rec["g"]
    try:
        if t == "LINE":
            g["p0"] = _p(d.start.x, d.start.y)
            g["p1"] = _p(d.end.x, d.end.y)
        elif t == "CIRCLE":
            g["c"] = _p(d.center.x, d.center.y)
            g["r"] = r6(d.radius)
        elif t == "ARC":
            g["c"] = _p(d.center.x, d.center.y)
            g["r"] = r6(d.radius)
            g["a0"] = r6(d.start_angle)
            g["a1"] = r6(d.end_angle)
        elif t == "POINT":
            g["p"] = _p(d.location.x, d.location.y)
        elif t == "LWPOLYLINE":
            g["pts"] = _pts_lwp(e)
            g["closed"] = _is_closed(e)
        elif t == "TEXT":
            g["p"] = _p(d.insert.x, d.insert.y)
            g["h"] = r6(getattr(d, "height", 0.0))
            g["rot"] = r6(getattr(d, "rotation", 0.0))
            g["s"] = str(d.text)
        elif t == "MTEXT":
            g["p"] = _p(d.insert.x, d.insert.y)
            g["s"] = str(e.text)
        elif t == "INSERT":
            # 块名在列式表里不落，但插入点落（`p0x/p0y`），
            # 所以这里也只锁插入点，两个读器才有可比的交集。
            g["p"] = _p(d.insert.x, d.insert.y)
    except Exception:                                  # noqa: BLE001
        # 个别实体的属性缺失不该让整条测试崩掉：退化为「只比类型/图层」。
        pass
    return rec


def snapshot_file(path) -> dict:
    """用 ezdxf 读产物，生成语义快照。"""
    doc = ezdxf.readfile(str(path))
    ents: dict[str, dict] = {}
    for e in doc.modelspace():
        ents[str(e.dxf.handle)] = _rec_ezdxf(e)
    layers = {}
    for lay in doc.layers:
        layers[lay.dxf.name] = {"color": int(lay.dxf.color),
                                "linetype": str(lay.dxf.linetype)}
    return {"handles": sorted(ents),
            "types": type_counts(ents),
            "entities": ents,
            "layers": layers,
            "version": str(doc.dxfversion)}


# ---------------------------------------------------------------- 快照：快速读器

def _types_arr(F) -> list[str]:
    return [bytes(F.types[i]).decode("ascii", "replace").strip("\0 ")
            for i in range(len(F))]


def handle_at(doc, row: int) -> str:
    return bytes(doc.fast.handles[row]).decode("ascii", "replace").strip("\0 ")


def rows_of_type(doc, typ: str) -> list[int]:
    return [i for i, t in enumerate(_types_arr(doc.fast)) if t == typ]


def snapshot_fast(doc) -> dict:
    """用自家列式表生成同构快照（用于与 ezdxf 对读）。

    故意不含 `box`：见模块文档「两把锁，两种比对」。
    """
    F = doc.fast
    tps = _types_arr(F)
    ents: dict[str, dict] = {}
    dead = doc.dead_rows
    for i in range(len(F)):
        if i in dead:
            continue
        t = tps[i]
        rec: dict = {"t": t,
                     "layer": bytes(F.layers[i]).decode("utf-8", "replace")
                              .strip("\0 "),
                     "color": int(F.colors[i]),
                     "g": {}}
        g = rec["g"]
        if t == "LINE":
            g["p0"] = _p(F.p0x[i], F.p0y[i])
            g["p1"] = _p(F.p1x[i], F.p1y[i])
        elif t == "CIRCLE":
            g["c"] = _p(F.p0x[i], F.p0y[i])
            g["r"] = r6(F.radius[i])
        elif t == "ARC":
            g["c"] = _p(F.p0x[i], F.p0y[i])
            g["r"] = r6(F.radius[i])
            g["a0"] = r6(F.a0[i])
            g["a1"] = r6(F.a1[i])
        elif t == "POINT":
            g["p"] = _p(F.p0x[i], F.p0y[i])
        elif t == "LWPOLYLINE" and F.lwp_slot is not None:
            s = int(F.lwp_slot[i])
            a0, a1 = int(F.vert_off[s]), int(F.vert_off[s + 1])
            g["pts"] = [[r6(F.vert_x[k]), r6(F.vert_y[k]), r6(F.vert_b[k])]
                        for k in range(a0, a1)]
            g["closed"] = bool(F.vert_closed[s])
        elif t == "TEXT":
            g["p"] = _p(F.p0x[i], F.p0y[i])
            g["h"] = r6(F.t_height[i])
            g["rot"] = r6(F.t_rot[i])
            g["s"] = str(F.text[i]) if F.text is not None else ""
        elif t == "MTEXT":
            g["p"] = _p(F.p0x[i], F.p0y[i])
            g["s"] = str(F.text[i]) if F.text is not None else ""
        elif t == "INSERT":
            g["p"] = _p(F.p0x[i], F.p0y[i])
        ents[handle_at(doc, i)] = rec
    return {"handles": sorted(ents),
            "types": type_counts(ents),
            "entities": ents}


def type_counts(ents: dict) -> dict:
    out: dict[str, int] = {}
    for rec in ents.values():
        out[rec["t"]] = out.get(rec["t"], 0) + 1
    return dict(sorted(out.items()))


# ---------------------------------------------------------------- 比对

def _norm(rec: dict, *, drop_box: bool) -> dict:
    if not drop_box:
        return rec
    return {k: v for k, v in rec.items() if k != "box"}


def diff_snapshots(a: dict, b: dict, *, label_a: str, label_b: str,
                   drop_box: bool = True, limit: int = 8) -> list[str]:
    """返回人类可读的差异列表（空 = 一致）。

    `drop_box=True` 用于**跨读器**比对（默认）：见模块文档。
    同读器、不同文件之间比对时应传 `drop_box=False`。
    """
    out: list[str] = []
    ha, hb = set(a["handles"]), set(b["handles"])
    if ha != hb:
        out.append(f"句柄集不同：{label_a} 独有 {sorted(ha - hb)[:limit]}；"
                   f"{label_b} 独有 {sorted(hb - ha)[:limit]}")
    for h in sorted(ha & hb):
        ra = _norm(a["entities"][h], drop_box=drop_box)
        rb = _norm(b["entities"][h], drop_box=drop_box)
        if ra == rb:
            continue
        detail = [f"{k}: {ra.get(k)!r} != {rb.get(k)!r}"
                  for k in sorted(set(ra) | set(rb)) if ra.get(k) != rb.get(k)]
        out.append(f"实体 {h} 不同（{ra.get('t')}）：" + "；".join(detail))
        if len(out) >= limit:
            out.append("…（差异过多，已截断）")
            break
    return out


def diff_text(a: dict, b: dict) -> str:
    """生成可读的 JSON 差异块，测试失败时直接打印。"""
    import difflib

    la = json.dumps(a, ensure_ascii=False, indent=1, sort_keys=True).splitlines()
    lb = json.dumps(b, ensure_ascii=False, indent=1, sort_keys=True).splitlines()
    return "\n".join(difflib.unified_diff(la, lb, "expected", "actual",
                                          lineterm="", n=2))


# ---------------------------------------------------------------- 语料

def corpus(name: str) -> Path:
    """取一份已落盘的 golden 语料（缺失时报错，提示先跑 `_make_corpus`）。"""
    p = CORPUS / f"{name}.dxf"
    if not p.exists():
        raise FileNotFoundError(
            f"缺少 golden 语料 {p}，先运行：python tests/golden/_make_corpus.py")
    return p


def workdir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"cad_easy_golden_{prefix}_"))


# ---------------------------------------------------------------- 期望锁

def lock_path(case: str) -> Path:
    return EXPECTED / f"{case}.json"


def check_lock(case: str, snap: dict, report) -> None:
    """把语义快照与仓库里提交的基准比对。

    `GOLDEN_UPDATE=1` 时改写基准（只在**确认新行为正确**后使用）。
    """
    p = lock_path(case)
    if os.environ.get("GOLDEN_UPDATE") == "1":
        EXPECTED.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(snap, ensure_ascii=False, indent=1,
                                sort_keys=True) + "\n", encoding="utf-8")
        report(f"基准已更新 {p.name}", True)
        return
    if not p.exists():
        report(f"缺少基准 {p.name}（GOLDEN_UPDATE=1 可生成）", False)
        return
    want = json.loads(p.read_text(encoding="utf-8"))
    if want == snap:
        report(f"与基准 {p.name} 一致", True)
        return
    report(f"与基准 {p.name} 不一致", False)
    print(diff_text(want, snap))
